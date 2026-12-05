"""Tests for a vacuum on Shark's newer device service.

The vacuum is a real SkegoxVacuum fed with the state the service returns for a
UR2850ZEUS (made-up identifiers); only the HTTP layer underneath it is replaced.
"""

from collections.abc import Generator
import copy
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sharkiq.const import DOMAIN, SKEGOX_ACTIVE_AFTER_COMMAND, SKEGOX_IDLE_INTERVAL
from custom_components.sharkiq.sharkiq_lib import (
    AylaApi,
    SharkIqAuthError,
    SkegoxApiError,
    SkegoxVacuum,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .conftest import EMAIL

HOUSEHOLD = "01HOUSEHOLD0000000000000AA"
DEVICE_ID = "SND000000000001"
DSN = "AC000W000000001"
TOKEN_DATA = {"username": EMAIL, "region": "elsewhere", "auth0_refresh_token": "r1"}
JOB = json.dumps({"areas_to_clean": {"UserRoom": ["AZ_1"]}, "cleantype": "dry"})

MARD = {
    "floor_id": "1A2B3C4D",
    "areas": [
        {"area_meta_data": "UserRoom:AZ_1", "robot_room_name": "AZ_1", "user_room_name": "Kitchen"},
        {"area_meta_data": "UserRoom:AZ_2", "robot_room_name": "AZ_2", "user_room_name": "Living Room"},
    ],
}


def device_state(connected: bool = True, **changes: Any) -> dict:
    """State of a docked, charging UR2850ZEUS, with some reported properties changed."""
    values = {
        "AreasToClean_V3": "*",
        "Charging_Status": True,
        "DockedStatus": True,
        "Error_Code": 0,
        "Evacuating": False,
        "LowLightMission": False,
        "Operating_Mode": 3,
        "Operating_Mode_Ex": '{"operating_mode":3,"sys_st":13}',
        "Power_Mode": 0,
        "Recharge_Resume": True,
        "RechargingToResume": False,
        "Robot_Room_List": "1A2B3C4D:AZ_1:AZ_2",
        **changes,
    }
    return {
        "metadata": {"rotation": 0},
        "registry": {
            "Battery_Serial_Num": f"{DSN}-{DEVICE_ID}",
            "Device_Model_Number": "UR2850ZEUS",
            "Robot_Firmware_Version": "AV3.0.5",
            "brandName": "Shark",
            "modelNumber": "RV2820AWFB",
        },
        "telemetry": {"Battery_Capacity": 100, "RSSI": 52},
        "connectivityStatus": {"connected": connected},
        "shadow": {"properties": {"reported": {name: {"value": value} for name, value in values.items()}}},
    }


def cleaning_state(sys_st: int = 6) -> dict:
    """State while a cleaning job runs; sys_st 6 cleaning, 4 paused, 7 returning."""
    return device_state(
        AreasToClean_V3=JOB,
        Operating_Mode_Ex=json.dumps({"operating_mode": 2, "sys_st": sys_st}),
        Operating_Mode=2,
        Charging_Status=False,
        DockedStatus=False,
    )


class FakeService:
    """Stands in for SkegoxApi underneath a SkegoxVacuum."""

    def __init__(self) -> None:
        self.state = device_state()
        self.async_get_device_state = AsyncMock(side_effect=lambda *_: copy.deepcopy(self.state))
        self.async_set_desired_property = AsyncMock()
        self.async_get_property_file = AsyncMock(return_value=json.dumps(MARD).encode())

    @property
    def polls(self) -> int:
        return self.async_get_device_state.call_count

    @property
    def writes(self) -> list[dict]:
        """The desired-property writes so far, as {name: value} dicts."""
        return [{call.args[2]: call.args[3]} for call in self.async_set_desired_property.call_args_list]


@pytest.fixture
def service() -> FakeService:
    """The fake device service."""
    return FakeService()


@pytest.fixture
def clock() -> Generator[MagicMock]:
    """The coordinator's clock."""
    with patch("custom_components.sharkiq.coordinator.time") as mock_time:
        mock_time.monotonic.return_value = 1000.0
        yield mock_time.monotonic


@pytest.fixture
async def entry(
    hass: HomeAssistant, service: FakeService, mock_ayla: dict[str, AsyncMock], mock_refresh_tokens: AsyncMock, clock
) -> MockConfigEntry:
    """A loaded config entry whose account has one vacuum, on the newer service."""
    vacuum = SkegoxVacuum(service, HOUSEHOLD, DEVICE_ID, device_state())
    await vacuum.async_update_rooms()
    mock_ayla["skegox_devices"].return_value = [vacuum]

    config_entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL, data=TOKEN_DATA)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    return config_entry


def entity_id(hass: HomeAssistant) -> str:
    """Return the vacuum's entity id."""
    found = er.async_get(hass).async_get_entity_id("vacuum", DOMAIN, DSN)
    assert found, "no vacuum entity with the DSN as unique id"
    return found


async def poll(hass: HomeAssistant, entry: MockConfigEntry, clock: MagicMock, seconds: float = 30) -> None:
    """Advance the coordinator's clock and run one update, as the 30 second poll does."""
    clock.return_value += seconds
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def call(hass: HomeAssistant, service_name: str, domain: str = "vacuum", **data: Any) -> None:
    """Call a service on the vacuum."""
    await hass.services.async_call(domain, service_name, {"entity_id": entity_id(hass), **data}, blocking=True)


async def test_entity(
    hass: HomeAssistant, entry: MockConfigEntry, mock_ayla: dict[str, AsyncMock], clock: MagicMock
) -> None:
    """The vacuum shows up under its old Ayla serial number, docked, with the user's room names."""
    state = hass.states.get(entity_id(hass))
    assert state.state == "docked"
    assert state.attributes["fan_speed"] == "Eco"
    assert state.attributes["rooms"] == ["Kitchen", "Living Room"]
    assert state.attributes["last_error_code"] == 0
    assert state.attributes["recharge_and_resume"] == 1

    device = dr.async_get(hass).async_get(er.async_get(hass).async_get(entity_id(hass)).device_id)
    assert (DOMAIN, DSN) in device.identifiers
    assert device.name == "Shark RV2820AWFB"
    assert device.model == "UR2850ZEUS"
    assert device.sw_version == "AV3.0.5"

    # Ayla is asked for devices once, at setup.  With none there, it is not polled.
    assert mock_ayla["list_devices"].call_count == 1
    await poll(hass, entry, clock)
    assert mock_ayla["list_devices"].call_count == 1
    mock_ayla["refresh_auth"].assert_not_called()


@pytest.mark.parametrize(
    ("device", "expected"),
    [
        (cleaning_state(6), "cleaning"),
        (cleaning_state(4), "paused"),
        (cleaning_state(7), "returning"),
        (cleaning_state(13), "docked"),
        (device_state(connected=False), "unavailable"),
    ],
)
async def test_states(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock, device: dict, expected: str
) -> None:
    """The entity follows what the vacuum reports."""
    service.state = device
    await poll(hass, entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())
    assert hass.states.get(entity_id(hass)).state == expected


@pytest.mark.parametrize(
    ("service_name", "data", "expected"),
    [
        ("start", {}, {"Operating_Mode": 2}),
        ("return_to_base", {}, {"Operating_Mode": 3}),
        ("stop", {}, {"Operating_Mode": 0}),
        ("pause", {}, {"Operating_Mode": 0}),  # this model pauses on 0, not 1
        ("locate", {}, {"Find_Device": 1}),
        ("set_fan_speed", {"fan_speed": "Max"}, {"Power_Mode": 2}),
        ("set_fan_speed", {"fan_speed": "Normal"}, {"Power_Mode": 1}),
        ("set_fan_speed", {"fan_speed": "Eco"}, {"Power_Mode": 0}),
    ],
)
async def test_commands(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, service_name: str, data: dict, expected: dict
) -> None:
    """Vacuum services write the matching desired property."""
    await call(hass, service_name, **data)
    assert service.writes == [expected]
    assert service.async_set_desired_property.call_args.args[:2] == (HOUSEHOLD, DEVICE_ID)


@pytest.mark.parametrize("rooms", [["Living Room"], ["living_room"], ["LIVING ROOM"]])
async def test_clean_room(hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, rooms: list[str]) -> None:
    """Rooms are named the way the user named them and sent the way the robot knows them."""
    await call(hass, "clean_room", domain=DOMAIN, rooms=rooms)

    (write,) = service.writes
    assert json.loads(write["AreasToClean_V3"])["areas_to_clean"] == {"UserRoom": ["AZ_2"]}


async def test_clean_unknown_room(hass: HomeAssistant, entry: MockConfigEntry, service: FakeService) -> None:
    """An unknown room is refused before anything is sent."""
    with pytest.raises(ServiceValidationError):
        await call(hass, "clean_room", domain=DOMAIN, rooms=["Garage"])
    assert service.writes == []


async def test_docked_vacuum_is_polled_slowly(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock
) -> None:
    """A vacuum on its dock is asked about every couple of minutes, not every 30 seconds."""
    assert service.polls == 0  # it arrived with its state loaded

    for _ in range(3):
        await poll(hass, entry, clock)
    assert service.polls == 0

    await poll(hass, entry, clock)  # two minutes after loading
    assert service.polls == 1


async def test_working_vacuum_is_polled_every_time(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock
) -> None:
    """A vacuum out cleaning is asked about on every update."""
    service.state = cleaning_state()
    await poll(hass, entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())
    assert service.polls == 1

    for _ in range(3):
        await poll(hass, entry, clock)
    assert service.polls == 4


async def test_command_brings_polling_forward(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock
) -> None:
    """After a command the vacuum is polled at once and on every update for a while."""
    vacuum = entry.runtime_data.shark_vacs[DSN]
    with patch("custom_components.sharkiq.sharkiq_lib.skegox.time") as library_time:
        library_time.monotonic.side_effect = lambda: clock.return_value
        await call(hass, "start")
    assert vacuum.last_command_at == clock.return_value
    assert service.polls == 1  # the refresh right after the command

    await poll(hass, entry, clock)
    await poll(hass, entry, clock)
    assert service.polls == 3

    # Still docked once the command is old: back to the slow rhythm.
    await poll(hass, entry, clock, SKEGOX_ACTIVE_AFTER_COMMAND.total_seconds())
    polls = service.polls
    await poll(hass, entry, clock)
    assert service.polls == polls


async def test_refused_token_recovers_through_auth0(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock, mock_refresh_tokens: AsyncMock
) -> None:
    """When the service refuses the id_token, a new one comes from the refresh token."""
    assert mock_refresh_tokens.call_count == 1
    service.async_get_device_state.side_effect = [SharkIqAuthError("HTTP 401"), cleaning_state()]

    await poll(hass, entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())

    assert mock_refresh_tokens.call_count == 2
    assert entry.runtime_data.last_update_success
    assert hass.states.get(entity_id(hass)).state == "cleaning"


async def test_expiring_token_is_renewed_before_use(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock, mock_refresh_tokens: AsyncMock
) -> None:
    """An id_token about to expire is renewed instead of being sent."""
    expiring = iter([True, False])
    with patch.object(AylaApi, "auth0_token_expiring_soon", property(lambda self: next(expiring, False))):
        await poll(hass, entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())

    assert mock_refresh_tokens.call_count == 2
    assert service.polls == 1
    assert entry.runtime_data.last_update_success


async def test_service_error_makes_vacuum_unavailable_until_it_recovers(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock
) -> None:
    """An outage of the service does not ask for a new sign-in and is retried on the next update."""
    good = service.async_get_device_state.side_effect
    service.async_get_device_state.side_effect = SkegoxApiError("HTTP 503")
    await poll(hass, entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())

    assert hass.states.get(entity_id(hass)).state == "unavailable"
    assert not [f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == SOURCE_REAUTH]

    service.async_get_device_state.side_effect = good
    await poll(hass, entry, clock)
    assert hass.states.get(entity_id(hass)).state == "docked"


async def test_setup_retries_when_devices_cannot_be_loaded(
    hass: HomeAssistant, mock_ayla: dict[str, AsyncMock], mock_refresh_tokens: AsyncMock
) -> None:
    """With no vacuum found anywhere and the newer service failing, setup is retried."""
    mock_ayla["skegox_devices"].side_effect = SkegoxApiError("HTTP 503")
    config_entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL, data=TOKEN_DATA)
    config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY

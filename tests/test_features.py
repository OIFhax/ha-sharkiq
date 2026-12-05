"""Tests for the sensors, room-clean options, clean-area support and diagnostics."""

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sharkiq.const import DOMAIN, SKEGOX_IDLE_INTERVAL
from custom_components.sharkiq.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from .conftest import AYLA_DSN, EMAIL
from .test_skegox_vacuum import (  # noqa: F401  fixtures
    DSN,
    TOKEN_DATA,
    FakeService,
    call,
    clock,
    device_state,
    entity_id,
    entry,
    poll,
    service,
)

TANKS = '{"CleanTank":{"Install":0,"Empty":1},"GreyTank":{"Install":0,"Full":0}}'
MOP_STATE = {"MopPlateAttached": True, "Water_Tank_Empty": True, "DockSensorData": TANKS}


def entity_for(hass: HomeAssistant, platform: str, unique_id: str) -> str | None:
    """Return the entity id registered for a unique id."""
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)


@pytest.fixture
def mop_service(service: FakeService) -> FakeService:
    """The fake device service, for a vacuum that reports its mop plate and water tanks."""
    service.state = device_state(**MOP_STATE)
    return service


@pytest.fixture
async def mop_entry(
    hass: HomeAssistant, mop_service: FakeService, mock_ayla: dict[str, AsyncMock], mock_refresh_tokens, clock  # noqa: F811
) -> MockConfigEntry:
    """A loaded config entry whose vacuum reports its mop plate and water tanks."""
    from custom_components.sharkiq.sharkiq_lib import SkegoxVacuum

    from .test_skegox_vacuum import DEVICE_ID, HOUSEHOLD

    vacuum = SkegoxVacuum(mop_service, HOUSEHOLD, DEVICE_ID, mop_service.state)
    await vacuum.async_update_rooms()
    mock_ayla["skegox_devices"].return_value = [vacuum]
    config_entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL, data=TOKEN_DATA)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    return config_entry


# ---- sensors ----


async def test_battery_sensor(hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock) -> None:  # noqa: F811
    """The battery level is a sensor of its own and follows the vacuum."""
    battery = entity_for(hass, "sensor", f"{DSN}_battery")
    state = hass.states.get(battery)
    assert state.state == "100"
    assert state.attributes["device_class"] == "battery"
    assert state.attributes["unit_of_measurement"] == "%"

    service.state["telemetry"]["Battery_Capacity"] = 57
    await poll(hass, entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())
    assert hass.states.get(battery).state == "57"


async def test_wifi_signal_sensor_is_off_by_default(hass: HomeAssistant, entry: MockConfigEntry) -> None:  # noqa: F811
    """The Wi-Fi signal is there for diagnostics, disabled until the user wants it."""
    registry_entry = er.async_get(hass).async_get(entity_for(hass, "sensor", f"{DSN}_wifi_signal"))
    assert registry_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert registry_entry.entity_category == "diagnostic"


async def test_sensors_share_the_vacuums_device(hass: HomeAssistant, entry: MockConfigEntry) -> None:  # noqa: F811
    """Sensors hang off the same device as the vacuum entity."""
    registry = er.async_get(hass)
    vacuum_device = registry.async_get(entity_id(hass)).device_id
    battery = entity_for(hass, "sensor", f"{DSN}_battery")
    assert registry.async_get(battery).device_id == vacuum_device
    # Sensor platforms load before the vacuum platform; they must still name the device.
    assert battery == "sensor.shark_rv2820awfb_battery"
    assert entity_id(hass) == "vacuum.shark_rv2820awfb"


async def test_sensors_unavailable_when_offline(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock  # noqa: F811
) -> None:
    """An offline vacuum has no current readings."""
    service.state = device_state(connected=False)
    await poll(hass, entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())
    assert hass.states.get(entity_for(hass, "sensor", f"{DSN}_battery")).state == "unavailable"


async def test_no_water_sensors_for_a_vacuum_without_them(hass: HomeAssistant, entry: MockConfigEntry) -> None:  # noqa: F811
    """A vacuum that reports no mop plate or tanks gets none of those entities."""
    for key in ("mop_plate_attached", "water_tank_empty", "dock_clean_tank_empty", "dock_dirty_tank_full"):
        assert entity_for(hass, "binary_sensor", f"{DSN}_{key}") is None


async def test_water_and_mop_sensors(
    hass: HomeAssistant, mop_entry: MockConfigEntry, mop_service: FakeService, clock: MagicMock  # noqa: F811
) -> None:
    """Mop plate and water tank readings show up and follow the vacuum."""
    states = {
        key: hass.states.get(entity_for(hass, "binary_sensor", f"{DSN}_{key}")).state
        for key in ("mop_plate_attached", "water_tank_empty", "dock_clean_tank_empty", "dock_dirty_tank_full")
    }
    assert states == {
        "mop_plate_attached": "on",
        "water_tank_empty": "on",
        "dock_clean_tank_empty": "on",
        "dock_dirty_tank_full": "off",
    }

    mop_service.state = device_state(**{**MOP_STATE, "MopPlateAttached": False, "Water_Tank_Empty": False})
    await poll(hass, mop_entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())
    assert hass.states.get(entity_for(hass, "binary_sensor", f"{DSN}_mop_plate_attached")).state == "off"
    assert hass.states.get(entity_for(hass, "binary_sensor", f"{DSN}_water_tank_empty")).state == "off"


async def test_ayla_vacuum_gets_battery_sensor(
    hass: HomeAssistant, ayla_vacuum: MagicMock, mock_refresh_tokens: AsyncMock
) -> None:
    """Vacuums on the older service get the battery sensor too."""
    config_entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL, data=TOKEN_DATA)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(entity_for(hass, "sensor", f"{AYLA_DSN}_battery")).state == "80"
    assert entity_for(hass, "binary_sensor", f"{AYLA_DSN}_mop_plate_attached") is None


# ---- room cleaning options ----


@pytest.mark.parametrize(
    ("options", "clean_type", "passes"),
    [({}, "dry", 1), ({"clean_type": "wet"}, "wet", 1), ({"clean_type": "dry", "passes": 2}, "dry", 2)],
)
async def test_clean_room_options(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, options: dict, clean_type: str, passes: int  # noqa: F811
) -> None:
    """Rooms can be vacuumed or mopped, in one or two passes."""
    await call(hass, "clean_room", domain=DOMAIN, rooms=["Kitchen"], **options)

    (write,) = service.writes
    job = json.loads(write["AreasToClean_V3"])
    assert (job["cleantype"], job["clean_count"]) == (clean_type, passes)
    assert job["areas_to_clean"] == {"UserRoom": ["AZ_1"]}


@pytest.mark.parametrize("options", [{"clean_type": "steam"}, {"passes": 0}, {"passes": 3}])
async def test_clean_room_bad_options(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, options: dict  # noqa: F811
) -> None:
    """Options outside what the vacuum can do are refused before anything is sent."""
    with pytest.raises(Exception) as err:  # schema error; its class belongs to the schema library
        await call(hass, "clean_room", domain=DOMAIN, rooms=["Kitchen"], **options)
    assert not isinstance(err.value, HomeAssistantError) or isinstance(err.value, ServiceValidationError)
    assert service.writes == []


async def test_ayla_vacuum_cannot_mop_rooms(
    hass: HomeAssistant, ayla_vacuum: MagicMock, mock_refresh_tokens: AsyncMock
) -> None:
    """Mopping and extra passes are refused for vacuums on the older service."""
    config_entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL, data=TOKEN_DATA)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    vacuum = er.async_get(hass).async_get_entity_id("vacuum", DOMAIN, AYLA_DSN)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "clean_room", {"entity_id": vacuum, "rooms": ["Kitchen"], "clean_type": "wet"}, blocking=True
        )
    ayla_vacuum.async_clean_rooms.assert_not_called()

    await hass.services.async_call(DOMAIN, "clean_room", {"entity_id": vacuum, "rooms": ["kitchen"]}, blocking=True)
    ayla_vacuum.async_clean_rooms.assert_called_once_with(["Kitchen"])


# ---- Home Assistant's clean-area action ----


def map_areas(hass: HomeAssistant, mapping: dict[str, list[str]], seen: list[dict[str, Any]]) -> None:
    """Store an area mapping the way the frontend's mapping dialog does."""
    er.async_get(hass).async_update_entity_options(
        entity_id(hass), "vacuum", {"area_mapping": mapping, "last_seen_segments": seen}
    )


SEEN = [
    {"id": "AZ_1", "name": "Kitchen", "group": None},
    {"id": "AZ_2", "name": "Living Room", "group": None},
]


async def test_segments_are_the_rooms(hass: HomeAssistant, entry: MockConfigEntry) -> None:  # noqa: F811
    """Rooms are offered for area mapping under the robot's fixed ids."""
    vacuum = hass.data["vacuum"].get_entity(entity_id(hass))
    segments = await vacuum.async_get_segments()
    assert [(segment.id, segment.name) for segment in segments] == [("AZ_1", "Kitchen"), ("AZ_2", "Living Room")]
    assert hass.states.get(entity_id(hass)).attributes["supported_features"] & 16384  # CLEAN_AREA


async def test_clean_area(hass: HomeAssistant, entry: MockConfigEntry, service: FakeService) -> None:  # noqa: F811
    """The built-in clean-area action vacuums the rooms mapped to the areas."""
    map_areas(hass, {"kitchen_area": ["AZ_1"], "lounge_area": ["AZ_2"]}, SEEN)
    await hass.async_block_till_done()

    await call(hass, "clean_area", cleaning_area_id=["lounge_area", "kitchen_area"])

    (write,) = service.writes
    job = json.loads(write["AreasToClean_V3"])
    assert job["areas_to_clean"] == {"UserRoom": ["AZ_2", "AZ_1"]}
    assert job["cleantype"] == "dry"


async def test_clean_area_skips_a_room_that_is_gone(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService  # noqa: F811
) -> None:
    """A mapped room the robot no longer has is left out; the rest is cleaned."""
    map_areas(hass, {"downstairs": ["AZ_1", "AZ_9"]}, SEEN)
    await hass.async_block_till_done()

    await call(hass, "clean_area", cleaning_area_id=["downstairs"])

    (write,) = service.writes
    assert json.loads(write["AreasToClean_V3"])["areas_to_clean"] == {"UserRoom": ["AZ_1"]}


async def test_changed_rooms_raise_a_repair(
    hass: HomeAssistant, entry: MockConfigEntry, service: FakeService, clock: MagicMock  # noqa: F811
) -> None:
    """When the robot's rooms differ from the mapped ones, the user is asked to map again."""
    issues = ir.async_get(hass)
    registry_id = er.async_get(hass).async_get(entity_id(hass)).id
    issue_id = f"segments_changed_{registry_id}"

    map_areas(hass, {"kitchen_area": ["AZ_1"]}, SEEN)
    await hass.async_block_till_done()
    await poll(hass, entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())
    assert issues.async_get_issue("vacuum", issue_id) is None  # rooms match the mapping

    map_areas(hass, {"kitchen_area": ["AZ_1"]}, [{"id": "AZ_1", "name": "Old Kitchen Name", "group": None}])
    await hass.async_block_till_done()
    # A changed room list makes the vacuum compare again.
    entry.runtime_data.shark_vacs[DSN]._room_names["AZ_3"] = "Office"
    await poll(hass, entry, clock, SKEGOX_IDLE_INTERVAL.total_seconds())
    assert issues.async_get_issue("vacuum", issue_id) is not None


# ---- diagnostics ----


async def test_diagnostics_hide_identity(hass: HomeAssistant, mop_entry: MockConfigEntry) -> None:
    """Diagnostics describe the vacuum without its serial numbers, token or account."""
    vacuum = mop_entry.runtime_data.shark_vacs[DSN]
    vacuum._values.update({"WiFiModuleSerialNumber": "WIFI-SERIAL", "TimeZoneName": "Somewhere/City", "fileList": {"x": 1}})

    diagnostics = await async_get_config_entry_diagnostics(hass, mop_entry)
    text = json.dumps(diagnostics)

    for secret in (DSN, "r1", EMAIL, "WIFI-SERIAL", "Somewhere/City", "SND000000000001"):
        assert secret not in text
    assert "fileList" not in text
    (described,) = diagnostics["vacuums"]
    assert described["service"] == "skegox"
    assert described["model"] == "UR2850ZEUS"
    assert described["state"] == "docked"
    assert described["properties"]["Operating_Mode"] == 3
    assert described["properties"]["MopPlateAttached"] is True
    assert diagnostics["entry"]["region"] == "elsewhere"


async def test_diagnostics_for_ayla_vacuum(
    hass: HomeAssistant, ayla_vacuum: MagicMock, mock_refresh_tokens: AsyncMock
) -> None:
    """Diagnostics for a vacuum on the older service hide its serial numbers too."""
    config_entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL, data=TOKEN_DATA)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    text = json.dumps(diagnostics)

    assert "secret-serial" not in text
    assert AYLA_DSN not in text
    assert diagnostics["vacuums"][0]["service"] == "ayla"
    assert diagnostics["vacuums"][0]["properties"]["GET_Battery_Capacity"] == 80

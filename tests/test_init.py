"""Tests for setup and for keeping the sign-in alive without a password."""

from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sharkiq.const import DOMAIN, SIGN_IN_RETRY_INTERVAL
from custom_components.sharkiq.sharkiq_lib import SharkIqAuthError, SharkIqReauthRequiredError
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant

from .conftest import EMAIL, make_id_token

TOKEN_DATA = {"username": EMAIL, "region": "elsewhere", "auth0_refresh_token": "r1"}


def reauth_flows(hass: HomeAssistant) -> list:
    """Return the re-auth flows in progress for the integration."""
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


async def setup_entry(hass: HomeAssistant, data: dict) -> MockConfigEntry:
    """Add an entry and set it up."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL, data=data)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
def clock() -> Generator[MagicMock]:
    """The coordinator's clock, so tests can let the sign-in retry interval pass."""
    with patch("custom_components.sharkiq.coordinator.time") as mock_time:
        mock_time.monotonic.return_value = 1000.0
        yield mock_time.monotonic


async def poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Run one coordinator update, as the 30 second poll does."""
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_setup_with_refresh_token(hass: HomeAssistant, mock_refresh_tokens: AsyncMock) -> None:
    """Setup signs in with the stored refresh token."""
    entry = await setup_entry(hass, TOKEN_DATA)

    assert entry.state is ConfigEntryState.LOADED
    _session, europe, refresh_token = mock_refresh_tokens.call_args.args
    assert (europe, refresh_token) == (False, "r1")
    assert entry.data == TOKEN_DATA

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_rotated_refresh_token_is_saved(hass: HomeAssistant, mock_refresh_tokens: AsyncMock) -> None:
    """When Auth0 hands out a new refresh token, it replaces the stored one."""
    mock_refresh_tokens.return_value = {"id_token": make_id_token(), "refresh_token": "r2"}

    entry = await setup_entry(hass, TOKEN_DATA)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["auth0_refresh_token"] == "r2"


async def test_password_entry_asks_for_browser_sign_in(hass: HomeAssistant, mock_refresh_tokens: AsyncMock) -> None:
    """An entry from the password-based integration starts re-auth; the password is never sent."""
    entry = await setup_entry(hass, {"username": EMAIL, "password": "old-password", "region": "elsewhere"})

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1
    mock_refresh_tokens.assert_not_called()


async def test_revoked_refresh_token_starts_reauth(hass: HomeAssistant, mock_refresh_tokens: AsyncMock) -> None:
    """A refresh token that Auth0 rejects needs a new browser sign-in."""
    mock_refresh_tokens.side_effect = SharkIqReauthRequiredError("invalid_grant")

    entry = await setup_entry(hass, TOKEN_DATA)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1


async def test_temporary_failure_is_retried(hass: HomeAssistant, mock_refresh_tokens: AsyncMock) -> None:
    """Rate limiting or an outage is retried later instead of asking the user to sign in."""
    mock_refresh_tokens.side_effect = SharkIqAuthError("Auth0 token refresh failed: HTTP 429 too_many_requests")

    entry = await setup_entry(hass, TOKEN_DATA)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert reauth_flows(hass) == []


async def test_refused_ayla_token_recovers_through_auth0(
    hass: HomeAssistant,
    mock_refresh_tokens: AsyncMock,
    mock_ayla: dict[str, AsyncMock],
    ayla_vacuum: MagicMock,
    clock: MagicMock,
) -> None:
    """When Ayla refuses its token while running, a new one comes from the refresh token."""
    entry = await setup_entry(hass, TOKEN_DATA)
    coordinator = entry.runtime_data
    assert mock_refresh_tokens.call_count == 1

    online = mock_ayla["list_devices"].return_value
    mock_ayla["list_devices"].side_effect = [SharkIqAuthError("Unauthorized"), online]
    await poll(hass, entry)

    assert coordinator.last_update_success
    assert mock_refresh_tokens.call_count == 2
    assert reauth_flows(hass) == []


async def test_repeated_refusal_does_not_hammer_auth0(
    hass: HomeAssistant,
    mock_refresh_tokens: AsyncMock,
    mock_ayla: dict[str, AsyncMock],
    ayla_vacuum: MagicMock,
    clock: MagicMock,
) -> None:
    """A lasting auth problem leads to one sign-in per retry interval, not one per poll."""
    entry = await setup_entry(hass, TOKEN_DATA)
    coordinator = entry.runtime_data

    mock_ayla["list_devices"].side_effect = SharkIqAuthError("Unauthorized")
    for _ in range(5):
        clock.return_value += 30
        await poll(hass, entry)

    assert not coordinator.last_update_success
    assert mock_refresh_tokens.call_count == 2  # setup + a single retry
    assert reauth_flows(hass) == []

    clock.return_value += SIGN_IN_RETRY_INTERVAL.total_seconds()
    await poll(hass, entry)
    assert mock_refresh_tokens.call_count == 3

    mock_ayla["list_devices"].side_effect = None
    await poll(hass, entry)
    assert coordinator.last_update_success


async def test_refresh_token_revoked_while_running(
    hass: HomeAssistant,
    mock_refresh_tokens: AsyncMock,
    mock_ayla: dict[str, AsyncMock],
    ayla_vacuum: MagicMock,
    clock: MagicMock,
) -> None:
    """A refresh token revoked while running (such as after a password change) starts re-auth."""
    entry = await setup_entry(hass, TOKEN_DATA)

    mock_ayla["list_devices"].side_effect = SharkIqAuthError("Unauthorized")
    mock_refresh_tokens.side_effect = SharkIqReauthRequiredError("invalid_grant")
    await poll(hass, entry)

    assert len(reauth_flows(hass)) == 1

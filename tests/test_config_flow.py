"""Tests for the browser sign-in config flow."""

from unittest.mock import AsyncMock

import aiohttp
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sharkiq.const import DOMAIN
from custom_components.sharkiq.sharkiq_lib import SharkIqReauthRequiredError
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import EMAIL, callback_for, challenge_for, login_url_params, make_id_token

LEGACY_DATA = {"username": "Me@Example.com", "password": "old-password", "region": "elsewhere"}


async def start_flow(hass: HomeAssistant, region: str = "elsewhere") -> dict:
    """Start a user flow and pick the region; returns the browser_login form."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"region": region})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "browser_login"
    return result


async def paste(hass: HomeAssistant, result: dict, pasted: str) -> dict:
    """Submit the browser_login form."""
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"callback_url": pasted})


async def test_user_flow(hass: HomeAssistant, mock_exchange_code: AsyncMock, mock_refresh_tokens) -> None:
    """A sign-in creates an entry that holds a refresh token and no password."""
    result = await start_flow(hass)
    login_url = result["description_placeholders"]["login_url"]
    params = login_url_params(login_url)
    assert login_url.startswith("https://login.sharkninja.com/authorize?")
    assert params["response_type"] == "code"
    assert params["code_challenge_method"] == "S256"

    result = await paste(hass, result, callback_for(login_url, "code-1"))
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == EMAIL
    assert result["data"] == {"username": EMAIL, "region": "elsewhere", "auth0_refresh_token": "r1"}
    assert result["result"].unique_id == EMAIL

    # The code went to Auth0 together with the verifier matching the link's challenge.
    _session, europe, code, code_verifier = mock_exchange_code.call_args.args
    assert (europe, code) == (False, "code-1")
    assert challenge_for(code_verifier) == params["code_challenge"]


async def test_user_flow_europe(hass: HomeAssistant, mock_exchange_code: AsyncMock, mock_refresh_tokens) -> None:
    """The EU region uses Shark's EU login and stores the region."""
    result = await start_flow(hass, "europe")
    login_url = result["description_placeholders"]["login_url"]
    assert login_url.startswith("https://logineu.sharkninja.com/authorize?")

    eu_callback = callback_for(login_url).replace("login.sharkninja.com", "logineu.sharkninja.com")
    result = await paste(hass, result, eu_callback)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["region"] == "europe"
    assert mock_exchange_code.call_args.args[1] is True


@pytest.mark.parametrize(
    "pasted",
    [
        "https://login.sharkninja.com/u/login?state=abc",
        "no idea what to paste",
        "com.sharkninja.shark://login.sharkninja.com/ios/com.sharkninja.shark/callback?code=c&state=from-an-older-link",
    ],
)
async def test_wrong_paste_keeps_link(
    hass: HomeAssistant, mock_exchange_code: AsyncMock, mock_refresh_tokens, pasted: str
) -> None:
    """Pasting the wrong thing costs nothing: no request, same link, and it can be retried."""
    result = await start_flow(hass)
    login_url = result["description_placeholders"]["login_url"]

    result = await paste(hass, result, pasted)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_callback"}
    assert result["description_placeholders"]["login_url"] == login_url
    mock_exchange_code.assert_not_called()

    result = await paste(hass, result, callback_for(login_url))
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (SharkIqReauthRequiredError("Auth0 code exchange failed: HTTP 403 invalid_grant"), "invalid_auth"),
        (aiohttp.ClientConnectionError("no route"), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
        (RuntimeError("boom"), "unknown"),
    ],
)
async def test_failed_exchange_gives_new_link(
    hass: HomeAssistant, mock_exchange_code: AsyncMock, mock_refresh_tokens, failure: Exception, error: str
) -> None:
    """A failed exchange shows an error and a fresh link, and the next attempt works."""
    result = await start_flow(hass)
    first_url = result["description_placeholders"]["login_url"]

    mock_exchange_code.side_effect = failure
    result = await paste(hass, result, callback_for(first_url))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    second_url = result["description_placeholders"]["login_url"]
    assert login_url_params(second_url)["state"] != login_url_params(first_url)["state"]
    assert login_url_params(second_url)["code_challenge"] != login_url_params(first_url)["code_challenge"]

    # The redirect of the first link no longer matches.
    result = await paste(hass, result, callback_for(first_url))
    assert result["errors"] == {"base": "invalid_callback"}

    mock_exchange_code.side_effect = None
    result = await paste(hass, result, callback_for(second_url))
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_already_configured(hass: HomeAssistant, mock_exchange_code: AsyncMock) -> None:
    """The same account cannot be added twice."""
    MockConfigEntry(domain=DOMAIN, unique_id=EMAIL, data={"username": EMAIL}).add_to_hass(hass)

    result = await start_flow(hass)
    result = await paste(hass, result, callback_for(result["description_placeholders"]["login_url"]))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_replaces_password_with_token(
    hass: HomeAssistant, mock_exchange_code: AsyncMock, mock_refresh_tokens
) -> None:
    """Re-auth of an entry from the password-based integration stores a token and drops the password."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="Me@Example.com", data=LEGACY_DATA)
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "browser_login"

    result = await paste(hass, result, callback_for(result["description_placeholders"]["login_url"]))
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data == {"username": "Me@Example.com", "region": "elsewhere", "auth0_refresh_token": "r1"}
    assert entry.unique_id == "Me@Example.com"


async def test_reauth_europe_uses_eu_login(hass: HomeAssistant, mock_exchange_code: AsyncMock) -> None:
    """Re-auth takes the region from the entry."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL, data={**LEGACY_DATA, "region": "europe"})
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["description_placeholders"]["login_url"].startswith("https://logineu.sharkninja.com/")


async def test_reauth_with_other_account(hass: HomeAssistant, mock_exchange_code: AsyncMock) -> None:
    """Signing in to a different account during re-auth changes nothing."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="Me@Example.com", data=LEGACY_DATA)
    entry.add_to_hass(hass)
    mock_exchange_code.return_value = {"id_token": make_id_token("other@example.com"), "refresh_token": "r9"}

    result = await entry.start_reauth_flow(hass)
    result = await paste(hass, result, callback_for(result["description_placeholders"]["login_url"]))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data == LEGACY_DATA

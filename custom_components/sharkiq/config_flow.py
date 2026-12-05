"""Config flow for Shark IQ integration.

The user signs in on Shark's own login page in their browser and pastes the
address that page redirects to.  Home Assistant never sees the password; it
keeps the refresh token that the sign-in produces.
"""

import asyncio
from collections.abc import Mapping
from typing import Any, override

import aiohttp
import probatio

from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_REGION, CONF_USERNAME
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    API_TIMEOUT,
    CONF_AUTH0_REFRESH_TOKEN,
    CONF_CALLBACK_URL,
    DOMAIN,
    LOGGER,
    SHARKIQ_REGION_DEFAULT,
    SHARKIQ_REGION_EUROPE,
    SHARKIQ_REGION_OPTIONS,
)
from .sharkiq_lib import Auth0Client, AylaApi, SharkIqAuthError, get_ayla_api

REGION_SCHEMA = probatio.Schema(
    {
        probatio.Required(
            CONF_REGION, default=SHARKIQ_REGION_DEFAULT
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=SHARKIQ_REGION_OPTIONS, translation_key="region"
            ),
        ),
    }
)

CALLBACK_SCHEMA = probatio.Schema({probatio.Required(probatio.Secret(CONF_CALLBACK_URL)): str})

DEFAULT_TITLE = "Shark IQ"


class SharkIqConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Shark IQ."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._region: str = SHARKIQ_REGION_DEFAULT
        self._code_verifier: str | None = None
        self._state: str | None = None
        self._login_url: str | None = None

    @property
    def _europe(self) -> bool:
        return self._region == SHARKIQ_REGION_EUROPE

    def _new_login_url(self) -> None:
        """Start a new sign-in attempt: new PKCE pair, new state, new link."""
        self._code_verifier, code_challenge = Auth0Client.generate_pkce_pair()
        self._state = Auth0Client.generate_state()
        self._login_url = Auth0Client.build_authorize_url(
            self._europe, code_challenge, self._state
        )

    @override
    async def async_step_user(
        self, user_input: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Ask for the region, then go on to the browser sign-in."""
        if user_input is not None:
            self._region = user_input[CONF_REGION]
            return await self.async_step_browser_login()

        return self.async_show_form(step_id="user", data_schema=REGION_SCHEMA)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-auth: the stored sign-in is missing or no longer valid."""
        self._region = entry_data.get(CONF_REGION, SHARKIQ_REGION_DEFAULT)
        return await self.async_step_browser_login()

    async def async_step_browser_login(
        self, user_input: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Show the sign-in link and take the pasted redirect address."""
        errors: dict[str, str] = {}

        if user_input is not None and self._code_verifier is not None:
            try:
                code = Auth0Client.parse_callback(
                    user_input[CONF_CALLBACK_URL], self._state, self._europe
                )
            except SharkIqAuthError as err:
                # Nothing was sent to Shark, so the link shown stays usable.
                LOGGER.warning("Shark sign-in address not accepted: %s", err)
                errors["base"] = "invalid_callback"
            else:
                ayla_api, error = await self._async_sign_in(code, self._code_verifier)
                if ayla_api is not None:
                    return await self._async_finish(ayla_api)
                errors["base"] = error
                # The code is single-use, so the next attempt needs a new link.
                self._login_url = None

        if self._login_url is None:
            self._new_login_url()

        return self.async_show_form(
            step_id="browser_login",
            data_schema=CALLBACK_SCHEMA,
            errors=errors,
            description_placeholders={"login_url": self._login_url},
        )

    async def _async_sign_in(
        self, code: str, code_verifier: str
    ) -> tuple[AylaApi | None, str]:
        """Exchange the code for tokens and sign in.  Returns (api, error key)."""
        ayla_api = get_ayla_api(
            websession=async_get_clientsession(self.hass),
            europe=self._europe,
        )
        try:
            async with asyncio.timeout(API_TIMEOUT):
                await ayla_api.async_sign_in_with_code(code, code_verifier)
        except (TimeoutError, aiohttp.ClientError) as err:
            LOGGER.error("Unable to connect to Shark services: %s", err)
            return None, "cannot_connect"
        except SharkIqAuthError as err:
            LOGGER.error("Shark sign-in failed: %s", err)
            return None, "invalid_auth"
        except Exception:
            LOGGER.exception("Unexpected exception during Shark sign-in")
            return None, "unknown"
        return ayla_api, ""

    async def _async_finish(self, ayla_api: AylaApi) -> ConfigFlowResult:
        """Store the refresh token in a new or the re-authenticated entry."""
        email = ayla_api.email
        data = {
            CONF_USERNAME: email,
            CONF_REGION: self._region,
            CONF_AUTH0_REFRESH_TOKEN: ayla_api.auth0_refresh_token,
        }

        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            if (
                entry.unique_id
                and email
                and entry.unique_id.casefold() != email.casefold()
            ):
                return self.async_abort(reason="wrong_account")
            # Replace the data outright, which also drops a stored password.
            data[CONF_USERNAME] = entry.data.get(CONF_USERNAME) or email
            return self.async_update_reload_and_abort(entry, data=data)

        if email:
            await self.async_set_unique_id(email)
            self._abort_if_unique_id_configured()
        return self.async_create_entry(title=email or DEFAULT_TITLE, data=data)

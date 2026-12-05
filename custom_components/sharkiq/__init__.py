"""Shark IQ Integration."""

import asyncio
from contextlib import suppress

import aiohttp

from homeassistant.const import CONF_REGION
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .const import (
    API_TIMEOUT,
    CONF_AUTH0_REFRESH_TOKEN,
    DEVICE_LOAD_TIMEOUT,
    DOMAIN,
    LOGGER,
    PLATFORMS,
    SHARKIQ_REGION_DEFAULT,
    SHARKIQ_REGION_EUROPE,
)
from .coordinator import SharkIqConfigEntry, SharkIqUpdateCoordinator
from .services import async_setup_services
from .sharkiq_lib import (
    SharkIqAuthError,
    SharkIqAuthExpiringError,
    SharkIqError,
    SharkIqNotAuthedError,
    SharkIqReauthRequiredError,
    SkegoxApi,
    get_ayla_api,
)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the component."""
    async_setup_services(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, config_entry: SharkIqConfigEntry
) -> bool:
    """Initialize the sharkiq platform via config entry.

    Returns a boolean, as custom integrations may, so that this also loads on
    Home Assistant releases that do not accept None yet.
    """
    if CONF_REGION not in config_entry.data:
        hass.config_entries.async_update_entry(
            config_entry,
            data={**config_entry.data, CONF_REGION: SHARKIQ_REGION_DEFAULT},
        )

    refresh_token = config_entry.data.get(CONF_AUTH0_REFRESH_TOKEN)
    if not refresh_token:
        # An entry from the password-based integration.  Its password is not
        # used: scripted password logins are what gets Shark accounts locked.
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="browser_login_required",
        )

    @callback
    def async_save_refresh_token(new_refresh_token: str) -> None:
        """Keep the refresh token when Auth0 replaces it."""
        hass.config_entries.async_update_entry(
            config_entry,
            data={**config_entry.data, CONF_AUTH0_REFRESH_TOKEN: new_refresh_token},
        )

    ayla_api = get_ayla_api(
        websession=async_get_clientsession(hass),
        europe=(config_entry.data[CONF_REGION] == SHARKIQ_REGION_EUROPE),
        auth0_refresh_token=refresh_token,
        on_auth0_token_update=async_save_refresh_token,
    )

    try:
        async with asyncio.timeout(API_TIMEOUT):
            LOGGER.debug("Initialize connection to Ayla networks API")
            await ayla_api.async_sign_in()
    except SharkIqReauthRequiredError as exc:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="browser_login_required",
        ) from exc
    except (SharkIqAuthError, TimeoutError, aiohttp.ClientError) as exc:
        # Rate limiting, an outage, a network problem: worth trying again later.
        raise ConfigEntryNotReady(
            f"Error signing in to the Shark IQ API: {exc}"
        ) from exc

    # Vacuums are on Shark's older Ayla service, on its newer one, or on both.
    shark_vacs = await ayla_api.async_get_devices(False)
    try:
        async with asyncio.timeout(DEVICE_LOAD_TIMEOUT):
            shark_vacs += await SkegoxApi(ayla_api).async_get_devices()
    except (SharkIqError, TimeoutError, aiohttp.ClientError) as exc:
        if not shark_vacs:
            raise ConfigEntryNotReady(
                f"Error loading devices from Shark: {exc}"
            ) from exc
        LOGGER.warning(
            "Could not load devices from Shark's newer service, continuing with "
            "the %d found on Ayla: %s",
            len(shark_vacs),
            exc,
        )
    device_names = ", ".join(d.name for d in shark_vacs)
    LOGGER.debug("Found %d Shark IQ device(s): %s", len(shark_vacs), device_names)
    coordinator = SharkIqUpdateCoordinator(hass, config_entry, ayla_api, shark_vacs)

    await coordinator.async_config_entry_first_refresh()

    config_entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)
    return True


async def async_disconnect_or_timeout(coordinator: SharkIqUpdateCoordinator):
    """Disconnect to vacuum."""
    LOGGER.debug("Disconnecting from Ayla Api")
    async with asyncio.timeout(5):
        with suppress(
            SharkIqAuthError, SharkIqAuthExpiringError, SharkIqNotAuthedError
        ):
            await coordinator.ayla_api.async_sign_out()


async def async_update_options(hass: HomeAssistant, config_entry):
    """Update options."""
    await hass.config_entries.async_reload(config_entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, config_entry: SharkIqConfigEntry
) -> bool:
    """Unload a config entry."""
    if not await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS):
        return False
    with suppress(SharkIqAuthError):
        await async_disconnect_or_timeout(coordinator=config_entry.runtime_data)
    return True

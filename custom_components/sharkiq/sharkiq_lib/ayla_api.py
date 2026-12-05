"""
Simple implementation of the Ayla networks API

Shark IQ robots use the Ayla networks IoT API to communicate with the device.  Documentation can be
found at:
    - https://developer.aylanetworks.com/apibrowser/
    - https://docs.aylanetworks.com/cloud-services/api-browser/
"""

import aiohttp
import requests

from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional
from .auth0 import Auth0Client
from .const import (
    DEVICE_URL,
    EU_DEVICE_URL,
    EU_LOGIN_URL,
    EU_SHARK_APP_ID,
    EU_SHARK_APP_SECRET,
    LOGIN_URL,
    SHARK_APP_ID,
    SHARK_APP_SECRET,
)
from .exc import (
    SharkIqAuthError,
    SharkIqAuthExpiringError,
    SharkIqNotAuthedError,
    SharkIqReauthRequiredError,
)
from .sharkiq import SharkIqVacuum

def get_ayla_api(
    *,
    websession: Optional[aiohttp.ClientSession] = None,
    europe: bool = False,
    verify_ssl: bool = True,
    auth0_refresh_token: Optional[str] = None,
    on_auth0_token_update: Optional[Callable[[str], None]] = None,
):
    """Build the regional Ayla client for a browser-authorized Shark account."""
    return AylaApi(
        EU_SHARK_APP_ID if europe else SHARK_APP_ID,
        EU_SHARK_APP_SECRET if europe else SHARK_APP_SECRET,
        websession=websession,
        europe=europe,
        verify_ssl=verify_ssl,
        auth0_refresh_token=auth0_refresh_token,
        on_auth0_token_update=on_auth0_token_update,
    )


class AylaApi:
    """Simple Ayla Networks API wrapper."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        websession: Optional[aiohttp.ClientSession] = None,
        europe: bool = False,
        verify_ssl: bool = True,
        auth0_refresh_token: Optional[str] = None,
        on_auth0_token_update: Optional[Callable[[str], None]] = None,
    ):
        self._email: str | None = None
        self._auth0_id_token = None  # type: Optional[str]
        self._auth0_refresh_token = auth0_refresh_token
        self._on_auth0_token_update = on_auth0_token_update
        self._access_token = None  # type: Optional[str]
        self._refresh_token = None  # type: Optional[str]
        self._auth_expiration = None  # type: Optional[datetime]
        self._is_authed = False  # type: bool
        self._app_id = app_id
        self._app_secret = app_secret
        self.websession = websession
        self.europe = europe
        # Allow disabling SSL verification if the Ayla host presents a mismatched cert in some environments.
        self.verify_ssl = verify_ssl

    async def ensure_session(self) -> aiohttp.ClientSession:
        """
        Ensure that we have an aiohttp ClientSession.
        
        Returns:
            An aiohttp ClientSession.
        """
        if self.websession is None:
            self.websession = aiohttp.ClientSession()
        return self.websession

    @property
    def _login_data(self) -> Dict[str, Dict]:
        """
        Prettily formatted data for the login flow.
        
        Returns:
            A dict containing the login data.
        """
        return {
            "app_id": self._app_id,
            "app_secret": self._app_secret,
            "token": self._auth0_id_token
        }
    
    def _set_credentials(self, status_code: int, login_result: Dict):
        """
        Update the internal credentials store.
        
        Args:
            status_code: The status code of the login response.
            login_result: The result of the login response.
        """
        if (
            not 200 <= status_code < 300
            or not isinstance(login_result, dict)
            or not isinstance(login_result.get("access_token"), str)
            or not login_result["access_token"]
            or not isinstance(login_result.get("refresh_token"), str)
            or not login_result["refresh_token"]
            or not isinstance(login_result.get("expires_in"), (int, float))
        ):
            raise SharkIqAuthError(f"Ayla sign-in failed: HTTP {status_code}")

        self._access_token = login_result["access_token"]
        self._refresh_token = login_result["refresh_token"]
        self._auth_expiration = datetime.now() + timedelta(seconds=login_result["expires_in"])
        self._is_authed = (status_code < 400)

    @property
    def auth0_refresh_token(self) -> Optional[str]:
        """
        The Auth0 refresh token from a browser sign-in, to be saved for next time.

        Returns:
            The refresh token, or None if no browser sign-in has happened.
        """
        return self._auth0_refresh_token

    @property
    def auth0_id_token(self) -> Optional[str]:
        """
        The current Auth0 id_token, which also authenticates to Shark's newer device service.
        """
        return self._auth0_id_token

    @property
    def auth0_token_expiring_soon(self) -> bool:
        """
        Return true if there is no Auth0 id_token or it expires within five minutes.

        ``async_sign_in()`` gets a new one.
        """
        if not self._auth0_id_token:
            return True
        expires = Auth0Client.decode_id_token_claims(self._auth0_id_token).get("exp")
        if not isinstance(expires, (int, float)):
            return False  # no expiry to go by; a refused request will tell
        return datetime.now().timestamp() > expires - 300

    @property
    def email(self) -> Optional[str]:
        """
        The account's email address, as given or as reported by Auth0 after sign-in.
        """
        return self._email

    def _store_auth0_tokens(self, token_data: Dict):
        """
        Keep the tokens from an Auth0 token response.

        Args:
            token_data: The response of a code exchange or token refresh.
        """
        self._auth0_id_token = token_data["id_token"]
        if not self._email:
            self._email = Auth0Client.decode_id_token_claims(self._auth0_id_token).get("email")
        new_refresh_token = token_data.get("refresh_token")
        if new_refresh_token and new_refresh_token != self._auth0_refresh_token:
            self._auth0_refresh_token = new_refresh_token
            if self._on_auth0_token_update is not None:
                self._on_auth0_token_update(new_refresh_token)

    async def async_sign_in_with_code(self, code: str, code_verifier: str):
        """
        Finish a browser sign-in and authenticate to the Ayla API.

        Args:
            code: The authorization code, from ``Auth0Client.parse_callback``.
            code_verifier: The verifier half of the PKCE pair used for the login URL.

        Returns:
            The Ayla access token.  ``auth0_refresh_token`` is set afterwards.
        """
        ayla_client = await self.ensure_session()
        token_data = await Auth0Client.exchange_code(
            ayla_client, self.europe, code, code_verifier, verify_ssl=self.verify_ssl
        )
        if not token_data.get("refresh_token"):
            raise SharkIqAuthError("Auth0 did not return a refresh token")
        self._store_auth0_tokens(token_data)
        return await self._ayla_token_sign_in(ayla_client)

    async def async_sign_in(self):
        """Refresh the browser-authorized Shark session and sign in to Ayla."""
        if not self._auth0_refresh_token:
            raise SharkIqReauthRequiredError()

        ayla_client = await self.ensure_session()
        token_data = await Auth0Client.refresh_tokens(
            ayla_client, self.europe, self._auth0_refresh_token, verify_ssl=self.verify_ssl
        )
        self._store_auth0_tokens(token_data)
        return await self._ayla_token_sign_in(ayla_client)

    async def _ayla_token_sign_in(self, ayla_client: aiohttp.ClientSession):
        """
        Exchange the Auth0 id_token for Ayla credentials.

        Returns:
            The Ayla access token.
        """
        login_data = self._login_data
        login_url = f"{EU_LOGIN_URL if self.europe else LOGIN_URL}/api/v1/token_sign_in"
        async with ayla_client.post(
            login_url,
            json=login_data,
            ssl=self.verify_ssl,
            timeout=15,
        ) as r2:
            try:
                login_json = await r2.json()
            except Exception:
                login_json = {"errors": await r2.text()}
            self._set_credentials(r2.status, login_json)
        return self._access_token


    async def async_refresh_auth(self):
        """
        Refresh the authentication synchronously.
        """
        refresh_data = {"user": {"refresh_token": self._refresh_token}}
        ayla_client = await self.ensure_session()
        async with ayla_client.post(f"{EU_LOGIN_URL if self.europe else LOGIN_URL:s}/users/refresh_token.json", json=refresh_data) as resp:
            self._set_credentials(resp.status, await resp.json())

    @property
    def sign_out_data(self) -> Dict:
        """
        Payload for the sign_out call.
        
        Returns:
            A dict containing the sign out data.
        """
        return {"user": {"access_token": self._access_token}}

    def _clear_auth(self):
        """
        Clear authentication state.
        """
        self._is_authed = False
        self._access_token = None
        self._refresh_token = None
        self._auth_expiration = None

    async def async_sign_out(self):
        """
        Sign out and invalidate the access token.
        """
        ayla_client = await self.ensure_session()
        async with ayla_client.post(f"{EU_LOGIN_URL if self.europe else LOGIN_URL:s}/users/sign_out.json", json=self.sign_out_data) as _:
            pass
        self._clear_auth()

    @property
    def auth_expiration(self) -> Optional[datetime]:
        """
        Get the time at which the authentication expires.
        
        Returns:
            The time at which the authentication expires.
        """
        if not self._is_authed:
            return None
        elif self._auth_expiration is None:  # This should not happen, but let's be ready if it does...
            raise SharkIqNotAuthedError("Invalid state.  Please reauthorize.")
        else:
            return self._auth_expiration

    @property
    def token_expired(self) -> bool:
        """
        Return true if the token has already expired.
        
        Returns:
            True if the token has already expired.
        """
        if self.auth_expiration is None:
            return True
        return datetime.now() > self.auth_expiration

    @property
    def token_expiring_soon(self) -> bool:
        """
        Return true if the token will expire soon.
        
        Returns:
            True if the token will expire soon.
        """
        if self.auth_expiration is None:
            return True
        return datetime.now() > self.auth_expiration - timedelta(seconds=600)  # Prevent timeout immediately following

    def check_auth(self, raise_expiring_soon=True):
        """
        Confirm authentication status.
        
        Args:
            raise_expiring_soon: Raise an exception if the token will expire soon.

        Raises:
            SharkIqAuthExpiringError: If the token will expire soon.
            SharkIqAuthError: If the token has already expired.
        """
        if not self._access_token or not self._is_authed or self.token_expired:
            self._is_authed = False
            raise SharkIqNotAuthedError()
        elif raise_expiring_soon and self.token_expiring_soon:
            raise SharkIqAuthExpiringError()

    @property
    def auth_header(self) -> Dict[str, str]:
        """
        Get the authorization header.

        Returns:
            The authorization header.
        """
        self.check_auth()
        return {"Authorization": f"auth_token {self._access_token:s}"}

    def _get_headers(self, fn_kwargs) -> Dict[str, str]:
        """
        Extract the headers element from fn_kwargs, removing it if it exists
        and updating with self.auth_header.

        Args:
            fn_kwargs: The kwargs passed to the function.

        Returns:
            The headers.
        """
        try:
            headers = fn_kwargs['headers']
        except KeyError:
            headers = {}
        else:
            del fn_kwargs['headers']
        headers.update(self.auth_header)
        return headers

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        """
        Make a request to the Ayla API.

        Args:
            method: The HTTP method to use.
            url: The URL to request.
            **kwargs: Additional keyword arguments to pass to requests.

        Returns:
            The response from the request.
        """
        headers = self._get_headers(kwargs)
        return requests.request(method, url, headers=headers, verify=self.verify_ssl, **kwargs)

    async def async_request(self, http_method: str, url: str, **kwargs):
        """
        Make a request to the Ayla API.
        
        Args:
            http_method: The HTTP method to use.
            url: The URL to request.
            **kwargs: Additional keyword arguments to pass to requests.

        Returns:
            The response from the request.
        """
        ayla_client = await self.ensure_session()
        headers = self._get_headers(kwargs)
        result = ayla_client.request(http_method, url, headers=headers, ssl=self.verify_ssl, **kwargs)

        return result

    def list_devices(self) -> List[Dict]:
        """
        List the devices on the account.

        Returns:
            A list of devices.
        """
        resp = self.request("get", f"{EU_DEVICE_URL if self.europe else DEVICE_URL:s}/apiv1/devices.json")
        devices = resp.json()
        if resp.status_code == 401:
            raise SharkIqAuthError("Ayla refused the device list request: HTTP 401")
        return [d["device"] for d in devices]

    async def async_list_devices(self) -> List[Dict]:
        """
        List the devices on the account.

        Returns:
            A list of devices.
        """
        async with await self.async_request("get", f"{EU_DEVICE_URL if self.europe else DEVICE_URL:s}/apiv1/devices.json") as resp:
            devices = await resp.json()
            if resp.status == 401:
                raise SharkIqAuthError("Ayla refused the device list request: HTTP 401")
        return [d["device"] for d in devices]

    def get_devices(self, update: bool = True) -> List[SharkIqVacuum]:
        """
        Get the devices on the account.
        
        Args:
            update: Update the device list if it is out of date.

        Returns:
            A list of devices.
        """
        devices = [SharkIqVacuum(self, d, europe=self.europe) for d in self.list_devices()]
        if update:
            for device in devices:
                device.get_metadata()
                device.update()
        return devices

    async def async_get_devices(self, update: bool = True) -> List[SharkIqVacuum]:
        """
        Get the devices on the account.

        Args:
            update: Update the device list if it is out of date.
        
        Returns:
            A list of devices.
        """
        devices = [SharkIqVacuum(self, d, europe=self.europe) for d in await self.async_list_devices()]
        if update:
            for device in devices:
                await device.async_get_metadata()
                await device.async_update()
        return devices
    
    async def async_close_session(self):
        """
        Close the shared aiohttp ClientSession.

        This should be called when you are finished with the AylaApi object.
        """
        shared_session = self.ensure_session()
        if shared_session is not None:
            shared_session.close()

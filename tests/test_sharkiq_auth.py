"""Offline regressions for Shark browser sign-in and credential handling."""

import json
import unittest
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

from custom_components.sharkiq.sharkiq_lib import (
    Auth0Client,
    SharkIqAuthError,
    SharkIqReauthRequiredError,
    get_ayla_api,
)
from custom_components.sharkiq.sharkiq_lib.const import AUTH0_REDIRECT_URI, EU_AUTH0_REDIRECT_URI


class CallbackTests(unittest.TestCase):
    def test_region_and_state_are_bound_to_the_login_link(self):
        for europe, redirect in ((False, AUTH0_REDIRECT_URI), (True, EU_AUTH0_REDIRECT_URI)):
            with self.subTest(europe=europe):
                state = Auth0Client.generate_state()
                _, challenge = Auth0Client.generate_pkce_pair()
                url = Auth0Client.build_authorize_url(europe, challenge, state)
                params = parse_qs(urlsplit(url).query)
                self.assertEqual(params["redirect_uri"], [redirect])
                self.assertEqual(params["state"], [state])
                callback = f"{redirect}?state={state}&code=sample"
                self.assertEqual(Auth0Client.parse_callback(callback, state, europe), "sample")

    def test_incomplete_mismatched_and_duplicate_callbacks_are_rejected(self):
        for callback in (
            "sample-code",
            "?state=s&code=c",
            "https://example.test/callback?state=s&code=c",
            EU_AUTH0_REDIRECT_URI + "?state=s&code=c",
            AUTH0_REDIRECT_URI + "/other?state=s&code=c",
            AUTH0_REDIRECT_URI + "?code=c",
            AUTH0_REDIRECT_URI + "?state=old&code=c",
            AUTH0_REDIRECT_URI + "?state=s&state=old&code=c",
            AUTH0_REDIRECT_URI + "?state=s&code=",
            AUTH0_REDIRECT_URI + "?state=s&code=c&code=duplicate",
            AUTH0_REDIRECT_URI + "?state=s&code=c#ignored",
            AUTH0_REDIRECT_URI + "?state=s&error=denied&error_description=sensitive-detail",
        ):
            with self.subTest(callback=callback), self.assertRaises(SharkIqAuthError) as error:
                Auth0Client.parse_callback(callback, "s", False)
            self.assertNotIn("sensitive-detail", str(error.exception))


class TokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_revoked_refresh_is_classified_without_logging_provider_details(self):
        session = MagicMock()
        response = MagicMock(status=403)
        response.text = AsyncMock(return_value=json.dumps({
            "error": "invalid_grant", "error_description": "echoed-private-token",
        }))
        session.post.return_value.__aenter__.return_value = response

        with self.assertRaises(SharkIqReauthRequiredError) as error:
            await Auth0Client.refresh_tokens(session, False, "old-refresh-token")
        self.assertIn("403", str(error.exception))
        self.assertNotIn("echoed-private-token", str(error.exception))

    def test_ayla_rejects_partial_response_without_exposing_tokens(self):
        api = get_ayla_api()
        for status in (200, 401, 503):
            with self.subTest(status=status), self.assertRaises(SharkIqAuthError) as error:
                api._set_credentials(status, {"refresh_token": "partial-private-token"})
            self.assertIn(str(status), str(error.exception))
            self.assertNotIn("partial-private-token", str(error.exception))

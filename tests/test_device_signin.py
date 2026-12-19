import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from project_controller.device_signin import (
    DeviceSignIn,
    SignInError,
    _NoRedirect,
    post_device_form,
)

CLIENT_ID = "Iv1." + "a" * 16


def challenge(**changes):
    return {
        "device_code": "a" * 40,
        "user_code": "WDJB-MJHT",
        "verification_uri": "https://github.com/login/device",
        "expires_in": 900,
        "interval": 5,
        **changes,
    }


class DeviceSignInTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=100)
        self.post = Mock(return_value=challenge())
        self.flow = DeviceSignIn(CLIENT_ID, post=self.post, clock=self.clock)

    def test_only_official_activation_page_and_user_code_are_presented(self):
        shown = self.flow.start()
        self.assertEqual(shown, ("WDJB-MJHT", "https://github.com/login/device"))
        self.post.assert_called_once_with("https://github.com/login/device/code", {"client_id": CLIENT_ID, "scope": ""})

    def test_invalid_activation_url_is_never_used(self):
        self.post.return_value = challenge(verification_uri="https://github.com.example.com/login/device")
        with self.assertRaises(SignInError):
            self.flow.start()

    def test_pending_and_slow_down_set_minimum_time_between_requests(self):
        self.flow.start()
        self.post.side_effect = [
            {"error": "authorization_pending"},
            {"error": "slow_down", "interval": 10},
            {"token_type": "bearer", "scope": "", "access_token": "gho_" + "Z" * 36},
        ]
        for when in (104, 105, 109, 110, 119):
            self.clock.return_value = when
            self.assertIsNone(self.flow.poll())
        self.assertEqual(self.post.call_count, 3)
        self.clock.return_value = 120
        self.assertEqual(self.flow.poll(), "gho_" + "Z" * 36)
        self.assertEqual(self.post.call_args.args[0], "https://github.com/login/oauth/access_token")
        self.assertEqual(self.post.call_args.args[1]["device_code"], "a" * 40)
        self.assertIsNone(self.flow.poll())

    def test_cancel_and_expiry_do_not_send_a_poll(self):
        self.flow.start()
        self.clock.return_value = 1000
        with self.assertRaisesRegex(SignInError, "expired"):
            self.flow.poll()
        self.flow.start()
        self.flow.cancel()
        self.clock.return_value = 1010
        self.assertIsNone(self.flow.poll())
        self.assertEqual(self.post.call_count, 2)

    def test_deny_does_not_retry_or_display_server_supplied_text(self):
        self.flow.start()
        self.clock.return_value = 105
        self.post.return_value = {"error": "access_denied", "error_description": "sensitive server text"}
        with self.assertRaisesRegex(SignInError, "^GitHub authorization was denied.$"):
            self.flow.poll()
        self.assertIsNone(self.flow.poll())
        self.assertEqual(self.post.call_count, 2)

    def test_legacy_or_broader_token_not_accepted(self):
        self.flow.start()
        self.clock.return_value = 105
        self.post.return_value = {"token_type": "bearer", "scope": "repo", "access_token": "gho_" + "Z" * 36}
        with self.assertRaises(SignInError):
            self.flow.poll()
        self.assertIsNone(self.flow.poll())

    def test_github_app_token_is_rejected_even_with_empty_scope(self):
        self.flow.start()
        self.clock.return_value = 105
        self.post.return_value = {"token_type": "bearer", "scope": "", "access_token": "ghu_" + "Z" * 36}
        with self.assertRaises(SignInError):
            self.flow.poll()

    def test_transport_refuses_redirect_and_not_exposes_request(self):
        self.assertIsNone(_NoRedirect().redirect_request(None, None, 307, "Redirect", {}, "https://example.com"))
        with patch("project_controller.device_signin.build_opener") as make:
            make.return_value.open.side_effect = HTTPError("https://github.com/login/device/code", 307, "", {}, None)
            with self.assertRaisesRegex(SignInError, "^GitHub sign-in is unavailable.$"):
                post_device_form("https://github.com/login/device/code", {"client_id": CLIENT_ID})
            self.assertIsInstance(make.call_args.args[0], _NoRedirect)

    def test_transport_rejects_non_device_destination_without_io(self):
        with patch("project_controller.device_signin.build_opener") as make:
            with self.assertRaises(SignInError):
                post_device_form("https://github.com/api/anything", {"client_id": CLIENT_ID})
            make.assert_not_called()

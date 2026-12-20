import unittest
from queue import Queue
from threading import Event
from unittest.mock import Mock

from project_controller.beginner_signin import SignInController, SignInRequest
from project_controller.device_signin import SignInError


class SignInRequestTests(unittest.TestCase):
    def setUp(self):
        self.done = Event()
        self.flow = Mock()
        self.flow.start.return_value = ("WDJB-MJHT", "https://github.com/login/device")
        self.request = SignInRequest(lambda: self.flow, self.done.set)

    def test_connect_yields_code_then_token_without_double_start(self):
        ready = Event()
        self.flow.poll.side_effect = lambda: "token" if ready.is_set() else None
        self.addCleanup(self.request.cancel)
        self.assertTrue(self.request.start())
        self.assertFalse(self.request.start())
        self.assertEqual(self.request.events.get(timeout=2),
                         ("code", ("WDJB-MJHT", "https://github.com/login/device")))
        ready.set()
        self.assertEqual(self.request.events.get(timeout=2), ("connected", "token"))
        self.assertTrue(self.done.wait(2))

    def test_cancel_during_inflight_poll_ignores_late_token(self):
        release = Event()
        polling = Event()
        self.addCleanup(release.set)

        def poll():
            polling.set()
            release.wait(5)
            return "late token"

        self.flow.poll.side_effect = poll
        self.assertTrue(self.request.start())
        self.assertEqual(self.request.events.get(timeout=2)[0], "code")
        self.assertTrue(polling.wait(2))
        self.request.cancel()
        release.set()
        self.assertTrue(self.done.wait(2))
        self.assertTrue(self.request.events.empty())

    def test_failure_messages_do_not_forward_error_text_or_credentials(self):
        self.flow.start.side_effect = SignInError("untrusted detail")
        self.request.start()
        self.assertEqual(self.request.events.get(timeout=2), ("error", None))
        self.assertTrue(self.done.wait(2))

    def test_unexpected_error_is_terminal_and_sanitized(self):
        self.flow.start.side_effect = RuntimeError("untrusted detail")
        self.request.start()
        self.assertEqual(self.request.events.get(timeout=2), ("error", None))
        self.assertTrue(self.done.wait(2))


class SignInControllerTests(unittest.TestCase):
    def test_cancelled_callback_never_dequeues_code_or_opens_browser(self):
        later = []
        open_page = Mock()
        stale, fresh = Mock(events=Queue()), Mock(events=Queue())
        requests = Mock(side_effect=(stale, fresh))
        controller = SignInController(requests, later.append, Mock(), Mock(), open_page)
        controller.toggle(check_running=False)
        stale.events.put(("code", ("OLD", "https://github.com/login/device")))
        controller.toggle(check_running=False)
        stale.cancel.assert_called_once_with()
        controller.toggle(check_running=False)
        later.pop(0)()
        open_page.assert_not_called()
        self.assertIsNone(controller.token)
        self.assertTrue(controller.in_progress)
        fresh.events.put(("connected", "fresh token"))
        later.pop(0)()
        self.assertEqual(controller.token, "fresh token")
        self.assertFalse(controller.in_progress)
        self.assertEqual(later, [])

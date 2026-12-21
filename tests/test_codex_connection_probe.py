"""Coordinated Codex connection checks use synthetic outcomes only."""

import json
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

from project_controller.codex_connection_probe import (
    PROBE_REQUEST,
    ProbeOutput,
    check_connection,
)


def completed(answer: str = "360") -> ProbeOutput:
    events = [
        {"type": "thread.started", "thread_id": "test"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "item", "type": "agent_message", "text": answer}},
        {"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}},
    ]
    text = "".join(json.dumps(event) + "\n" for event in events)
    return ProbeOutput(text.encode(), 0)


class CodexConnectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.transport = Mock()
        self.transport.uses_subscription.return_value = True
        self.transport.submit.return_value = completed()

    def check(self, confirmed=True):
        return check_connection(self.root, self.transport, confirmed=confirmed)

    def test_no_confirmation_means_no_inspection_or_dispatch(self):
        self.assertEqual(self.check(False), "confirmation_required")
        self.assertEqual(self.transport.mock_calls, [])

    def test_other_auth_never_dispatches_and_does_not_consume_attempt(self):
        self.transport.uses_subscription.return_value = False
        self.assertEqual(self.check(), "subscription_unconfirmed")
        self.transport.submit.assert_not_called()
        self.transport.uses_subscription.return_value = True
        self.assertEqual(self.check(), "connected")

    def test_only_fixed_prompt_and_same_state_cannot_send_twice(self):
        self.assertEqual(self.check(), "connected")
        self.assertEqual(self.check(), "already_started")
        self.transport.submit.assert_called_once_with(PROBE_REQUEST)

    def test_unknown_after_start_is_not_retried(self):
        self.transport.submit.side_effect = TimeoutError
        self.assertEqual(self.check(), "unknown")
        self.assertEqual(self.check(), "already_started")
        self.transport.submit.assert_called_once()

    def test_process_timeout_is_unknown_and_consumes_attempt(self):
        self.transport.submit.side_effect = subprocess.TimeoutExpired("synthetic transport", 1)
        self.assertEqual(self.check(), "unknown")
        self.assertEqual(self.check(), "already_started")
        self.transport.submit.assert_called_once()

    def test_wrong_answer_or_truncated_response_is_not_connection_evidence(self):
        self.transport.submit.return_value = completed("other")
        self.assertEqual(self.check(), "unknown")
        with tempfile.TemporaryDirectory() as name:
            self.transport.submit.return_value = ProbeOutput(completed().data[:-1], 0)
            self.assertEqual(check_connection(Path(name), self.transport, confirmed=True), "unknown")

    def test_parallel_confirmations_can_claim_only_one_attempt(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(lambda _: self.check(), range(6)))
        self.assertEqual(outcomes.count("connected"), 1)
        self.assertEqual(outcomes.count("already_started"), 5)
        self.transport.submit.assert_called_once()

    def test_missing_state_directory_fails_without_dispatch(self):
        self.assertEqual(check_connection(self.root / "missing", self.transport, confirmed=True), "unknown")
        self.transport.submit.assert_not_called()

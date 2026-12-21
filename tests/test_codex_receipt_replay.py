"""The offline Codex example separates a response from authority or review."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from project_controller.codex_receipt import observe_receipt

ROOT = Path(__file__).resolve().parents[1]
THREAD = {"type": "thread.started", "thread_id": "fixture-thread"}
TURN = {"type": "turn.started"}
ANSWER = {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "Результат: 360."}}
COMPLETE = {"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}}


def stream(*events):
    return ("\n".join(json.dumps(event) for event in events) + "\n").encode()


class CodexReceiptReplayTests(unittest.TestCase):
    def test_public_example_keeps_fixture_and_real_authority_separate(self):
        expected = {"completed": (0, "result_received"), "interrupted": (3, "unknown"),
                    "failed": (4, "failed"), "unexpected_activity": (3, "unknown")}
        for case, (code, status) in expected.items():
            with self.subTest(case=case):
                result = subprocess.run(
                    [sys.executable, "-B", "examples/rehearse_codex_receipt.py", "--case", case],
                    cwd=ROOT, capture_output=True, timeout=10,
                )
                self.assertEqual((result.returncode, result.stderr), (code, b""))
                report = json.loads(result.stdout)
                self.assertEqual((report["source"], report["status"]), ("synthetic_fixture", status))
                self.assertEqual(report["authorization"], "not_evaluated")
                self.assertEqual(report["review"], "not_performed")
                self.assertFalse(report["external_launch"])
                self.assertEqual("result" in report, status == "result_received")

    def test_response_requires_coherent_single_turn_and_clean_exit(self):
        self.assertEqual(observe_receipt(stream(THREAD, TURN, ANSWER, COMPLETE), 0).text, "Результат: 360.")
        cases = [
            (stream(THREAD, TURN, ANSWER), None),
            (stream(THREAD, TURN, ANSWER, COMPLETE), 1),
            (stream(THREAD, TURN, ANSWER, COMPLETE, COMPLETE), 0),
            (stream(THREAD, TURN, ANSWER, ANSWER, COMPLETE), 0),
            (stream(THREAD, TURN, COMPLETE), 0),
            (stream(THREAD, ANSWER, TURN, COMPLETE), 0),
            (stream(THREAD, TURN, ANSWER, COMPLETE, {"type": "error"}), 0),
            (stream(THREAD, TURN, ANSWER, COMPLETE).rstrip(b"\n"), 0),
            (stream(THREAD, TURN, ANSWER, COMPLETE), False),
        ]
        for raw, code in cases:
            with self.subTest(raw=raw[-100:], code=code):
                result = observe_receipt(raw, code)
                self.assertEqual((result.status, result.text), ("unknown", None))

    def test_unexpected_activity_and_bad_wire_data_never_echo_content(self):
        tool = {"type": "item.started", "item": {"type": "command_execution", "command": "private sample"}}
        cases = [stream(THREAD, TURN, tool, ANSWER, COMPLETE),
                 stream(THREAD, TURN, ANSWER, COMPLETE).replace(b'"type": "turn.started"',
                                                              b'"type": "error", "type": "turn.started"'),
                 stream(THREAD, TURN) + b"[" * 60 + b"\n", b"a" * 65537, b"\xff\n"]
        for raw in cases:
            with self.subTest(size=len(raw)):
                result = observe_receipt(raw, 0)
                self.assertEqual((result.status, result.text), ("unknown", None))

    def test_terminal_events_need_consistent_bounded_evidence(self):
        broken_success = [
            {"type": "turn.completed"},
            {"type": "turn.completed", "usage": []},
            {"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": False}},
            {"type": "turn.completed", "usage": {"input_tokens": -1, "output_tokens": 0}},
        ]
        honest_failure = {"type": "turn.failed", "error": {"message": "Synthetic failure"}}
        cases = [(stream(THREAD, TURN, ANSWER, event), 0) for event in broken_success] + [
            (stream(THREAD, TURN, honest_failure), 0),
            (stream(THREAD, TURN, honest_failure), -1),
            (stream(THREAD, TURN, {"type": "turn.failed", "error": {}}), 1),
        ]
        for raw, code in cases:
            with self.subTest(raw=raw[-100:], code=code):
                result = observe_receipt(raw, code)
                self.assertEqual((result.status, result.text), ("unknown", None))
        self.assertEqual(observe_receipt(stream(THREAD, TURN, honest_failure), 1).status, "failed")

"""Contract checks for the synthetic app-server boundary (no executor)."""

import contextlib
import io
import json
import unittest

from examples.rehearse_codex_app_server import main
from project_controller.codex_app_server import AppServerRehearsal, Attempt


def wire(value):
    return json.dumps(value).encode() + b"\n"


def response(request, result):
    return wire({"id": json.loads(request)["id"], "result": result})


def method(request):
    return json.loads(request)["method"]


def turn(status="inProgress", turn_id="turn-1", error=None):
    return {"id": turn_id, "status": status, "items": [], "error": error}


def terminal(status="completed", thread_id="thread-1", turn_id="turn-1", error=None):
    return wire({"method": "turn/completed",
                 "params": {"threadId": thread_id, "turn": turn(status, turn_id, error)}})


INITIALIZED = {"userAgent": "fixture/1", "codexHome": "/fixture", "platformFamily": "unix",
               "platformOs": "linux"}
_MISSING = object()


def thread_result(turns, thread_id="thread-1", runtime="idle", history_mode="legacy"):
    thread = {"id": thread_id, "ephemeral": False, "turns": turns, "status": {"type": runtime}}
    if history_mode is not _MISSING:
        thread["historyMode"] = history_mode
    return {"thread": thread}


def approval_request(item_id, request_id=5):
    return wire({"method": "item/commandExecution/requestApproval", "id": request_id,
                 "params": {"threadId": "thread-1", "turnId": "turn-1", "itemId": item_id}})


class AppServerTests(unittest.TestCase):
    def setUp(self):
        self.attempt = Attempt("task-1", "revision-1", 1)
        self.client = AppServerRehearsal(self.attempt)

    def start_request(self, history_mode="legacy"):
        (init,) = self.client.begin()
        self.assertEqual(method(init), "initialize")
        self.assertEqual(self.client.begin(), ())
        initialized, thread_start = self.client.receive(response(init, INITIALIZED))
        self.assertEqual(json.loads(initialized), {"method": "initialized", "params": {}})
        self.assertEqual(method(thread_start), "thread/start")
        self.assertEqual(self.client.receive(response(init, INITIALIZED)), ())
        thread = thread_result([], history_mode=history_mode)
        (start,) = self.client.receive(response(thread_start, thread))
        payload = json.loads(start)
        self.assertEqual(payload["method"], "turn/start")
        self.assertEqual(payload["params"]["threadId"], "thread-1")
        self.assertEqual(payload["params"]["input"][0]["type"], "text")
        self.assertEqual(self.client.receive(response(thread_start, thread)), ())
        self.assertEqual(self.client.receipt.logical_starts, 1)
        return start

    def live(self, history_mode="legacy"):
        request = self.start_request(history_mode)
        acknowledgement = response(request, {"turn": turn()})
        self.assertEqual(self.client.receive(acknowledgement), ())
        self.assertEqual(self.client.receipt.turn_id, "turn-1")
        self.assertEqual(self.client.receipt.status, "unknown")
        return acknowledgement

    def reconnect(self):
        (init,) = self.client.reconnect()
        self.assertEqual(method(init), "initialize")
        initialized, read = self.client.receive(response(init, INITIALIZED))
        self.assertEqual(method(initialized), "initialized")
        self.assertEqual(json.loads(read)["params"], {"threadId": "thread-1", "includeTurns": True})
        self.assertEqual(method(read), "thread/read")
        return read

    def snapshot(self, request, turns, thread_id="thread-1", runtime="notLoaded", history_mode="legacy"):
        return response(request, thread_result(turns, thread_id, runtime, history_mode))

    def test_completed_requires_matching_started_turn_and_is_not_authorization(self):
        ack = self.live()
        self.client.receive(ack)
        self.client.receive(terminal())
        receipt = self.client.receipt
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.attempt, self.attempt)
        self.assertEqual(receipt.thread_id, "thread-1")
        self.assertEqual(receipt.turn_id, "turn-1")
        self.assertEqual(receipt.authorization, "not_evaluated")
        self.assertEqual(receipt.logical_starts, 1)
        self.assertEqual(self.client.receive(terminal()), ())
        self.assertEqual(self.client.receipt, receipt)
        self.assertEqual(self.client.cancel(), ())

    def test_foreign_and_old_ids_never_confirm_current_turn(self):
        self.live()
        for event in (terminal(thread_id="thread-0"), terminal(turn_id="turn-0")):
            self.client.receive(event)
            self.assertEqual(self.client.receipt.status, "unknown")
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "completed")

    def test_early_completion_cannot_be_promoted_by_subsequent_start_response(self):
        request = self.start_request()
        self.client.receive(terminal())
        self.client.receive(response(request, {"turn": turn()}))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")
        self.assertEqual(self.client.receipt.logical_starts, 1)

    def test_turn_started_and_partial_output_are_not_completion(self):
        self.live()
        self.client.receive(wire({"method": "turn/started",
                                  "params": {"threadId": "thread-1", "turn": turn()}}))
        self.client.receive(wire({"method": "item/agentMessage/delta",
                                  "params": {"threadId": "thread-1", "turnId": "turn-1",
                                             "itemId": "item-1", "delta": "answer"}}))
        self.assertEqual(self.client.receipt.status, "unknown")
        self.client.disconnect()
        self.assertEqual(self.client.receipt.status, "unknown")

    def test_cancel_ack_is_not_terminal_and_cancel_is_one_shot(self):
        self.live()
        (cancel,) = self.client.cancel()
        self.assertEqual(method(cancel), "turn/interrupt")
        self.assertEqual(json.loads(cancel)["params"], {"threadId": "thread-1", "turnId": "turn-1"})
        self.assertEqual(self.client.cancel(), ())
        self.client.receive(response(cancel, {}))
        self.assertTrue(self.client.receipt.interrupt_acknowledged)
        self.assertEqual(self.client.receipt.status, "unknown")
        self.client.receive(terminal("interrupted"))
        self.assertEqual(self.client.receipt.status, "interrupted")

    def test_cancel_rpc_error_does_not_decide_actual_terminal(self):
        self.live()
        (cancel,) = self.client.cancel()
        self.client.receive(wire({"id": json.loads(cancel)["id"],
                                  "error": {"code": -32600, "message": "already stopping"}}))
        self.assertEqual(self.client.receipt.status, "unknown")
        self.assertFalse(self.client.receipt.interrupt_acknowledged)
        self.client.receive(terminal("interrupted"))
        self.assertEqual(self.client.receipt.status, "interrupted")

    def test_started_notification_cannot_claim_terminal_status(self):
        self.live()
        self.client.receive(wire({"method": "turn/started",
                                  "params": {"threadId": "thread-1", "turn": turn("completed")}}))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")

    def test_provisional_start_notification_does_not_bind_or_override_ack(self):
        request = self.start_request()
        self.client.receive(wire({"method": "turn/started",
                                  "params": {"threadId": "thread-1", "turn": turn(turn_id="other")}}))
        self.assertIsNone(self.client.receipt.turn_id)
        self.client.receive(response(request, {"turn": turn()}))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")

    def test_matching_provisional_start_notification_is_not_a_receipt(self):
        request = self.start_request()
        self.client.receive(wire({"method": "turn/started",
                                  "params": {"threadId": "thread-1", "turn": turn()}}))
        self.assertIsNone(self.client.receipt.turn_id)
        self.client.receive(response(request, {"turn": turn()}))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "completed")

    def test_completion_may_win_cancel_race(self):
        self.live()
        (cancel,) = self.client.cancel()
        self.client.receive(terminal())
        self.client.receive(response(cancel, {}))
        self.assertEqual(self.client.receipt.status, "completed")

    def test_failed_only_from_consistent_terminal(self):
        self.live()
        self.client.receive(terminal("failed", error={"message": "fixture failure"}))
        self.assertEqual(self.client.receipt.status, "failed")

    def test_nonretrying_error_conflicts_with_completed_in_both_orders(self):
        fatal = wire({"method": "error", "params": {"threadId": "thread-1", "turnId": "turn-1",
                      "error": {"message": "fixture failure"}, "willRetry": False}})
        for events in ((fatal, terminal()), (terminal(), fatal)):
            with self.subTest(events=events):
                self.client = AppServerRehearsal(self.attempt)
                self.live()
                for event in events:
                    self.client.receive(event)
                self.assertEqual(self.client.receipt.status, "unknown")

    def test_retrying_error_does_not_confirm_failure_or_block_completion(self):
        self.live()
        self.client.receive(wire({"method": "error", "params": {
            "threadId": "thread-1", "turnId": "turn-1",
            "error": {"message": "retry fixture"}, "willRetry": True,
        }}))
        self.assertEqual(self.client.receipt.status, "unknown")
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "completed")

    def test_nonretrying_error_alone_not_terminal_and_persists_into_read(self):
        self.live()
        self.client.receive(wire({"method": "error", "params": {
            "threadId": "thread-1", "turnId": "turn-1",
            "error": {"message": "fixture failure"}, "willRetry": False,
        }}))
        self.assertEqual(self.client.receipt.status, "unknown")
        self.client.disconnect()
        read = self.reconnect()
        self.client.receive(self.snapshot(read, [turn("completed")]))
        self.assertEqual(self.client.receipt.status, "unknown")

    def test_conflicting_terminal_is_sticky(self):
        self.live()
        self.client.receive(terminal())
        self.client.receive(terminal("interrupted"))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")
        self.client.disconnect()
        self.assertEqual(self.client.reconnect(), ())

    def test_conflicting_start_acknowledgement_does_not_rebind(self):
        ack = self.live()
        self.client.receive(wire({"id": json.loads(ack)["id"], "result": {"turn": turn(turn_id="other")}}))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")
        self.assertEqual(self.client.receipt.turn_id, "turn-1")

    def test_eof_does_not_replay_start_and_read_can_recover_exact_turn(self):
        old = self.live()
        self.client.disconnect()
        self.assertEqual(self.client.receipt.status, "unknown")
        self.assertEqual(self.client.begin(), ())
        self.client.receive(terminal())
        read = self.reconnect()
        self.client.receive(old)
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")
        self.client.receive(self.snapshot(read, [turn("completed")]))
        self.assertEqual(self.client.receipt.status, "completed")
        self.assertEqual(self.client.receipt.logical_starts, 1)
        self.assertEqual(self.client.reconnect(), ())

    def test_read_can_recover_interruption_without_interrupt_ack(self):
        self.live()
        self.client.cancel()
        self.client.disconnect()
        read = self.reconnect()
        self.client.receive(self.snapshot(read, [turn("interrupted")]))
        self.assertEqual(self.client.receipt.status, "interrupted")
        self.assertFalse(self.client.receipt.interrupt_acknowledged)

    def test_unknown_start_ack_cannot_infer_turn_or_retry(self):
        request = self.start_request()
        self.client.disconnect()
        self.client.receive(response(request, {"turn": turn()}))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")
        self.assertIsNone(self.client.receipt.turn_id)
        self.assertEqual(self.client.begin(), ())
        self.assertEqual(self.client.reconnect(), ())
        self.assertEqual(self.client.receipt.logical_starts, 1)

    def test_recovery_rejects_missing_wrong_duplicate_or_pending_turn(self):
        for turns, thread_id, runtime in (
            ([], "thread-1", "idle"), ([turn("completed", "old")], "thread-1", "idle"),
            ([turn("completed")], "thread-old", "idle"),
            ([turn("completed"), turn("interrupted")], "thread-1", "idle"),
            ([turn()], "thread-1", "idle"), ([turn("completed")], "thread-1", "active"),
        ):
            with self.subTest(turns=turns, thread_id=thread_id, runtime=runtime):
                self.client = AppServerRehearsal(self.attempt)
                self.live()
                self.client.disconnect()
                read = self.reconnect()
                self.client.receive(self.snapshot(read, turns, thread_id, runtime))
                self.assertEqual(self.client.receipt.status, "unknown")
                self.assertEqual(self.client.receipt.logical_starts, 1)

    def test_recovery_requires_legacy_history_observed_at_start(self):
        for history_mode in ("paginated", None, _MISSING, "future", True):
            with self.subTest(history_mode=history_mode):
                self.client = AppServerRehearsal(self.attempt)
                self.live(history_mode)
                self.client.disconnect()
                self.assertEqual(self.client.reconnect(), ())
                self.assertEqual(self.client.receipt.status, "unknown")
                self.assertEqual(self.client.receipt.logical_starts, 1)

    def test_recovery_requires_legacy_history_confirmed_again_by_read(self):
        for history_mode in ("paginated", None, _MISSING, "future", True):
            with self.subTest(history_mode=history_mode):
                self.client = AppServerRehearsal(self.attempt)
                self.live("legacy")
                self.client.disconnect()
                read = self.reconnect()
                self.client.receive(self.snapshot(read, [turn("completed")], history_mode=history_mode))
                self.assertEqual(self.client.receipt.status, "unknown")

    def test_paginated_history_does_not_block_independent_live_terminal(self):
        self.live("paginated")
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "completed")

    def test_recovery_notification_read_conflict_in_both_orders(self):
        outcomes = (("completed", None), ("interrupted", None), ("failed", {"message": "fixture"}))
        for read_status, read_error in outcomes:
            for notified_status, notification_error in outcomes:
                if read_status == notified_status:
                    continue
                for notification_first in (True, False):
                    with self.subTest(read=read_status, notified=notified_status, first=notification_first):
                        self.client = AppServerRehearsal(self.attempt)
                        self.live()
                        self.client.disconnect()
                        read = self.reconnect()
                        snapshot = self.snapshot(read, [turn(read_status, error=read_error)])
                        notification = terminal(notified_status, error=notification_error)
                        first, second = (notification, snapshot) if notification_first else (snapshot, notification)
                        self.client.receive(first)
                        if notification_first:
                            self.assertEqual(self.client.receipt.status, "unknown")
                        self.client.receive(second)
                        self.assertEqual(self.client.receipt.status, "unknown")
                        self.client.receive(snapshot)
                        self.client.receive(terminal(read_status, error=read_error))
                        self.assertEqual(self.client.receipt.status, "unknown")

    def test_recovery_conflicting_notifications_cannot_be_erased_by_read(self):
        self.live()
        self.client.disconnect()
        read = self.reconnect()
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")
        self.client.receive(terminal("interrupted"))
        self.client.receive(self.snapshot(read, [turn("completed")]))
        self.assertEqual(self.client.receipt.status, "unknown")

    def test_recovery_notification_is_not_a_receipt_without_read(self):
        self.live()
        self.client.disconnect()
        self.reconnect()
        self.client.receive(terminal())
        self.client.disconnect()
        self.assertEqual(self.client.receipt.status, "unknown")

    def test_recovery_foreign_notifications_do_not_conflict_with_exact_read(self):
        self.live()
        self.client.disconnect()
        read = self.reconnect()
        unrelated = (terminal("interrupted", thread_id="other"), terminal("interrupted", turn_id="old"))
        for notification in unrelated:
            self.client.receive(notification)
        self.client.receive(self.snapshot(read, [turn("completed")]))
        for notification in unrelated:
            self.client.receive(notification)
        self.assertEqual(self.client.receipt.status, "completed")

    def test_recovery_error_read_conflict_in_both_orders(self):
        fatal = wire({"method": "error", "params": {"threadId": "thread-1", "turnId": "turn-1",
                      "error": {"message": "fixture failure"}, "willRetry": False}})
        for error_first in (True, False):
            with self.subTest(error_first=error_first):
                self.client = AppServerRehearsal(self.attempt)
                self.live()
                self.client.disconnect()
                read = self.reconnect()
                snapshot = self.snapshot(read, [turn("completed")])
                for event in ((fatal, snapshot) if error_first else (snapshot, fatal)):
                    self.client.receive(event)
                self.assertEqual(self.client.receipt.status, "unknown")

    def test_late_response_from_other_attempt_cannot_bind(self):
        old_request = self.start_request()
        self.client = AppServerRehearsal(Attempt("task-1", "revision-1", 2))
        current = self.start_request()
        self.assertNotEqual(json.loads(old_request)["id"], json.loads(current)["id"])
        self.client.receive(response(old_request, {"turn": turn()}))
        self.assertIsNone(self.client.receipt.turn_id)
        self.client.receive(response(current, {"turn": turn(turn_id="new-turn")}))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")
        self.client.receive(terminal(turn_id="new-turn"))
        self.assertEqual(self.client.receipt.status, "completed")

    def test_approval_is_declined_and_does_not_certify_stop(self):
        self.live()
        for name, request_id, denied in (
            ("item/commandExecution/requestApproval", 71, {"decision": "decline"}),
            ("item/fileChange/requestApproval", 72, {"decision": "decline"}),
            ("item/permissions/requestApproval", 73, {"permissions": {}, "scope": "turn"}),
        ):
            request = wire({"method": name, "id": request_id,
                            "params": {"threadId": "thread-1", "turnId": "turn-1", "itemId": "item-1"}})
            (reply,) = self.client.receive(request)
            self.assertEqual(json.loads(reply), {"id": request_id, "result": denied})
            self.assertEqual(self.client.receive(request), ())
            self.assertEqual(self.client.receipt.status, "unknown")
        self.assertTrue(self.client.receipt.approval_refused)
        self.assertEqual(self.client.receipt.authorization, "not_evaluated")
        self.client.receive(terminal("interrupted"))
        self.assertEqual(self.client.receipt.status, "interrupted")

    def test_conflicting_previously_refused_approval_id_in_both_orders(self):
        for conflict_first in (True, False):
            with self.subTest(conflict_first=conflict_first):
                self.client = AppServerRehearsal(self.attempt)
                self.live()
                (reply,) = self.client.receive(approval_request("one"))
                self.assertEqual(json.loads(reply), {"id": 5, "result": {"decision": "decline"}})
                events = (approval_request("two"), terminal())
                for event in (events if conflict_first else tuple(reversed(events))):
                    self.assertEqual(self.client.receive(event), ())
                self.assertEqual(self.client.receipt.status, "unknown")
                self.assertTrue(self.client.receipt.approval_refused)

    def test_matching_approval_replay_after_terminal_does_not_send_reply(self):
        self.live()
        original = approval_request("one")
        self.client.receive(original)
        self.client.receive(terminal())
        receipt = self.client.receipt
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(self.client.receive(original), ())
        self.assertEqual(self.client.receive(approval_request("different", request_id=6)), ())
        self.assertEqual(self.client.receipt, receipt)

    def test_malformed_and_oversized_frames_fail_closed(self):
        bad = [
            b'{"method":"turn/completed","method":"turn/completed"}\n',
            terminal()[:-1], terminal() + terminal(),
            b"[" * 30 + b"]" * 30 + b"\n", b'"' + b"x" * 65536 + b'"\n',
            terminal("failed"), terminal("completed", error={"message": "failure"}),
            terminal("futureStatus"), terminal(turn_id=True), b"\xff\n",
            wire({"method": "turn/completed", "params": {"threadId": "thread-1",
                  "turn": {"id": "turn-1", "status": "completed"}}}),
        ]
        for frame in bad:
            with self.subTest(frame=frame[:90]):
                self.client = AppServerRehearsal(self.attempt)
                self.live()
                self.client.receive(frame)
                self.client.receive(terminal())
                self.assertEqual(self.client.receipt.status, "unknown")

    def test_invalid_turn_item_shapes_are_not_status_evidence(self):
        for items in ([False], [{"type": "agentMessage"}],
                      [{"id": "item-1", "type": "agentMessage"},
                       {"id": "item-1", "type": "agentMessage"}]):
            with self.subTest(items=items):
                self.client = AppServerRehearsal(self.attempt)
                self.live()
                self.client.receive(wire({"method": "turn/completed",
                                          "params": {"threadId": "thread-1", "turn": {
                                              **turn("completed"), "items": items,
                                          }}}))
                self.assertEqual(self.client.receipt.status, "unknown")

    def test_wrong_approval_ids_receive_no_grant(self):
        self.live()
        for thread_id, turn_id in (("other", "turn-1"), ("thread-1", "other")):
            request = wire({"method": "item/commandExecution/requestApproval", "id": 71,
                            "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "item-1"}})
            self.assertEqual(self.client.receive(request), ())
        self.assertFalse(self.client.receipt.approval_refused)

    def test_conflicting_read_duplicate_revokes_completion(self):
        self.live()
        self.client.disconnect()
        read = self.reconnect()
        self.client.receive(self.snapshot(read, [turn("completed")]))
        self.assertEqual(self.client.receipt.status, "completed")
        self.client.receive(self.snapshot(read, [turn("interrupted")]))
        self.assertEqual(self.client.receipt.status, "unknown")

    def test_exit_after_terminal_preserves_only_terminal_status(self):
        self.live()
        self.client.receive(terminal())
        self.client.disconnect()
        self.assertEqual(self.client.receipt.status, "completed")
        self.assertEqual(self.client.reconnect(), ())

    def test_invalid_local_identity_rejected(self):
        for args in (("", "revision-1", 1), ("task-1", "revision-1", True),
                     ("task-1", "revision-1", 0), ("task-1", "revision-1", 2**63)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                Attempt(*args)

    def test_excess_event_count_is_not_hidden_by_deduplication(self):
        self.live()
        for _ in range(70):
            self.client.receive(wire({"method": "item/agentMessage/delta", "params": {}}))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")

    def test_response_error_never_means_completed(self):
        request = self.start_request()
        self.client.receive(wire({"id": json.loads(request)["id"],
                                  "error": {"code": -32600, "message": "fixture"}}))
        self.client.receive(terminal())
        self.assertEqual(self.client.receipt.status, "unknown")

    def test_public_example_cases_are_offline_and_label_limits(self):
        for case, status, code in (("completed", "completed", 0), ("cancel", "interrupted", 0),
                                   ("recover", "completed", 0), ("lost_start", "unknown", 3)):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["--case", case]), code)
            report = json.loads(output.getvalue())
            self.assertEqual(report["status"], status)
            self.assertEqual(report["source"], "synthetic_fixture")
            self.assertFalse(report["external_launch"])
            self.assertEqual(report["authorization"], "not_evaluated")
            self.assertEqual(report["review"], "not_performed")
            self.assertEqual(report["logical_starts"], 1)


if __name__ == "__main__":
    unittest.main()

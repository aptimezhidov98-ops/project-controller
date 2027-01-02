"""Check every reachable state of two small, explicitly finite protocol slices."""

import unittest
from dataclasses import replace

from protocol_finite_model import (
    MAX_STATES,
    RESOURCE_ACTIONS,
    RESOURCE_INITIAL,
    SESSION_ACTIONS,
    SESSION_INITIAL,
    Action,
    Counterexample,
    check_resources,
    check_session,
    explore,
    resource_step,
    session_step,
)


class FiniteProtocolTests(unittest.TestCase):
    def walk(self, initial, step, invariant, path):
        state = initial
        for action, expected in path:
            with self.subTest(action=action, expected=expected):
                before = state
                state, decision = step(state, action)
                self.assertEqual(decision, expected)
                self.assertIsNone(invariant(state))
                if decision not in ("applied",):
                    self.assertEqual(state, before)
        return state

    def test_all_reachable_resource_states(self):
        report = explore(RESOURCE_INITIAL, RESOURCE_ACTIONS, resource_step, check_resources)
        # Pins describe this exact finite alphabet; a deliberate abstraction
        # change must revisit its bounds rather than silently shrink the graph.
        self.assertEqual((len(report.states), report.transitions, report.max_depth), (1784, 44600, 19))
        self.assertLess(len(report.states), MAX_STATES)
        self.assertEqual(report.transitions, len(report.states) * len(RESOURCE_ACTIONS))
        for action, decision in (("claim", "task_busy"), ("claim", "copy_busy"),
                                 ("claim", "predecessor"), ("reserve", "task_budget"),
                                 ("reserve", "project_budget"), ("reserve", "period_budget"),
                                 ("reserve", "replay"), ("return", "replay")):
            with self.subTest(action=action, decision=decision):
                self.assertGreater(report.decisions[action, decision], 0)
        # Exhaustively check enabled independent D, even while A/B are blocked.
        for state in report.states:
            if state.phases[3] == "unclaimed" and state.phases[1] not in ("claimed", "held", "accepted"):
                self.assertEqual(resource_step(state, Action("claim", 3))[1], "applied")
            if state.phases[3] == "claimed" and min(state.remaining[2], state.remaining[4], state.remaining[6]) >= 1:
                self.assertEqual(resource_step(state, Action("reserve", 3))[1], "applied")

    def test_same_labels_compete_only_in_scope_and_confirmed_release_resumes(self):
        # alpha:A, rival alpha:A (same task; shares D's copy), alpha:B, alpha:D, beta:A
        self.walk(RESOURCE_INITIAL, resource_step, check_resources, (
            (Action("claim", 0), "applied"),
            (Action("claim", 4), "applied"),
            (Action("reserve", 4), "applied"),
            (Action("reserve", 0), "period_budget"),
            (Action("claim", 2), "predecessor"),
            (Action("claim", 3), "applied"),
            (Action("reserve", 3), "applied"),
            (Action("claim", 1), "task_busy"),
            (Action("return", 4), "not_allowed"),
            (Action("close", 4), "applied"),
            (Action("reserve", 0), "period_budget"),
            (Action("return", 4), "applied"),
            (Action("return", 4), "replay"),
            (Action("reserve", 0), "applied"),
            (Action("reserve", 0), "replay"),
            (Action("claim", 2), "predecessor"),
            (Action("accept_checked", 0), "applied"),
            (Action("claim", 2), "applied"),
            (Action("reserve", 2), "project_budget"),
            (Action("close", 3), "applied"),
            (Action("return", 3), "applied"),
            (Action("reserve", 2), "applied"),
        ))
        self.walk(RESOURCE_INITIAL, resource_step, check_resources, (
            (Action("claim", 0), "applied"),
            (Action("reserve", 0), "applied"),
            (Action("close", 0), "applied"),
            (Action("claim", 3), "applied"),
            (Action("claim", 1), "copy_busy"),
            (Action("close", 3), "applied"),
            (Action("claim", 1), "applied"),
            (Action("close", 0), "replay"),
            (Action("reserve", 1), "task_budget"),
            (Action("return", 0), "applied"),
            (Action("reserve", 1), "applied"),
        ))

    def test_all_reachable_restart_and_receipt_states(self):
        report = explore(SESSION_INITIAL, SESSION_ACTIONS, session_step, check_session)
        self.assertEqual((len(report.states), report.transitions, report.max_depth), (438, 17958, 25))
        self.assertLess(len(report.states), MAX_STATES)
        self.assertEqual(report.transitions, len(report.states) * len(SESSION_ACTIONS))
        for action, decision in (("retry", "reconcile_only"), ("deliver", "replay"),
                                 ("observe_old", "wrong_identity"), ("observe_foreign", "wrong_identity"),
                                 ("observe_wrong_revision", "wrong_identity"),
                                 ("observe_wrong_attempt", "wrong_identity"), ("observe_conflict", "conflict"),
                                 ("review_without_checks", "not_allowed"), ("accept", "applied"),
                                 ("change_input", "applied")):
            with self.subTest(action=action, decision=decision):
                self.assertGreater(report.decisions[action, decision], 0)

        self.assertEqual(report.decisions["observe_old", "applied"], 0)

    def test_restart_preserves_pre_dispatch_but_never_reopens_a_marker(self):
        self.walk(SESSION_INITIAL, session_step, check_session, (
            (Action("intent", 0), "applied"),
            (Action("restart", 0), "preserved"), (Action("retry", 0), "continue_same"),
            (Action("claim", 0), "applied"),
            (Action("restart", 0), "preserved"), (Action("retry", 0), "continue_same"),
            (Action("reserve", 0), "applied"),
            (Action("restart", 0), "preserved"), (Action("reserve", 0), "replay"),
            (Action("ready", 0), "applied"),
            (Action("restart", 0), "preserved"), (Action("retry", 0), "continue_same"),
            (Action("mark", 0), "applied"), (Action("restart", 0), "applied"),
            (Action("retry", 0), "reconcile_only"), (Action("send", 0), "not_allowed"),
            (Action("deliver", 0), "not_allowed"), (Action("observe", 0), "no_evidence"),
            (Action("restart", 0), "preserved"), (Action("retry", 0), "reconcile_only"),
        ))

    def test_original_delivery_and_stale_receipt_are_not_current_acceptance(self):
        state = self.walk(SESSION_INITIAL, session_step, check_session, (
            (Action("intent", 0), "applied"), (Action("claim", 0), "applied"),
            (Action("reserve", 0), "applied"), (Action("reserve", 0), "replay"),
            (Action("ready", 0), "applied"), (Action("mark", 0), "applied"),
            (Action("send", 0), "applied"), (Action("restart", 0), "applied"),
            (Action("retry", 0), "reconcile_only"), (Action("send", 0), "not_allowed"),
            (Action("observe", 0), "no_evidence"), (Action("close", 0), "not_allowed"),
            (Action("change_input", 0), "applied"), (Action("intent", 1), "applied"),
            (Action("claim", 1), "task_busy"),
            # This is delivery of the original in-flight message, not a second send.
            (Action("deliver", 0), "applied"), (Action("deliver", 0), "replay"),
            (Action("complete", 0), "applied"), (Action("observe", 0), "wrong_identity"),
            (Action("observe_old", 1), "wrong_identity"), (Action("close", 0), "applied"),
            (Action("claim", 1), "applied"), (Action("reserve", 1), "applied"),
            (Action("ready", 1), "applied"), (Action("mark", 1), "applied"),
            (Action("send", 1), "applied"), (Action("deliver", 1), "applied"),
            (Action("observe", 1), "applied"), (Action("accept", 1), "not_allowed"),
            (Action("complete", 1), "applied"), (Action("observe", 1), "applied"),
            (Action("review_without_checks", 1), "not_allowed"),
            (Action("accept", 1), "not_allowed"), (Action("review", 1), "applied"),
            (Action("accept", 1), "applied"),
            (Action("observe_old", 1), "wrong_identity"),
            (Action("observe_wrong_revision", 1), "wrong_identity"),
            (Action("observe_wrong_attempt", 1), "wrong_identity"),
            (Action("observe_foreign", 1), "wrong_identity"),
            (Action("observe_conflict", 1), "conflict"),
            (Action("observe", 1), "replay"), (Action("accept", 1), "replay"),
        ))
        self.assertEqual([attempt.sends for attempt in state.attempts], [1, 1])
        self.assertEqual([attempt.registrations for attempt in state.attempts], [1, 1])
        self.assertEqual([attempt.accepted for attempt in state.attempts], [False, True])

    def test_prior_acceptance_remains_historical_when_input_changes(self):
        state = self.walk(SESSION_INITIAL, session_step, check_session, (
            (Action("intent", 0), "applied"), (Action("claim", 0), "applied"),
            (Action("reserve", 0), "applied"), (Action("ready", 0), "applied"),
            (Action("mark", 0), "applied"), (Action("send", 0), "applied"),
            (Action("deliver", 0), "applied"), (Action("complete", 0), "applied"),
            (Action("observe", 0), "applied"), (Action("review", 0), "applied"),
            (Action("accept", 0), "applied"), (Action("change_input", 0), "applied"),
            (Action("observe_old", 1), "wrong_identity"),
            (Action("accept", 1), "not_allowed"), (Action("close", 0), "applied"),
            (Action("intent", 1), "applied"), (Action("claim", 1), "applied"),
        ))
        self.assertTrue(state.attempts[0].accepted)  # History, not current acceptance.
        self.assertEqual(state.current, 1)
        self.assertFalse(state.attempts[state.current].accepted)
        self.assertIsNone(state.attempts[state.current].proof)

    def test_explorer_detects_double_debit_resend_and_stale_receipt(self):
        def wrong_reserve(state, action):
            changed, decision = resource_step(state, action)
            if action == Action("reserve", 0) and decision == "replay":
                # Deliberately wrong accounting transition: debit alpha:A's
                # original three units again from all three affected balances.
                balances = list(changed.remaining)
                for scope in (0, 4, 6):
                    balances[scope] -= 3
                changed = replace(changed, remaining=tuple(balances))
            return changed, decision

        with self.assertRaises(Counterexample) as double_debit:
            explore(RESOURCE_INITIAL, RESOURCE_ACTIONS, wrong_reserve, check_resources)
        self.assertIn("conservation", str(double_debit.exception))
        self.assertEqual(double_debit.exception.path[-1].event, "reserve")

        def wrong_retry(state, action):
            changed, decision = session_step(state, action)
            item = state.attempts[action.slot]
            if action.event == "retry" and decision == "reconcile_only" and item.sends:
                rows = list(changed.attempts)
                rows[action.slot] = replace(item, sends=item.sends + 1)
                changed = replace(changed, attempts=tuple(rows))
            return changed, decision

        with self.assertRaises(Counterexample) as resend:
            explore(SESSION_INITIAL, SESSION_ACTIONS, wrong_retry, check_session)
        self.assertIn("send", str(resend.exception))
        self.assertEqual(resend.exception.path[-1].event, "retry")

        def wrong_receipt(state, action):
            changed, decision = session_step(state, action)
            old, current = state.attempts
            if (action == Action("observe_old", 1) and decision == "wrong_identity"
                    and old.result_observed and current.registrations):
                # The old result is genuine, and the new receiver actually
                # registered too. The witness is about exact identity, not absence.
                changed = replace(changed, attempts=(old, replace(current, proof=old.proof,
                                                                  result_observed=True)))
            return changed, decision

        with self.assertRaises(Counterexample) as stale:
            explore(SESSION_INITIAL, SESSION_ACTIONS, wrong_receipt, check_session)
        self.assertIn("stale or foreign receipt", str(stale.exception))
        self.assertEqual(stale.exception.path[-1], Action("observe_old", 1))

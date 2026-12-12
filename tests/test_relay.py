"""Phone-relay planning, live registration, continuation and receipt read-back."""
import json

from service.application import Application
from service.domain import workflow
from tests.test_cycle import EvidenceCase


SHELF = "reading-room"
QUERY = {
    "words": "东台 冬季 山脊",
    "observatory": "cliff-commons",
    "deck": "east-deck",
    "season": "winter",
    "policy_revision": "runbook-r8",
    "group": "winter-club",
    "at": 110,
}
GRANT = {
    "shelf": SHELF,
    "expected_epoch": 0,
    "expires": 18,
    "role": "editor",
    "channels": ["visitor-guidance"],
    "scopes": ["published", "runbook-team"],
    "sponsor": "none",
}
ACTORS = ("duty", "volunteer", "captain-a", "captain-b")


class RelayCase(EvidenceCase):
    def setUp(self):
        super().setUp()

    def grant_all(self, expires=19):
        for name in ACTORS:
            self.call("register-audience", GRANT | {"actor": name, "expires": expires})

    def seed_shift(self, shift="watch-110", nights=None, calls=None):
        self.seed()
        self.grant_all()
        nights = nights or [
            {"night": "night-one", "broken_lines": ["red-line"]},
            {"night": "night-two", "broken_lines": []},
        ]
        calls = calls if calls is not None else [
            {"slot": 10, "caller": "duty", "callee": "volunteer", "channel": "visitor-guidance",
             "line": "red-line"},
            {"slot": 10, "caller": "duty", "callee": "captain-a", "channel": "visitor-guidance",
             "line": "green-line"},
            {"slot": 11, "caller": "volunteer", "callee": "captain-a", "channel": "visitor-guidance",
             "line": "green-line"},
            {"slot": 12, "caller": "volunteer", "callee": "captain-b", "channel": "visitor-guidance",
             "line": "green-line"},
        ]
        return self.call("open-relay-shift", {
            "shelf": SHELF, "shift": shift, "duty_actor": "duty",
            "start_slot": 10, "end_slot": 12, "captains": ["captain-a", "captain-b"],
            "nights": nights, "calls": calls, "query": QUERY,
        })

    def advance_to(self, clock):
        with self.app.storage.connection() as conn:
            before = conn.execute("SELECT clock FROM live_shelf WHERE id=?", (SHELF,)).fetchone()[0]
        for tick in range(before, clock):
            self.call("advance-evidence-clock",
                      {"shelf": SHELF, "expected": tick, "clock": tick + 1})


class RelayPlanningTests(RelayCase):
    def test_pareto_frontier_and_selected_table_match_the_worked_example(self):
        result = self.seed_shift()
        self.assertEqual([call["eligible"] for call in result["roster"]],
                         [True, True, True, True])
        pairs = {(row["worst_teams"], row["full_nights"]) for row in result["frontier"]}
        self.assertEqual(pairs, {(1, 0), (0, 1)})
        self.assertEqual(result["selected"]["worst_teams"], 1)
        self.assertEqual(result["selected"]["full_nights"], 0)
        self.assertEqual(result["best"], {"worst_teams": 1, "full_nights": 1})
        self.assertEqual(result["gaps"], {"teams": 0, "nights": 1})

    def test_delivery_trace_records_earliest_path_per_captain_per_night(self):
        self.seed_shift()
        report = self.call("inspect-relay-shift", {"shift": "watch-110"})
        # The selected table is the short robustness table: only the direct duty->captain-a call.
        self.assertEqual(report["selected"]["plan_calls"], ["c2"])
        by_night = {entry["night"]: {row["captain"]: row for row in entry["captains"]}
                    for entry in report["delivery"]}
        one = by_night["night-one"]
        self.assertTrue(one["captain-a"]["received"])
        self.assertEqual(one["captain-a"]["slot"], 10)
        self.assertEqual(one["captain-a"]["path"], ["c2"])
        self.assertFalse(one["captain-b"]["received"])
        self.assertEqual(one["captain-b"]["path"], [])
        two = by_night["night-two"]
        self.assertTrue(two["captain-a"]["received"])
        self.assertEqual(two["captain-a"]["slot"], 10)
        self.assertFalse(two["captain-b"]["received"])
        # The full-coverage alternative is still exposed on the frontier, with its own trace shape.
        full_table = next(row for row in report["plans"][0]["frontier"] if row["full_nights"] == 1)
        self.assertEqual(full_table["plan_calls"], ["c1", "c3", "c4"])

    def test_identical_outage_sets_still_count_as_separate_nights(self):
        result = self.seed_shift(nights=[
            {"night": "a", "broken_lines": ["red-line"]},
            {"night": "b", "broken_lines": ["red-line"]},
        ])
        pairs = {(row["worst_teams"], row["full_nights"]) for row in result["frontier"]}
        self.assertIn((1, 0), pairs)
        for pair in pairs:
            self.assertEqual(pair[1], 0)

    def test_roster_marks_calls_that_cannot_issue_at_their_slot(self):
        result = self.seed_shift()
        # Register a fresh actor whose permission expires before slot 12.
        self.call("register-audience",
                  GRANT | {"actor": "late-volunteer", "expires": 12})
        outcome = self.call("open-relay-shift", {
            "shelf": SHELF, "shift": "watch-expiry", "duty_actor": "duty",
            "start_slot": 10, "end_slot": 12, "captains": ["captain-a"],
            "nights": [{"night": "only", "broken_lines": []}],
            "calls": [
                {"slot": 10, "caller": "duty", "callee": "late-volunteer",
                 "channel": "visitor-guidance", "line": "green-line"},
                {"slot": 12, "caller": "late-volunteer", "callee": "captain-a",
                 "channel": "visitor-guidance", "line": "green-line"},
            ],
            "query": QUERY,
        })
        self.assertEqual([(row["eligible"], row["reason"]) for row in outcome["roster"]],
                         [(True, None), (False, "profile_unavailable")])

    def test_shift_with_no_reachable_captain_still_opens_with_a_zero_table(self):
        self.seed()
        self.grant_all()
        self.call("register-audience",
                  GRANT | {"actor": "late-volunteer", "expires": 12})
        outcome = self.call("open-relay-shift", {
            "shelf": SHELF, "shift": "watch-zero", "duty_actor": "duty",
            "start_slot": 10, "end_slot": 12, "captains": ["captain-a"],
            "nights": [{"night": "only", "broken_lines": []}],
            "calls": [
                {"slot": 10, "caller": "duty", "callee": "late-volunteer",
                 "channel": "visitor-guidance", "line": "green-line"},
                {"slot": 12, "caller": "late-volunteer", "callee": "captain-a",
                 "channel": "visitor-guidance", "line": "green-line"},
            ],
            "query": QUERY,
        })
        self.assertEqual([(row["eligible"], row["reason"]) for row in outcome["roster"]],
                         [(True, None), (False, "profile_unavailable")])
        self.assertEqual(len(outcome["frontier"]), 1)
        self.assertEqual((outcome["frontier"][0]["worst_teams"],
                          outcome["frontier"][0]["full_nights"]), (0, 0))
        self.assertEqual(outcome["selected"]["plan_calls"], [])
        self.assertEqual(outcome["gaps"], {"teams": 0, "nights": 0})

    def test_planner_never_places_two_calls_for_one_party_in_one_slot(self):
        self.seed()
        self.grant_all()
        base = {
            "shelf": SHELF, "shift": "watch-bad", "duty_actor": "duty",
            "start_slot": 10, "end_slot": 10, "captains": ["captain-a"],
            "nights": [{"night": "only", "broken_lines": []}], "query": QUERY,
            "calls": [
                {"slot": 10, "caller": "duty", "callee": "captain-a",
                 "channel": "visitor-guidance", "line": "green-line"},
                {"slot": 10, "caller": "captain-a", "callee": "captain-b",
                 "channel": "visitor-guidance", "line": "green-line"},
            ],
        }
        result = self.call("open-relay-shift", base)
        roster = {row["call_id"]: row for row in result["roster"]}
        self.assertEqual({row["eligible"] for row in result["roster"]}, {True})
        for row in result["frontier"]:
            # No admissible table can contain both calls: captain-a cannot answer and call.
            self.assertFalse({"c1", "c2"} <= set(row["plan_calls"]))
        # captain-b can never receive on the same slot the answer reaches captain-a.
        self.assertEqual(result["best"]["worst_teams"], 1)
        ghost = {key: value for key, value in base.items()
                 if key not in {"shift", "calls"}} | {
            "shift": "watch-ghost",
            "calls": [{"slot": 10, "caller": "duty", "callee": "ghost",
                       "channel": "visitor-guidance", "line": "green-line"}]}
        self.expect_error("open-relay-shift", ghost, 422, "invalid_action_input")

    def test_calls_become_ineligible_when_the_runbook_window_closes(self):
        self.seed_shift(shift="watch-window")
        # Re-publish every source with a validity window ending at slot 14 (exclusive).
        rows = []
        for document in ("bulletin-1", "bulletin-2", "bulletin-3", "bulletin-4"):
            with self.app.storage.connection() as conn:
                stored = conn.execute(
                    "SELECT scope,record FROM document_revisions WHERE shelf=? AND document=?",
                    (SHELF, document)).fetchone()
            rows.append({"operation": "upsert", "scope": stored["scope"], "starts": 10, "until": 14,
                         "document": document, "record": json.loads(stored["record"])})
        with self.app.storage.connection() as conn:
            generation = conn.execute(
                "SELECT generation FROM live_shelf WHERE id=?", (SHELF,)).fetchone()[0]
        self.call("stage-observatory-weather-bundle",
                  {"shelf": SHELF, "edition": "short-window", "expected_generation": generation,
                   "rows": rows})
        self.call("publish-observatory-weather-bundle",
                  {"shelf": SHELF, "edition": "short-window", "expected_generation": generation})
        outcome = self.call("open-relay-shift", {
            "shelf": SHELF, "shift": "watch-14", "duty_actor": "duty",
            "start_slot": 13, "end_slot": 14, "captains": ["captain-a"],
            "nights": [{"night": "only", "broken_lines": []}],
            "calls": [
                {"slot": 13, "caller": "duty", "callee": "captain-a",
                 "channel": "visitor-guidance", "line": "green-line"},
                {"slot": 14, "caller": "duty", "callee": "captain-a",
                 "channel": "visitor-guidance", "line": "green-line"},
            ],
            "query": QUERY,
        })
        self.assertTrue(outcome["roster"][0]["eligible"])
        self.assertFalse(outcome["roster"][1]["eligible"])


class RelayRuntimeTests(RelayCase):
    def test_slot_registration_signs_retries_idempotently_and_skips_empty_handoff(self):
        self.seed_shift()
        self.advance_to(10)
        first = self.call("register-relay-slot",
                          {"shift": "watch-110", "slot": 10, "broken_lines": []})
        # The selected robustness table places only the direct duty -> captain-a call at slot 10.
        self.assertEqual([row["call_id"] for row in first["outcomes"]], ["c2"])
        signed = {row["call_id"]: row for row in first["outcomes"] if row["status"] == "signed"}
        self.assertTrue(signed["c2"]["receipt_no"].startswith("relay-"))
        again = self.call("register-relay-slot",
                          {"shift": "watch-110", "slot": 10, "broken_lines": []})
        self.assertTrue(again["replayed"])
        self.assertEqual([row["receipt_no"] for row in again["outcomes"]],
                         [row["receipt_no"] for row in first["outcomes"]])
        # Slots 11 and 12 have no selected calls left on this table.
        self.advance_to(11)
        empty = self.call("register-relay-slot",
                          {"shift": "watch-110", "slot": 11, "broken_lines": ["red-line"]})
        self.assertEqual(empty["outcomes"], [])

    def test_unreachable_line_leaves_the_slot_to_the_same_two_parties(self):
        self.seed_shift(shift="watch-down")
        self.advance_to(10)
        result = self.call("register-relay-slot",
                           {"shift": "watch-down", "slot": 10, "broken_lines": ["green-line"]})
        c2, = result["outcomes"]
        self.assertEqual(c2["call_id"], "c2")
        self.assertEqual((c2["status"], c2["reason"]), ("unreachable", "line_down"))
        self.assertIsNone(c2["receipt_no"])

    def test_receipt_read_back_returns_citations_until_revocation(self):
        self.seed_shift()
        self.advance_to(10)
        outcome = self.call("register-relay-slot",
                            {"shift": "watch-110", "slot": 10, "broken_lines": []})
        number = next(row["receipt_no"] for row in outcome["outcomes"]
                      if row["call_id"] == "c2")
        read = self.call("read-relay-receipt",
                         {"shift": "watch-110", "receipt_no": number, "actor": "captain-a"})
        self.assertFalse(read["redacted"])
        self.assertEqual(read["call"]["caller"], "duty")
        self.assertEqual(read["signed_at"], 10)
        self.assertTrue(read["citations"])
        self.expect_error("read-relay-receipt",
                          {"shift": "watch-110", "receipt_no": number, "actor": "captain-b"},
                          403, "relay_receipt_denied")
        with self.app.storage.connection() as conn:
            epoch = conn.execute(
                "SELECT max(epoch) FROM reader_profiles WHERE shelf=? AND actor='captain-a'",
                (SHELF,)).fetchone()[0]
        self.call("revoke-audience",
                  {"shelf": SHELF, "actor": "captain-a", "expected_epoch": epoch})
        redacted = self.call("read-relay-receipt",
                             {"shift": "watch-110", "receipt_no": number, "actor": "captain-a"})
        self.assertTrue(redacted["redacted"])
        self.assertEqual(redacted["reason"], "profile_unavailable")
        self.assertEqual(redacted["citations"], [])

    def test_ineligible_party_at_runtime_blocks_the_signature(self):
        self.seed_shift(shift="watch-live")
        self.advance_to(10)
        with self.app.storage.connection() as conn:
            epoch = conn.execute(
                "SELECT max(epoch) FROM reader_profiles WHERE shelf=? AND actor='captain-a'",
                (SHELF,)).fetchone()[0]
        self.call("revoke-audience",
                  {"shelf": SHELF, "actor": "captain-a", "expected_epoch": epoch})
        result = self.call("register-relay-slot",
                           {"shift": "watch-live", "slot": 10, "broken_lines": []})
        c2 = next(row for row in result["outcomes"] if row["call_id"] == "c2")
        self.assertEqual((c2["status"], c2["reason"]), ("ineligible", "profile_unavailable"))
        self.assertIsNone(c2["receipt_no"])

    def test_retry_after_ineligible_slot_still_does_not_sign(self):
        self.seed_shift(shift="watch-retry")
        self.advance_to(10)
        with self.app.storage.connection() as conn:
            epoch = conn.execute(
                "SELECT max(epoch) FROM reader_profiles WHERE shelf=? AND actor='captain-a'",
                (SHELF,)).fetchone()[0]
        self.call("revoke-audience",
                  {"shelf": SHELF, "actor": "captain-a", "expected_epoch": epoch})
        first = self.call("register-relay-slot",
                          {"shift": "watch-retry", "slot": 10, "broken_lines": []})
        c2 = next(row for row in first["outcomes"] if row["call_id"] == "c2")
        self.assertEqual(c2["status"], "ineligible")
        # Re-registering the same slot returns the stored outcome without a new signature.
        again = self.call("register-relay-slot",
                          {"shift": "watch-retry", "slot": 10, "broken_lines": []})
        self.assertTrue(again["replayed"])
        self.assertEqual([row["status"] for row in again["outcomes"]], ["ineligible"])
        with self.app.storage.connection() as conn:
            signed = conn.execute(
                "SELECT count(*) FROM relay_receipts WHERE shift='watch-retry' AND status='signed'"
            ).fetchone()[0]
        self.assertEqual(signed, 0)

    def test_continuation_replans_remaining_slots_and_keeps_actual_receipts(self):
        self.seed_shift(shift="watch-cont")
        self.advance_to(10)
        outcome = self.call("register-relay-slot",
                            {"shift": "watch-cont", "slot": 10, "broken_lines": ["red-line"]})
        # On the live night green-line works: captain-a signs at slot 10.
        self.assertEqual([(row["call_id"], row["status"]) for row in outcome["outcomes"]],
                         [("c2", "signed")])
        continuation = self.call("replan-relay-shift", {
            "shift": "watch-cont", "expected_version": 1, "disabled_lines": ["green-line"]})
        self.assertEqual(continuation["version"], 2)
        self.assertEqual(continuation["from_slot"], 11)
        # green-line is now stopped for every remaining night; no further relay can succeed.
        self.assertEqual(continuation["selected"]["worst_teams"], 0)
        self.assertEqual(continuation["selected"]["full_nights"], 0)
        # Historical signed calls remain part of the operating table.
        self.assertEqual(continuation["selected"]["plan_calls"], ["c2"])
        report = self.call("inspect-relay-shift", {"shift": "watch-cont"})
        self.assertEqual(report["selected"]["version"], 2)
        self.expect_error("replan-relay-shift",
                          {"shift": "watch-cont", "expected_version": 1}, 409, "relay_plan_moved")
        self.advance_to(11)
        result = self.call("register-relay-slot",
                           {"shift": "watch-cont", "slot": 11, "broken_lines": []})
        self.assertEqual(result["outcomes"], [])

    def test_continuation_after_revocation_preserves_signed_delivery_and_recomputes_roster(self):
        self.seed_shift(shift="watch-rev")
        self.advance_to(10)
        self.call("register-relay-slot",
                  {"shift": "watch-rev", "slot": 10, "broken_lines": ["red-line"]})
        with self.app.storage.connection() as conn:
            epoch = conn.execute(
                "SELECT max(epoch) FROM reader_profiles WHERE shelf=? AND actor='volunteer'",
                (SHELF,)).fetchone()[0]
        self.call("revoke-audience",
                  {"shelf": SHELF, "actor": "volunteer", "expected_epoch": epoch})
        continuation = self.call("replan-relay-shift",
                                 {"shift": "watch-rev", "expected_version": 1})
        self.assertEqual(continuation["from_slot"], 11)
        remaining = {row["call_id"]: row for row in continuation["roster"] if row["slot"] >= 11}
        self.assertFalse(remaining["c3"]["eligible"])
        self.assertEqual(remaining["c3"]["reason"], "profile_unavailable")
        self.assertFalse(remaining["c4"]["eligible"])
        # The live night already delivered captain-a; the continuation table keeps that receipt.
        self.assertEqual(continuation["selected"]["plan_calls"], ["c2"])
        self.assertGreaterEqual(continuation["best"]["worst_teams"], 0)


class RelayIsolationTests(RelayCase):
    def test_fresh_database_survives_application_restart(self):
        self.seed_shift()
        db_path = self.db
        reopened = Application(db_path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.app = reopened
        report = self.call("inspect-relay-shift", {"shift": "watch-110"})
        self.assertEqual(report["selected"]["version"], 1)
        self.assertEqual(len(report["plans"]), 1)

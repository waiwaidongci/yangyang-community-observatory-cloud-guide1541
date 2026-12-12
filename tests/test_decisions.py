"""Validate concrete source-backed decisions and case-specific degradation."""
from service.domain import decisions
from tests.test_cycle import EvidenceCase


class SharedDecisionTests(EvidenceCase):
    def test_validation_rejects_bad_fixture_document(self):
        with self.assertRaises(ValueError):
            decisions.validate(self.sample["initial"]["rows"][-1]["record"])

    def test_foreign_question_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            decisions.query(self.sample["request"]["query"] | {"secret": "not-a-question"})

    def test_issued_quotes_are_exact_indexed_text(self):
        self.seed()
        result = self.find()
        originals = {entry["document"]: entry["record"] for entry in self.sample["initial"]["rows"]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for citation in result["citations"]:
            with self.subTest(document=citation["document"]):
                self.assertEqual(citation["quotation"], originals[citation["document"]]["quotation"])
                self.assertEqual(len(citation["reference"]), 64)
                self.assertEqual(citation["edition"], "morning-edition")

    def test_business_constraints_cannot_be_replaced_with_keywords(self):
        self.seed()
        value = self.find(words="unrelated lexical wording")
        self.assertEqual(value["decision"], self.sample["first"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        current = self.find(words="unrelated lexical wording")
        self.assertEqual(current["decision"], self.sample["second"])

    def test_first_query_and_follow_up_differ_after_refinement(self):
        self.seed()
        request = self.sample["request"]
        result = self.call("compare-evidence-questions", request | {"against": request["query"] | self.sample["changes"]})
        self.assertNotEqual(result["first"], result["second"])


class ObservatoryWeatherTests(EvidenceCase):
    def test_recent_checkpoint_supersedes_earlier_value_and_citation(self):
        self.seed()
        row = self.sample["initial"]["rows"][2]
        newest = row["record"]["details"] | {"observed_at": 109, "cloud_percent": 57}
        self.amend("newer-ridge-observation", {"details": newest}, source_index=2)
        result = self.find()
        self.assertEqual(result["decision"]["diagnostic"]["failed"], ["cloud_ceiling"])
        self.assertNotIn(row["document"], [item["document"] for item in result["citations"]])

    def test_day_desk_access_to_runbook_is_separate_from_public_appointment(self):
        self.seed()
        grant = self.sample["grant"] | {"scopes": ["published"], "expected_epoch": 1}
        self.call("register-audience", grant)
        value = self.find()
        self.assertEqual(value["decision"]["state"], "evidence_unavailable")
        self.assertIsNone(self.action("diagnose", self.sample["request"])["violation_count"])
        self.assertEqual(value["citations"], [])

    def test_two_values_for_latest_same_minute_get_separate_conflict(self):
        self.seed()
        row = self.sample["initial"]["rows"][2]
        variant = row["record"]["details"] | {"cloud_percent": 50}
        self.amend("parallel-ridge-note", {"details": variant}, source_index=2)
        metrics = self.find()["decision"]["diagnostic"]
        self.assertEqual(metrics["failed"], ["observation_consistency"])
        self.assertEqual(metrics["observed"]["conflicting_checkpoints"], ["ridge"])

    def test_stale_reading_reports_checkpoint_without_assuming_clear(self):
        self.seed()
        good = self.find(at=116)["decision"]
        self.assertTrue(good["issuable"])
        metrics = self.find(at=117)["decision"]["diagnostic"]
        self.assertEqual(metrics["observed"]["missing_checkpoints"], ["park-edge"])
        self.assertEqual(metrics["failed"], ["fresh_checkpoint_coverage"])

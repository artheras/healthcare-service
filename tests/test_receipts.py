"""Unified verifiable SHA-256 receipts on read-only public research and FHIR outputs. Synthetic fixtures only."""
import copy
import json
import tempfile
import unittest

from aria_healthcare import receipt
from aria_healthcare.pubmed import PubMedClient, digest
from aria_healthcare.service import ResearchService

from test_fhir import BUNDLE
from test_public_sources import DETAIL, EVENTS, LABELS, RECALLS, SEARCH, fda, trials


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def service(self):
        svc = ResearchService(self.temp.name, PubMedClient(), trials=trials([SEARCH, DETAIL]),
                              openfda=fda([EVENTS, LABELS, RECALLS]))
        self.addCleanup(svc.close)
        return svc

    def outputs(self):
        svc = self.service()
        return {
            "health_search_trials": svc.search_trials(condition="fixture"),
            "health_fetch_trial": svc.trial("NCT01234567"),
            "health_search_drug_adverse_events": svc.drug_adverse_events("fixture"),
            "health_search_drug_labels": svc.drug_labels("fixture"),
            "health_search_drug_recalls": svc.drug_recalls(classification="Class II"),
            "health_normalize_fhir": svc.normalize_fhir(json.dumps(BUNDLE)),
        }

    def test_every_research_output_carries_a_verifiable_receipt(self):
        for tool, result in self.outputs().items():
            with self.subTest(tool=tool):
                rec = result["receipt"]
                self.assertEqual(rec["schema_version"], "service.receipt.v1")
                self.assertEqual(rec["service"], "healthcare-service")
                self.assertEqual(rec["tool"], tool)
                self.assertIs(rec["read_only"], True)
                self.assertIs(rec["no_patient_storage"], True)
                self.assertEqual(rec["algorithm"], "sha256")
                self.assertEqual(len(rec["input_sha256"]), 64)
                self.assertTrue(rec["generated_at"])
                self.assertTrue(receipt.verify_receipt(result))

    def test_existing_fields_are_preserved(self):
        outputs = self.outputs()
        self.assertIn("studies", outputs["health_search_trials"])
        self.assertIn("content", outputs["health_fetch_trial"])
        for tool in ("health_search_trials", "health_fetch_trial", "health_search_drug_adverse_events",
                     "health_search_drug_labels", "health_search_drug_recalls"):
            self.assertIn("content_sha256", outputs[tool])
            self.assertIn("retrieved_at", outputs[tool])
            self.assertIs(outputs[tool]["receipt"]["offline"], False)
        fhir = outputs["health_normalize_fhir"]
        self.assertEqual(fhir["resource_count"], 10)
        self.assertIs(fhir["read_only"], True)
        self.assertIs(fhir["persisted"], False)
        self.assertEqual(fhir["receipt"]["input_sha256"], fhir["input_sha256"])
        self.assertIs(fhir["receipt"]["offline"], True)

    def test_canonical_hash_is_deterministic_and_key_order_independent(self):
        payload = {"b": [1, 2, {"z": 1, "a": "\u00e9"}], "a": {"y": None, "x": 1.5}}
        reordered = {"a": {"x": 1.5, "y": None}, "b": [1, 2, {"a": "\u00e9", "z": 1}]}
        self.assertEqual(receipt.canonical(payload), receipt.canonical(reordered))
        first = receipt.attach_receipt(payload, service="healthcare-service", tool="t",
                                       generated_at="2026-01-01T00:00:00+00:00")
        second = receipt.attach_receipt(reordered, service="healthcare-service", tool="t",
                                        generated_at="2026-02-02T00:00:00+00:00")
        self.assertEqual(first["receipt"]["canonical_payload_sha256"], second["receipt"]["canonical_payload_sha256"])
        self.assertEqual(receipt.payload_sha256(first), receipt.payload_sha256(payload))

    def test_same_inputs_give_same_payload_hash(self):
        a = self.service().normalize_fhir(json.dumps(BUNDLE))
        b = self.service().normalize_fhir(json.dumps(BUNDLE, indent=2))
        # normalized_at is a wall-clock field of the output, so compare the content apart from it.
        strip = lambda out: {k: v for k, v in out.items() if k not in ("receipt", "normalized_at")}
        self.assertEqual(receipt.payload_sha256(strip(a)), receipt.payload_sha256(strip(b)))
        self.assertEqual(a["receipt"]["input_sha256"], b["receipt"]["input_sha256"])
        c = self.service().search_trials(condition="fixture")
        d = self.service().search_trials(condition="fixture")
        strip_time = lambda out: {k: v for k, v in out.items() if k not in ("receipt", "retrieved_at")}
        self.assertEqual(receipt.payload_sha256(strip_time(c)), receipt.payload_sha256(strip_time(d)))
        self.assertEqual(c["receipt"]["input_sha256"], digest({"condition": "fixture", "intervention": None,
                                                               "term": None, "status": None, "phase": None,
                                                               "limit": 10}))

    def test_tampering_with_any_output_field_fails_verification(self):
        for tool, result in self.outputs().items():
            for key in [k for k in result if k != "receipt"]:
                with self.subTest(tool=tool, field=key):
                    tampered = copy.deepcopy(result)
                    value = tampered[key]
                    if isinstance(value, bool):
                        tampered[key] = not value
                    elif isinstance(value, (int, float)):
                        tampered[key] = value + 1
                    elif isinstance(value, str):
                        tampered[key] = value + "x"
                    elif isinstance(value, list):
                        tampered[key] = value + ["tampered"]
                    elif isinstance(value, dict):
                        tampered[key] = {**value, "tampered": True}
                    elif value is None:
                        tampered[key] = "tampered"
                    self.assertFalse(receipt.verify_receipt(tampered))
            removed = copy.deepcopy(result)
            removed.pop(next(k for k in result if k != "receipt"))
            self.assertFalse(receipt.verify_receipt(removed))
            added = copy.deepcopy(result)
            added["extra"] = 1
            self.assertFalse(receipt.verify_receipt(added))

    def test_nested_tampering_and_forged_hash_fail_verification(self):
        result = self.service().normalize_fhir(json.dumps(BUNDLE))
        tampered = copy.deepcopy(result)
        tampered["resources"][0]["summary"] = {"tampered": True}
        self.assertFalse(receipt.verify_receipt(tampered))
        forged = copy.deepcopy(tampered)
        forged["receipt"]["canonical_payload_sha256"] = receipt.payload_sha256(tampered)
        self.assertTrue(receipt.verify_receipt(forged))  # recomputing is possible; the receipt detects change, not authorship
        forged["receipt"]["canonical_payload_sha256"] = "0" * 64
        self.assertFalse(receipt.verify_receipt(forged))

    def test_missing_or_malformed_receipt_does_not_verify(self):
        result = self.service().normalize_fhir(json.dumps(BUNDLE))
        self.assertFalse(receipt.verify_receipt({k: v for k, v in result.items() if k != "receipt"}))
        self.assertFalse(receipt.verify_receipt(None))
        bad = copy.deepcopy(result)
        bad["receipt"]["schema_version"] = "other"
        self.assertFalse(receipt.verify_receipt(bad))
        bad = copy.deepcopy(result)
        bad["receipt"]["canonical_payload_sha256"] = "not-a-hash"
        self.assertFalse(receipt.verify_receipt(bad))

    def test_receipts_are_not_persisted(self):
        svc = self.service()
        before = svc.db.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        svc.normalize_fhir(json.dumps(BUNDLE))
        svc.search_trials(condition="fixture")
        self.assertEqual(svc.db.execute("SELECT COUNT(*) FROM records").fetchone()[0], before)


if __name__ == "__main__":
    unittest.main()

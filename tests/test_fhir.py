"""Offline tests for the read-only USCDI / FHIR R4 layer. All payloads are synthetic; HTTP and DNS are mocked."""
import io
import json
import socket
import tempfile
import unittest
import urllib.error
from pathlib import Path

from aria_healthcare.fhir import FhirReader, build_query, normalize_document, validate_base
from aria_healthcare.pubmed import PubMedClient
from aria_healthcare.server import DEFINITIONS, NETWORK_TOOLS, Server
from aria_healthcare.service import ResearchService

BASE = "https://fhir.example.org/r4"

PATIENT = {"resourceType": "Patient", "id": "p1", "meta": {"versionId": "2", "lastUpdated": "2026-01-02T03:04:05Z"},
           "identifier": [{"system": "urn:mrn", "value": "MRN-SECRET-1"}],
           "name": [{"family": "Testfamily", "given": ["Givenname"]}],
           "telecom": [{"system": "phone", "value": "555-0100"}],
           "address": [{"line": ["1 Example Street"], "city": "Exampleville"}],
           "gender": "female", "birthDate": "1984-03-09",
           "extension": [{"url": "http://hl7.org/fhir/us/core/StructureDefinition/us-core-birthsex",
                           "valueCode": "F"}]}
CONDITION = {"resourceType": "Condition", "id": "c1",
             "clinicalStatus": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-clinical",
                                           "code": "active"}]},
             "code": {"coding": [{"system": "http://snomed.info/sct", "code": "44054006", "display": "Diabetes"}]},
             "subject": {"reference": "https://fhir.example.org/r4/Patient/p1"}}
MEDICATION = {"resourceType": "MedicationRequest", "id": "m1", "status": "active", "intent": "order",
              "medicationCodeableConcept": {"text": "Example medication"},
              "subject": {"reference": "Patient/p1"}, "authoredOn": "2026-01-01",
              "dosageInstruction": [{"text": "Once daily"}]}
ALLERGY = {"resourceType": "AllergyIntolerance", "id": "a1", "patient": {"reference": "Patient/p1"},
           "code": {"coding": [{"system": "http://snomed.info/sct", "code": "91936005", "display": "Allergy to penicillin"}]},
           "criticality": "high",
           "reaction": [{"severity": "severe", "manifestation": [{"text": "Hives"}]}]}
VITAL = {"resourceType": "Observation", "id": "o1", "status": "final",
         "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/observation-category",
                                  "code": "vital-signs"}]}],
         "code": {"coding": [{"system": "http://loinc.org", "code": "85354-9", "display": "Blood pressure"}]},
         "subject": {"reference": "Patient/p1"}, "effectiveDateTime": "2026-01-02",
         "component": [{"code": {"coding": [{"system": "http://loinc.org", "code": "8480-6"}]},
                        "valueQuantity": {"value": 120, "unit": "mmHg"}},
                       {"code": {"coding": [{"system": "http://loinc.org", "code": "8462-4"}]},
                        "valueQuantity": {"value": 80, "unit": "mmHg"}}]}
LAB = {"resourceType": "Observation", "id": "o2", "status": "final",
       "category": [{"coding": [{"code": "laboratory"}]}],
       "code": {"coding": [{"system": "http://loinc.org", "code": "4548-4", "display": "Hemoglobin A1c"}]},
       "subject": {"reference": "Patient/p1"},
       "valueQuantity": {"value": 6.1, "unit": "%", "system": "http://unitsofmeasure.org", "code": "%"},
       "referenceRange": [{"low": {"value": 4.0, "unit": "%"}, "high": {"value": 5.6, "unit": "%"}}]}
IMMUNIZATION = {"resourceType": "Immunization", "id": "i1", "status": "completed",
                "vaccineCode": {"coding": [{"system": "http://hl7.org/fhir/sid/cvx", "code": "140"}]},
                "patient": {"reference": "Patient/p1"}, "occurrenceDateTime": "2025-10-01", "lotNumber": "LOT1"}
PROCEDURE = {"resourceType": "Procedure", "id": "pr1", "status": "completed", "code": {"text": "Example procedure"},
             "subject": {"reference": "Patient/p1"}, "performedDateTime": "2025-05-05"}
REPORT = {"resourceType": "DiagnosticReport", "id": "d1", "status": "final", "code": {"text": "CBC panel"},
          "subject": {"reference": "Patient/p1"}, "result": [{"reference": "Observation/o2"}]}
UNKNOWN = {"resourceType": "Basic", "id": "b 1"}

BUNDLE = {"resourceType": "Bundle", "id": "bundle-1", "type": "searchset", "total": 10,
          "entry": [{"fullUrl": f"https://fhir.example.org/r4/{r['resourceType']}/{r['id']}", "resource": r}
                    for r in (PATIENT, CONDITION, MEDICATION, ALLERGY, VITAL, LAB, IMMUNIZATION, PROCEDURE,
                              REPORT, UNKNOWN)]}


class Response(io.BytesIO):
    def __init__(self, data, url, status=200):
        super().__init__(data)
        self.url, self.status = url, status

    def geturl(self):
        return self.url

    def getcode(self):
        return self.status


class Opener:
    def __init__(self, items):
        self.items, self.calls = list(items), []

    def open(self, request, timeout):
        self.calls.append(request)
        value = self.items.pop(0)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, tuple):
            status, body = value
            raise urllib.error.HTTPError(request.full_url, status, "fixture", {}, io.BytesIO(body))
        if isinstance(value, tuple):
            pass
        url = value[1] if isinstance(value, tuple) else request.full_url
        return Response(value if isinstance(value, bytes) else json.dumps(value).encode(), url)


def public_resolver(host, port, type=None):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def private_resolver(host, port, type=None):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))]


def by_type(result, rtype, rid=None):
    return [r for r in result["resources"] if r["resource_type"] == rtype and (rid is None or r["provenance"]["reference"] == f"{rtype}/{rid}")]


class NormalizeTests(unittest.TestCase):
    def test_bundle_grouped_by_uscdi_class_with_provenance(self):
        result = normalize_document(json.dumps(BUNDLE))
        self.assertEqual(result["input_kind"], "Bundle")
        self.assertEqual(result["resource_count"], 10)
        self.assertEqual(result["bundle"]["bundle_type"], "searchset")
        classes = result["uscdi_class_counts"]
        for name in ("Patient Demographics", "Problems", "Medications", "Allergies and Intolerances",
                     "Vital Signs", "Laboratory", "Immunizations", "Procedures"):
            self.assertEqual(classes.get(name), 1, name)
        condition = by_type(result, "Condition")[0]
        self.assertEqual(condition["summary"]["subject"], "Patient/p1")
        self.assertEqual(condition["summary"]["code"]["coding"][0]["code"], "44054006")
        patient = by_type(result, "Patient")[0]
        self.assertEqual(patient["provenance"]["version_id"], "2")
        self.assertEqual(patient["provenance"]["reference"], "Patient/p1")
        self.assertEqual(len(patient["content_sha256"]), 64)
        self.assertEqual(by_type(result, "Observation", "o1")[0]["summary"]["components"][0]["value"]["value"], 120)
        self.assertEqual(by_type(result, "Observation", "o2")[0]["summary"]["value"]["value"], 6.1)
        self.assertEqual(by_type(result, "DiagnosticReport")[0]["summary"]["results"], ["Observation/o2"])
        self.assertEqual(by_type(result, "MedicationRequest")[0]["summary"]["dosage"], ["Once daily"])
        self.assertEqual(by_type(result, "AllergyIntolerance")[0]["summary"]["reactions"][0]["severity"], "severe")
        self.assertTrue(by_type(result, "Immunization")[0]["summary"]["lot_number_present"])
        self.assertFalse(result["clinical_interpretation"])
        self.assertFalse(result["persisted"])

    def test_patient_direct_identifiers_redacted_by_default(self):
        result = normalize_document(BUNDLE)
        text = json.dumps(result)
        for secret in ("MRN-SECRET-1", "Testfamily", "Givenname", "555-0100", "Example Street", "1984-03-09"):
            self.assertNotIn(secret, text)
        summary = by_type(result, "Patient")[0]["summary"]
        self.assertEqual(summary["birth_date"], "1984")
        self.assertEqual(summary["birth_date_precision"], "year")
        self.assertEqual(summary["gender"], "female")
        self.assertEqual(summary["birth_sex"], "F")
        self.assertEqual(summary["redacted_fields"], ["address", "identifier", "name", "telecom"])
        self.assertTrue(result["identifiers_redacted"])

    def test_redaction_can_be_disabled_explicitly(self):
        summary = by_type(normalize_document(PATIENT, redact=False), "Patient")[0]["summary"]
        self.assertEqual(summary["birth_date"], "1984-03-09")
        self.assertEqual(summary["name"][0]["family"], "Testfamily")

    def test_single_resource_and_structural_issues(self):
        result = normalize_document({"resourceType": "Observation", "id": "x"})
        self.assertEqual(result["input_kind"], "Resource")
        codes = [i["code"] for i in result["resources"][0]["issues"]]
        self.assertIn("missing-status", codes)
        self.assertIn("missing-code", codes)
        unknown = by_type(normalize_document(BUNDLE), "Basic")[0]
        self.assertIn("invalid-id", [i["code"] for i in unknown["issues"]])
        self.assertIn("resource-type-outside-supported-uscdi-classes", [i["code"] for i in unknown["issues"]])
        self.assertIsNone(unknown["provenance"]["reference"])
        bad_gender = normalize_document({"resourceType": "Patient", "gender": "F"})
        self.assertIn("invalid-gender-code", [i["code"] for i in bad_gender["resources"][0]["issues"]])

    def test_invalid_inputs_rejected(self):
        for bad in ("not json", "[]", "{}", json.dumps({"resourceType": "Bundle", "entry": {}}),
                    json.dumps({"resourceType": "OperationOutcome", "issue": []}), ""):
            with self.assertRaises(ValueError, msg=bad):
                normalize_document(bad)
        with self.assertRaises(ValueError):
            normalize_document('{"resourceType": "Patient", "resourceType": "Patient"}')
        with self.assertRaises(ValueError):
            normalize_document(PATIENT, redact="yes")

    def test_deterministic_hash(self):
        a, b = normalize_document(BUNDLE), normalize_document(json.dumps(BUNDLE, indent=2))
        self.assertEqual(a["input_sha256"], b["input_sha256"])


class QueryBuildTests(unittest.TestCase):
    def test_read_and_search_paths(self):
        self.assertEqual(build_query(resource_type="Patient", resource_id="p1"), ("Patient/p1", "read"))
        path, mode = build_query(resource_type="Observation", patient="Patient/p1", category="vital-signs", limit=5)
        self.assertEqual(mode, "search")
        self.assertEqual(path, "Observation?patient=p1&category=vital-signs&_count=5")
        path, _ = build_query(resource_type="Condition", code="http://snomed.info/sct|44054006", date="ge2025-01")
        self.assertIn("code=http%3A%2F%2Fsnomed.info%2Fsct%7C44054006", path)

    def test_rejects_unsafe_or_inconsistent_parameters(self):
        bad = [dict(resource_type="Patient"),
               dict(resource_type="Observation"),
               dict(resource_type="Condition", resource_id="../../Patient"),
               dict(resource_type="Condition", resource_id="c1", patient="p1"),
               dict(resource_type="Condition", patient="p1&_include=*"),
               dict(resource_type="Observation", category="made-up"),
               dict(resource_type="Observation", patient="p1", date="yesterday"),
               dict(resource_type="Observation", patient="p1", limit=0),
               dict(resource_type="Observation", patient="p1", limit=51),
               dict(resource_type="Binary", resource_id="b1"),
               dict(resource_type="Patient", patient="p1")]
        for args in bad:
            with self.assertRaises(ValueError, msg=str(args)):
                build_query(**args)


class BaseValidationTests(unittest.TestCase):
    def test_allowlisted_public_base_accepted(self):
        self.assertEqual(validate_base(BASE + "/", [BASE], public_resolver), BASE)

    def test_ssrf_and_allowlist_rejections(self):
        cases = [
            (BASE, [], public_resolver),
            ("https://other.example.org/r4", [BASE], public_resolver),
            (BASE, [BASE], private_resolver),
            ("http://fhir.example.org/r4", ["http://fhir.example.org/r4"], public_resolver),
            ("https://user:pw@fhir.example.org/r4", ["https://user:pw@fhir.example.org/r4"], public_resolver),
            ("https://fhir.example.org:8443/r4", ["https://fhir.example.org:8443/r4"], public_resolver),
            ("https://127.0.0.1/r4", ["https://127.0.0.1/r4"], public_resolver),
            ("https://169.254.169.254/", ["https://169.254.169.254"], public_resolver),
            ("https://[::1]/r4", ["https://[::1]/r4"], public_resolver),
            ("https://localhost/r4", ["https://localhost/r4"], public_resolver),
            ("https://fhir.example.org/../admin", ["https://fhir.example.org/../admin"], public_resolver),
            ("https://fhir.example.org/r4?x=1", ["https://fhir.example.org/r4?x=1"], public_resolver),
            ("https://metadata.internal/", ["https://metadata.internal"], public_resolver),
        ]
        for base, allow, resolver in cases:
            with self.assertRaises(ValueError, msg=base):
                validate_base(base, allow, resolver)

    def test_mixed_public_and_private_resolution_rejected(self):
        def mixed(host, port, type=None):
            return public_resolver(host, port) + private_resolver(host, port)
        with self.assertRaises(ValueError):
            validate_base(BASE, [BASE], mixed)


class ReaderTests(unittest.TestCase):
    def reader(self, items, enabled=True, allowlist=(BASE,)):
        opener = Opener(items)
        return FhirReader(enabled=enabled, allowlist=list(allowlist), opener=opener, resolver=public_resolver), opener

    def test_search_uses_get_and_normalizes_bundle(self):
        reader, opener = self.reader([BUNDLE])
        result = reader.read(BASE, resource_type="Condition", patient="p1")
        request = opener.calls[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, BASE + "/Condition?patient=p1&_count=20")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(result["source"]["kind"], "fhir_server")
        self.assertEqual(result["source"]["mode"], "search")
        self.assertNotIn("Testfamily", json.dumps(result))

    def test_read_single_resource(self):
        reader, _ = self.reader([CONDITION])
        result = reader.read(BASE, resource_type="Condition", resource_id="c1")
        self.assertEqual(result["input_kind"], "Resource")
        self.assertEqual(result["source"]["request_path"], "/Condition/c1")

    def test_network_disabled_by_default(self):
        reader, opener = self.reader([BUNDLE], enabled=False)
        with self.assertRaises(ValueError):
            reader.read(BASE, resource_type="Condition", patient="p1")
        self.assertEqual(opener.calls, [])

    def test_non_allowlisted_base_never_requested(self):
        reader, opener = self.reader([BUNDLE])
        with self.assertRaises(ValueError):
            reader.read("https://evil.example.net/r4", resource_type="Condition", patient="p1")
        self.assertEqual(opener.calls, [])

    def test_http_errors_redirects_and_bad_payloads(self):
        cases = [(404, b"{}"), (401, b"{}"), (429, b"{}"), (500, b"{}"), (302, b"")]
        for status, body in cases:
            reader, _ = self.reader([(status, body)])
            with self.assertRaises(ValueError, msg=str(status)):
                reader.read(BASE, resource_type="Condition", resource_id="c1")
        reader, _ = self.reader([b"<html>"])
        with self.assertRaises(ValueError):
            reader.read(BASE, resource_type="Condition", resource_id="c1")
        reader, _ = self.reader([{"resourceType": "OperationOutcome", "issue": []}])
        with self.assertRaises(ValueError):
            reader.read(BASE, resource_type="Condition", resource_id="c1")
        reader, _ = self.reader([PATIENT])
        with self.assertRaises(ValueError):
            reader.read(BASE, resource_type="Condition", resource_id="c1")
        reader, _ = self.reader([CONDITION])
        with self.assertRaises(ValueError):
            reader.read(BASE, resource_type="Condition", patient="p1")
        reader, _ = self.reader([urllib.error.URLError("down")])
        with self.assertRaises(ValueError):
            reader.read(BASE, resource_type="Condition", resource_id="c1")

    def test_redirect_to_other_url_refused(self):
        reader, _ = self.reader([(BUNDLE, "https://elsewhere.example.org/r4/Condition")])
        # Opener fixture returns the requested URL; simulate a followed redirect explicitly.
        reader.opener.open = lambda request, timeout: Response(json.dumps(BUNDLE).encode(), "https://elsewhere.example.org/")
        with self.assertRaises(ValueError):
            reader.read(BASE, resource_type="Condition", patient="p1")


class McpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.opener = Opener([BUNDLE])
        reader = FhirReader(enabled=True, allowlist=[BASE], opener=self.opener, resolver=public_resolver)
        self.service = ResearchService(Path(self.tmp.name), PubMedClient(enabled=False), fhir=reader)
        self.addCleanup(self.service.close)
        self.server = Server(self.service)
        self.server.dispatch({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        self.server.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, name, args):
        return self.server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": name, "arguments": args}})["result"]

    def test_tools_registered_read_only(self):
        tools = {t["name"]: t for t in self.server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
        for name in ("health_normalize_fhir", "health_read_fhir"):
            self.assertTrue(tools[name]["annotations"]["readOnlyHint"])
            self.assertFalse(tools[name]["annotations"]["destructiveHint"])
        self.assertFalse(tools["health_normalize_fhir"]["annotations"]["openWorldHint"])
        self.assertTrue(tools["health_read_fhir"]["annotations"]["openWorldHint"])
        self.assertIn("health_read_fhir", NETWORK_TOOLS)
        self.assertNotIn("health_normalize_fhir", NETWORK_TOOLS)
        self.assertEqual(len(DEFINITIONS), 25)

    def test_normalize_tool_offline_and_not_persisted(self):
        before = self.service.db.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        result = self.call("health_normalize_fhir", {"fhir_json": json.dumps(BUNDLE)})
        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["resource_count"], 10)
        self.assertNotIn("Testfamily", result["content"][0]["text"])
        self.assertEqual(self.service.db.execute("SELECT COUNT(*) FROM records").fetchone()[0], before)
        events = self.service.db.execute("SELECT operation FROM events").fetchall()
        self.assertEqual(events, [("health_normalize_fhir",)])

    def test_read_tool(self):
        result = self.call("health_read_fhir", {"base_url": BASE, "resource_type": "Observation", "patient": "p1"})
        self.assertFalse(result["isError"], result)
        self.assertEqual(json.loads(result["content"][0]["text"])["source"]["mode"], "search")

    def test_invalid_arguments_and_errors_do_not_echo_input(self):
        for name, args in (("health_normalize_fhir", {}),
                           ("health_normalize_fhir", {"fhir_json": json.dumps(BUNDLE), "extra": 1}),
                           ("health_read_fhir", {"base_url": BASE, "resource_type": "Binary"}),
                           ("health_read_fhir", {"base_url": BASE, "resource_type": "Condition", "resource_id": "a/b"})):
            self.assertTrue(self.call(name, args)["isError"], args)
        result = self.call("health_normalize_fhir", {"fhir_json": '{"resourceType": "Patient", "name": [{"family": "Testfamily"}]'})
        self.assertTrue(result["isError"])
        self.assertNotIn("Testfamily", result["content"][0]["text"])
        result = self.call("health_read_fhir", {"base_url": "https://secret-internal.example.org", "resource_type": "Condition", "patient": "p1"})
        self.assertTrue(result["isError"])
        self.assertNotIn("secret-internal", result["content"][0]["text"])

    def test_capabilities_report_fhir_layer(self):
        caps = self.service.capabilities()["fhir"]
        self.assertTrue(caps["offline_normalization"])
        self.assertTrue(caps["server_reads_enabled"])
        self.assertFalse(caps["server_writes"])


if __name__ == "__main__":
    unittest.main()

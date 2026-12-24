"""Offline tests for the read-only ClinicalTrials.gov and openFDA tools. All payloads are synthetic."""
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse

from aria_healthcare.clinicaltrials import ClinicalTrialsClient
from aria_healthcare.openfda import OpenFDAClient, quote_term
from aria_healthcare.pubmed import PubMedClient, digest
from aria_healthcare.server import DEFINITIONS, Server
from aria_healthcare.service import ResearchService


class Response(io.BytesIO):
    def __init__(self, data, url, status=200):
        super().__init__(data)
        self.url, self.status = url, status

    def geturl(self):
        return self.url

    def getcode(self):
        return self.status


class Opener:
    """Serves queued payloads; a payload may be an Exception, bytes, or (status, bytes) for HTTP errors."""

    def __init__(self, items):
        self.items = list(items)
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request.full_url, timeout))
        value = self.items.pop(0)
        if isinstance(value, tuple):
            status, body = value
            raise urllib.error.HTTPError(request.full_url, status, "fixture", value[2] if len(value) > 2 else {}, io.BytesIO(body))
        if isinstance(value, Exception):
            raise value
        if isinstance(value, str):  # simulate a redirect to another URL
            return Response(b"{}", value)
        return Response(value, request.full_url)


def study(nct="NCT01234567", phases=("PHASE2",)):
    return {"protocolSection": {
        "identificationModule": {"nctId": nct, "briefTitle": "Synthetic fixture study", "officialTitle": "Synthetic official title"},
        "statusModule": {"overallStatus": "RECRUITING", "startDateStruct": {"date": "2025-01-01"},
                         "lastUpdatePostDateStruct": {"date": "2026-01-02"}},
        "sponsorCollaboratorsModule": {"leadSponsor": {"name": "Fixture Sponsor"}},
        "descriptionModule": {"briefSummary": "Synthetic summary, not medical evidence."},
        "conditionsModule": {"conditions": ["Fixture condition"]},
        "designModule": {"studyType": "INTERVENTIONAL", "phases": list(phases), "enrollmentInfo": {"count": 40, "type": "ESTIMATED"}},
        "armsInterventionsModule": {"interventions": [{"type": "DRUG", "name": "Fixture drug"}, {"type": "DRUG", "name": "Fixture drug"}],
                                    "armGroups": [{"label": "Arm A", "type": "EXPERIMENTAL"}]},
        "outcomesModule": {"primaryOutcomes": [{"measure": "Fixture measure", "timeFrame": "Week 12"}]},
        "eligibilityModule": {"eligibilityCriteria": "Inclusion: synthetic adults.", "sex": "ALL", "minimumAge": "18 Years"},
        "referencesModule": {"references": [{"pmid": "12345", "type": "RESULT", "citation": "Fixture citation."},
                                            {"pmid": "bad", "type": "BACKGROUND", "citation": "Other."}]},
    }, "hasResults": False}


SEARCH = json.dumps({"totalCount": 44, "studies": [study()], "nextPageToken": "abc"}).encode()
DETAIL = json.dumps(study()).encode()
META = {"disclaimer": "Do not rely on openFDA to make decisions regarding medical care.", "license": "https://open.fda.gov/license/",
        "terms": "https://open.fda.gov/terms/", "last_updated": "2026-12-01"}
EVENTS = json.dumps({"meta": {**META, "results": {"skip": 0, "limit": 1, "total": 7}}, "results": [{
    "safetyreportid": "1000", "safetyreportversion": "1", "receivedate": "20250101", "serious": "1", "seriousnesshospitalization": "1",
    "occurcountry": "US", "patient": {"patientsex": "2", "patientonsetage": "61",
                                      "reaction": [{"reactionmeddrapt": "Nausea", "reactionoutcome": "1"}],
                                      "drug": [{"medicinalproduct": "FIXTURE", "drugcharacterization": "1",
                                                "openfda": {"generic_name": ["FIXTURESODIUM"]}}]}}]}).encode()
LABELS = json.dumps({"meta": {**META, "results": {"skip": 0, "limit": 1, "total": 1}}, "results": [{
    "id": "spl-1", "set_id": "015a6179-bacb-452d-b594-4de628ddc11d", "version": "3", "effective_time": "20240101",
    "openfda": {"brand_name": ["Fixture Brand"], "generic_name": ["FIXTURESODIUM"], "route": ["ORAL"]},
    "boxed_warning": ["WARNING: synthetic boxed warning."], "indications_and_usage": ["Fixture uses."]}]}).encode()
RECALLS = json.dumps({"meta": {**META, "results": {"skip": 0, "limit": 1, "total": 2}}, "results": [{
    "recall_number": "D-001-2025", "classification": "Class II", "status": "Ongoing", "product_description": "Fixture tablets",
    "reason_for_recall": "Fixture reason", "recalling_firm": "Fixture Firm", "recall_initiation_date": "20250101"}]}).encode()
NOT_FOUND = json.dumps({"error": {"code": "NOT_FOUND", "message": "No matches found!"}}).encode()


def trials(items, enabled=True):
    return ClinicalTrialsClient(enabled=enabled, opener=Opener(items), sleep=lambda _: None)


def fda(items, enabled=True, api_key=""):
    return OpenFDAClient(enabled=enabled, opener=Opener(items), sleep=lambda _: None, api_key=api_key)


def query(url):
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)


class ClinicalTrialsTests(unittest.TestCase):
    def test_search_builds_fixed_origin_query_and_provenance(self):
        client = trials([SEARCH])
        result = client.search(condition="asthma & copd", intervention="fixture", status="RECRUITING", phase="PHASE2", limit=5)
        url = client.opener.calls[0][0]
        self.assertTrue(url.startswith("https://clinicaltrials.gov/api/v2/studies?"))
        params = query(url)
        self.assertEqual(params["query.cond"], ["asthma & copd"])
        self.assertEqual(params["query.intr"], ["fixture"])
        self.assertEqual(params["filter.overallStatus"], ["RECRUITING"])
        self.assertEqual(params["aggFilters"], ["phase:2"])
        self.assertEqual(params["pageSize"], ["5"])
        row = result["studies"][0]
        self.assertEqual(row["url"], "https://clinicaltrials.gov/study/NCT01234567")
        self.assertEqual(row["interventions"], ["Fixture drug"])
        self.assertEqual(result["total"], 44)
        self.assertTrue(result["more_results_available"])
        self.assertFalse(result["exhaustive"])
        content = {k: result[k] for k in ("query", "studies", "returned", "total", "more_results_available")}
        self.assertEqual(result["content_sha256"], digest(content))

    def test_fetch_detail_normalizes_lowercase_and_links_source(self):
        client = trials([DETAIL])
        result = client.fetch("nct01234567")
        self.assertEqual(client.opener.calls[0][0], "https://clinicaltrials.gov/api/v2/studies/NCT01234567?format=json")
        content = result["content"]
        self.assertEqual(result["source_url"], "https://clinicaltrials.gov/study/NCT01234567")
        self.assertEqual(content["enrollment"], 40)
        self.assertEqual(content["primary_outcomes"][0]["measure"], "Fixture measure")
        self.assertEqual(content["references"][0]["pmid"], "12345")
        self.assertIsNone(content["references"][1]["pmid"])
        self.assertFalse(content["results_data_included"])
        self.assertEqual(result["content_sha256"], digest(content))

    def test_invalid_inputs_rejected_before_network(self):
        client = trials([])
        for kwargs in ({}, {"condition": " "}, {"condition": "x", "status": "recruiting"}, {"term": "x", "phase": "PHASE5"},
                       {"condition": "x", "limit": 0}, {"condition": "x", "limit": True}, {"condition": "a\x00b".replace("\\x00", chr(0))}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                client.search(**kwargs)
        for bad in ("NCT123", "12345678", "NCT012345678", "NCT0123456a", None, "https://evil.invalid/"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                client.fetch(bad)
        self.assertEqual(client.opener.calls, [])

    def test_disabled_network_makes_no_requests(self):
        client = trials([], enabled=False)
        with self.assertRaisesRegex(ValueError, "disabled"):
            client.search(condition="asthma")
        with self.assertRaisesRegex(ValueError, "disabled"):
            client.fetch("NCT01234567")
        self.assertEqual(client.opener.calls, [])

    def test_missing_or_mismatched_study(self):
        with self.assertRaisesRegex(ValueError, "requested study"):
            trials([(404, b"NCT number NCT99999999 not found")]).fetch("NCT99999999")
        with self.assertRaisesRegex(ValueError, "requested study"):
            trials([json.dumps(study("NCT07654321")).encode()]).fetch("NCT01234567")

    def test_malformed_responses_rejected(self):
        for data in (b"not json", b"[]", b'{"studies": "x"}', b'{"studies": [{"protocolSection": {}}]}', b"x" * 4_000_001,
                     b'{"studies": [], "studies": []}'):
            with self.subTest(size=len(data)), self.assertRaises(ValueError):
                trials([data]).search(condition="asthma")

    def test_redirect_rejected(self):
        with self.assertRaisesRegex(ValueError, "redirect"):
            trials(["https://evil.invalid/"]).search(condition="asthma")


class OpenFDATests(unittest.TestCase):
    def test_adverse_events_query_and_provenance(self):
        client = fda([EVENTS])
        result = client.adverse_events('fix"ture', reaction="Nausea", serious_only=True, limit=3)
        url = client.opener.calls[0][0]
        self.assertTrue(url.startswith("https://api.fda.gov/drug/event.json?"))
        params = query(url)
        self.assertEqual(params["search"], ['patient.drug.medicinalproduct:"fix\\"ture" AND patient.reaction.reactionmeddrapt:"Nausea" AND serious:1'])
        self.assertEqual(params["limit"], ["3"])
        row = result["results"][0]
        self.assertEqual(row["reactions"][0]["term"], "Nausea")
        self.assertTrue(row["serious"])
        self.assertTrue(row["seriousness"]["hospitalization"])
        self.assertEqual(row["patient_sex"], "female")
        self.assertEqual(result["total"], 7)
        self.assertEqual(result["dataset_last_updated"], "2026-12-01")
        self.assertIn("medical care", result["disclaimer"])
        self.assertEqual(result["api_url"], url)

    def test_labels_and_recalls(self):
        client = fda([LABELS, RECALLS])
        label = client.labels("fixture", limit=2)["results"][0]
        self.assertEqual(label["sections"]["boxed_warning"], "WARNING: synthetic boxed warning.")
        self.assertEqual(label["url"], "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=015a6179-bacb-452d-b594-4de628ddc11d")
        self.assertIn("openfda.generic_name", query(client.opener.calls[0][0])["search"][0])
        recall = client.recalls(drug="fixture", classification="Class II", status="Ongoing")["results"][0]
        self.assertTrue(client.opener.calls[1][0].startswith("https://api.fda.gov/drug/enforcement.json?"))
        self.assertEqual(recall["classification"], "Class II")
        self.assertEqual(query(client.opener.calls[1][0])["search"],
                         ['product_description:"fixture" AND classification:"Class II" AND status:"Ongoing"'])

    def test_api_key_sent_but_never_returned(self):
        client = fda([LABELS], api_key="secret-fixture-key")
        result = client.labels("fixture")
        self.assertIn("api_key=secret-fixture-key", client.opener.calls[0][0])
        self.assertNotIn("secret-fixture-key", json.dumps(result))

    def test_no_matches_returns_empty_result(self):
        result = fda([(404, NOT_FOUND)]).labels("zzzzqqqxx")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["returned"], 0)

    def test_rate_limit_retries_then_reports_clearly(self):
        error = urllib.error.HTTPError("https://redacted", 429, "limited", {"Retry-After": "2"}, None)
        delays = []
        client = OpenFDAClient(enabled=True, opener=Opener([error, EVENTS]), sleep=delays.append, api_key="")
        self.assertEqual(client.adverse_events("fixture")["returned"], 1)
        self.assertIn(2, delays)
        client = fda([(429, b"{}"), (429, b"{}"), (429, b"{}")])
        with self.assertRaisesRegex(ValueError, "rate limit"):
            client.adverse_events("fixture")
        self.assertEqual(len(client.opener.calls), 3)

    def test_client_errors_not_retried_and_network_errors_bounded(self):
        client = fda([(403, b"{}")])
        with self.assertRaisesRegex(ValueError, "HTTP 403"):
            client.labels("fixture")
        self.assertEqual(len(client.opener.calls), 1)
        client = fda([urllib.error.URLError("down")] * 3)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            client.labels("fixture")
        self.assertEqual(len(client.opener.calls), 3)

    def test_invalid_inputs_and_disabled_network(self):
        client = fda([])
        for call in (lambda: client.adverse_events(""), lambda: client.adverse_events("x", serious_only="yes"),
                     lambda: client.adverse_events("x", limit=21), lambda: client.labels("x", limit=11),
                     lambda: client.recalls(), lambda: client.recalls(classification="Class IV"),
                     lambda: client.recalls(status="Closed"), lambda: client.labels("x" * 201)):
            with self.assertRaises(ValueError):
                call()
        self.assertEqual(client.opener.calls, [])
        off = fda([], enabled=False)
        with self.assertRaisesRegex(ValueError, "disabled"):
            off.recalls(classification="Class I")
        self.assertEqual(off.opener.calls, [])

    def test_quote_escaping(self):
        self.assertEqual(quote_term('a"b'), '"a\\"b"')


class MCPSourceToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.trials = trials([SEARCH, DETAIL])
        self.fda = fda([EVENTS, LABELS, RECALLS])
        self.service = ResearchService(self.temp.name, PubMedClient(), trials=self.trials, openfda=self.fda)
        self.server = Server(self.service)
        self.server.dispatch({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        self.server.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def tearDown(self):
        self.service.close()
        self.temp.cleanup()

    def tool(self, name, arguments):
        reply = self.server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": arguments}})
        return reply["result"]

    def test_tools_listed_as_read_only_open_world(self):
        tools = {t["name"]: t for t in self.server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
        for name in ("health_search_trials", "health_fetch_trial", "health_search_drug_adverse_events",
                     "health_search_drug_labels", "health_search_drug_recalls"):
            self.assertTrue(tools[name]["annotations"]["readOnlyHint"], name)
            self.assertTrue(tools[name]["annotations"]["openWorldHint"], name)
            self.assertFalse(tools[name]["annotations"]["destructiveHint"], name)

    def test_calls_return_structured_results(self):
        cases = [("health_search_trials", {"condition": "fixture"}, "studies"),
                 ("health_fetch_trial", {"nct_id": "NCT01234567"}, "content"),
                 ("health_search_drug_adverse_events", {"drug": "fixture"}, "results"),
                 ("health_search_drug_labels", {"drug": "fixture"}, "results"),
                 ("health_search_drug_recalls", {"classification": "Class II"}, "results")]
        for name, args, key in cases:
            with self.subTest(tool=name):
                result = self.tool(name, args)
                self.assertFalse(result["isError"], result)
                self.assertIn(key, json.loads(result["content"][0]["text"]))

    def test_schema_rejects_bad_arguments(self):
        for name, args in (("health_search_trials", {"status": "RECRUITING", "extra": 1}),
                           ("health_search_trials", {"phase": "phase2"}),
                           ("health_fetch_trial", {"nct_id": "12345678"}),
                           ("health_fetch_trial", {}),
                           ("health_search_drug_adverse_events", {}),
                           ("health_search_drug_labels", {"drug": "x", "limit": 50}),
                           ("health_search_drug_recalls", {"classification": "class ii"})):
            with self.subTest(tool=name, args=args):
                self.assertTrue(self.tool(name, args)["isError"])
        self.assertEqual(self.trials.opener.calls + self.fda.opener.calls, [])

    def test_search_trials_requires_a_term(self):
        result = self.tool("health_search_trials", {"status": "RECRUITING"})
        self.assertTrue(result["isError"])
        self.assertIn("at least one", result["content"][0]["text"])

    def test_default_sources_follow_pubmed_network_switch(self):
        service = ResearchService(self.temp.name + "/off", PubMedClient())
        try:
            self.assertFalse(service.trials.enabled)
            self.assertFalse(service.openfda.enabled)
            caps = service.capabilities()
            self.assertIn("openFDA", caps["providers"])
            self.assertFalse(caps["provider_network_enabled"]["ClinicalTrials.gov API v2"])
            with self.assertRaisesRegex(ValueError, "disabled"):
                service.search_trials(condition="fixture")
        finally:
            service.close()
        self.assertEqual(len(DEFINITIONS), 25)


if __name__ == "__main__":
    unittest.main()

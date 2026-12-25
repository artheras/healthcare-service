"""Read-only USCDI / FHIR R4 compatibility layer: offline normalization and guarded GET-only reads.

Nothing here writes to a FHIR server, persists resources, or interprets records clinically.
Direct identifiers are redacted by default and resource content is never logged.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .public_http import MAX_RESPONSE, USER_AGENT, clip, mapping
from .pubmed import NoRedirect, digest

FHIR_JSON = "application/fhir+json"
MAX_INPUT_CHARS = 400_000
MAX_RESOURCES = 500
MAX_COUNT = 50
ID_RE = re.compile(r"[A-Za-z0-9\-\.]{1,64}")
DATE_RE = re.compile(r"(\d{4})(?:-\d{2}(?:-\d{2})?)?(?:T[0-9:.]+(?:Z|[+\-]\d{2}:\d{2})?)?")
HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9\-\.]*[a-z0-9])?")
TOKEN_RE = re.compile(r"[A-Za-z0-9\-\._|,]{1,200}")
SYSTEM_CODE_RE = re.compile(r"[A-Za-z0-9:/\._\-]+\|[A-Za-z0-9\-\._,]{1,100}")
DATE_PARAM_RE = re.compile(r"(eq|ne|gt|lt|ge|le|sa|eb)?\d{4}(-\d{2}(-\d{2})?)?")

# FHIR R4 resource types grouped by the USCDI data class they carry.
USCDI_CLASSES = {
    "Patient": "Patient Demographics",
    "RelatedPerson": "Patient Demographics",
    "Condition": "Problems",
    "MedicationRequest": "Medications",
    "MedicationStatement": "Medications",
    "MedicationDispense": "Medications",
    "Medication": "Medications",
    "AllergyIntolerance": "Allergies and Intolerances",
    "Observation": "Laboratory / Vital Signs / Clinical Tests",
    "Immunization": "Immunizations",
    "Procedure": "Procedures",
    "DiagnosticReport": "Laboratory / Diagnostic Imaging",
    "Encounter": "Encounter Information",
    "DocumentReference": "Clinical Notes",
    "CarePlan": "Assessment and Plan of Treatment",
    "CareTeam": "Care Team Members",
    "Goal": "Goals",
    "Device": "Medical Devices",
    "ServiceRequest": "Orders",
    "Coverage": "Health Insurance Information",
    "Organization": "Provenance",
    "Practitioner": "Provenance",
    "PractitionerRole": "Provenance",
    "Provenance": "Provenance",
    "Specimen": "Laboratory",
    "Location": "Encounter Information",
}
SEARCHABLE = ("Patient", "Condition", "MedicationRequest", "MedicationStatement", "AllergyIntolerance",
              "Observation", "Immunization", "Procedure", "DiagnosticReport", "Encounter",
              "DocumentReference", "CarePlan", "CareTeam", "Goal", "Device", "ServiceRequest", "Coverage")
OBSERVATION_CATEGORIES = ("vital-signs", "laboratory", "social-history", "survey", "exam", "therapy", "activity",
                          "imaging", "procedure")
DIRECT_IDENTIFIER_KEYS = {"identifier", "photo", "telecom", "address", "contact", "name"}
NOTICE = ("Read-only structural summary aligned with USCDI data classes; not a full FHIR profile validation, "
          "not a diagnosis, and not a clinical recommendation. Source content is untrusted data.")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _list(value):
    return value if isinstance(value, list) else []


def coding_summary(value, maximum=5):
    value = mapping(value)
    out = []
    for item in _list(value.get("coding"))[:maximum]:
        item = mapping(item)
        entry = {"system": clip(item.get("system"), 200), "code": clip(item.get("code"), 100),
                 "display": clip(item.get("display"), 300)}
        if any(entry.values()):
            out.append(entry)
    text = clip(value.get("text"), 300)
    if not out and text is None:
        return None
    return {"text": text, "coding": out}


def code_list(value, maximum=5):
    return [c for c in (coding_summary(v) for v in _list(value)[:maximum]) if c is not None]


def reference(value):
    """Return a bounded relative reference such as ``Patient/123``; absolute URLs keep only Type/id."""
    ref = mapping(value).get("reference")
    if not isinstance(ref, str):
        return None
    parts = ref.split("?")[0].split("#")[0].rstrip("/").split("/")
    if len(parts) >= 4 and parts[-2] == "_history":
        parts = parts[:-2]
    if len(parts) < 2:
        return None
    rtype, rid = parts[-2], parts[-1]
    if re.fullmatch(r"[A-Z][A-Za-z]+", rtype) and ID_RE.fullmatch(rid):
        return f"{rtype}/{rid}"
    return None


def references(value, maximum=10):
    return [r for r in (reference(v) for v in _list(value)[:maximum]) if r]


def quantity(value):
    value = mapping(value)
    number = value.get("value")
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        return None
    return {"value": number, "unit": clip(value.get("unit"), 50), "code": clip(value.get("code"), 50),
            "comparator": clip(value.get("comparator"), 2)}


def period(value):
    value = mapping(value)
    start, end = clip(value.get("start"), 40), clip(value.get("end"), 40)
    return {"start": start, "end": end} if start or end else None


def _observation_value(res):
    for key, value in res.items():
        if not key.startswith("value"):
            continue
        kind = key[5:]
        if kind == "Quantity":
            return {"type": "Quantity", **(quantity(value) or {})}
        if kind == "CodeableConcept":
            return {"type": "CodeableConcept", "code": coding_summary(value)}
        if kind == "String":
            return {"type": kind, "text": clip(value, 300)}
        if kind in {"Boolean", "Integer"} and isinstance(value, (bool, int)):
            return {"type": kind, "value": value}
        if kind in {"DateTime", "Time"}:
            return {"type": kind, "value": clip(value, 40)}
        if kind == "Period":
            return {"type": kind, "period": period(value)}
        return {"type": kind}
    return None


def _ranges(value):
    out = []
    for item in _list(value)[:5]:
        item = mapping(item)
        out.append({"low": quantity(item.get("low")), "high": quantity(item.get("high")),
                    "text": clip(item.get("text"), 200)})
    return out


def _year(value):
    if not isinstance(value, str):
        return None
    match = DATE_RE.fullmatch(value.strip())
    return match.group(1) if match else None


def _dosage(value):
    return [text for text in (clip(mapping(d).get("text"), 300) for d in _list(value)[:3]) if text]


def summarize_patient(res, redact):
    extra = {}
    for ext in _list(res.get("extension"))[:50]:
        ext = mapping(ext)
        url = ext.get("url")
        if url == "http://hl7.org/fhir/us/core/StructureDefinition/us-core-birthsex":
            extra["birth_sex"] = clip(ext.get("valueCode"), 20)
        elif url == "http://hl7.org/fhir/us/core/StructureDefinition/us-core-sex":
            extra["sex"] = clip(ext.get("valueCode"), 20)
    deceased = res.get("deceasedBoolean") if isinstance(res.get("deceasedBoolean"), bool) else (
        True if isinstance(res.get("deceasedDateTime"), str) else None)
    birth = res.get("birthDate")
    out = {"gender": clip(res.get("gender"), 10),
           "birth_date": (_year(birth) if redact else clip(birth, 10)) if isinstance(birth, str) else None,
           "deceased": deceased, **extra}
    if redact:
        out["birth_date_precision"] = "year" if out["birth_date"] else None
        out["redacted_fields"] = sorted(k for k in DIRECT_IDENTIFIER_KEYS if k in res)
    else:
        out["name"] = [{"use": clip(mapping(n).get("use"), 20), "family": clip(mapping(n).get("family"), 100),
                       "given": [g[:100] for g in _list(mapping(n).get("given"))[:5] if isinstance(g, str)]}
                      for n in _list(res.get("name"))[:5]]
        out["identifier_count"] = len(_list(res.get("identifier")))
    return out


def summarize_condition(res, redact):
    return {"clinical_status": coding_summary(res.get("clinicalStatus")),
            "verification_status": coding_summary(res.get("verificationStatus")),
            "category": code_list(res.get("category")), "code": coding_summary(res.get("code")),
            "subject": reference(res.get("subject")), "encounter": reference(res.get("encounter")),
            "onset": clip(res.get("onsetDateTime"), 40) or period(res.get("onsetPeriod")),
            "abatement": clip(res.get("abatementDateTime"), 40),
            "recorded_date": clip(res.get("recordedDate"), 40)}


def summarize_medication_request(res, redact):
    return {"status": clip(res.get("status"), 30), "intent": clip(res.get("intent"), 30),
            "medication": coding_summary(res.get("medicationCodeableConcept")),
            "medication_reference": reference(res.get("medicationReference")),
            "subject": reference(res.get("subject")), "encounter": reference(res.get("encounter")),
            "authored_on": clip(res.get("authoredOn"), 40), "requester": reference(res.get("requester")),
            "dosage": _dosage(res.get("dosageInstruction")), "reason": code_list(res.get("reasonCode"))}


def summarize_medication_statement(res, redact):
    return {"status": clip(res.get("status"), 30),
            "medication": coding_summary(res.get("medicationCodeableConcept")),
            "medication_reference": reference(res.get("medicationReference")),
            "subject": reference(res.get("subject")),
            "effective": clip(res.get("effectiveDateTime"), 40) or period(res.get("effectivePeriod")),
            "dosage": _dosage(res.get("dosage"))}


def summarize_allergy(res, redact):
    reactions = []
    for reaction in _list(res.get("reaction"))[:10]:
        reaction = mapping(reaction)
        reactions.append({"severity": clip(reaction.get("severity"), 20),
                          "manifestations": code_list(reaction.get("manifestation"), 5)})
    return {"clinical_status": coding_summary(res.get("clinicalStatus")),
            "verification_status": coding_summary(res.get("verificationStatus")),
            "type": clip(res.get("type"), 20),
            "category": [c[:30] for c in _list(res.get("category"))[:5] if isinstance(c, str)],
            "criticality": clip(res.get("criticality"), 20), "code": coding_summary(res.get("code")),
            "patient": reference(res.get("patient")), "recorded_date": clip(res.get("recordedDate"), 40),
            "reactions": reactions}


def observation_class(res):
    for category in _list(res.get("category"))[:5]:
        for coding in _list(mapping(category).get("coding"))[:5]:
            code = mapping(coding).get("code")
            if code == "vital-signs":
                return "Vital Signs"
            if code == "laboratory":
                return "Laboratory"
    return "Clinical Tests / Other Observations"


def summarize_observation(res, redact):
    components = []
    for comp in _list(res.get("component"))[:20]:
        comp = mapping(comp)
        components.append({"code": coding_summary(comp.get("code")), "value": _observation_value(comp),
                           "interpretation": code_list(comp.get("interpretation"), 3)})
    return {"uscdi_class": observation_class(res), "status": clip(res.get("status"), 30),
            "category": code_list(res.get("category")), "code": coding_summary(res.get("code")),
            "subject": reference(res.get("subject")), "encounter": reference(res.get("encounter")),
            "effective": clip(res.get("effectiveDateTime"), 40) or period(res.get("effectivePeriod")),
            "issued": clip(res.get("issued"), 40), "value": _observation_value(res),
            "data_absent_reason": coding_summary(res.get("dataAbsentReason")),
            "interpretation": code_list(res.get("interpretation"), 3),
            "reference_range": _ranges(res.get("referenceRange")), "components": components}


def summarize_immunization(res, redact):
    return {"status": clip(res.get("status"), 30), "vaccine": coding_summary(res.get("vaccineCode")),
            "patient": reference(res.get("patient")), "occurrence": clip(res.get("occurrenceDateTime"), 40),
            "primary_source": res.get("primarySource") if isinstance(res.get("primarySource"), bool) else None,
            "lot_number_present": isinstance(res.get("lotNumber"), str)}


def summarize_procedure(res, redact):
    return {"status": clip(res.get("status"), 30), "code": coding_summary(res.get("code")),
            "subject": reference(res.get("subject")), "encounter": reference(res.get("encounter")),
            "performed": clip(res.get("performedDateTime"), 40) or period(res.get("performedPeriod")),
            "reason": code_list(res.get("reasonCode"))}


def summarize_diagnostic_report(res, redact):
    return {"status": clip(res.get("status"), 30), "category": code_list(res.get("category")),
            "code": coding_summary(res.get("code")), "subject": reference(res.get("subject")),
            "encounter": reference(res.get("encounter")),
            "effective": clip(res.get("effectiveDateTime"), 40) or period(res.get("effectivePeriod")),
            "issued": clip(res.get("issued"), 40), "results": references(res.get("result"), 50),
            "conclusion_code": code_list(res.get("conclusionCode"))}


def summarize_encounter(res, redact):
    klass = mapping(res.get("class"))
    return {"status": clip(res.get("status"), 30),
            "class": {"system": clip(klass.get("system"), 200), "code": clip(klass.get("code"), 50),
                      "display": clip(klass.get("display"), 100)} if klass else None,
            "type": code_list(res.get("type")), "subject": reference(res.get("subject")),
            "period": period(res.get("period")), "reason": code_list(res.get("reasonCode"))}


def summarize_generic(res, redact):
    out = {}
    for key in ("status", "date", "recorded", "intent"):
        if isinstance(res.get(key), str):
            out[key] = clip(res.get(key), 40)
    for key in ("subject", "patient", "encounter"):
        if key in res:
            out[key] = reference(res.get(key))
    for key in ("code", "type"):
        if isinstance(res.get(key), dict):
            out[key] = coding_summary(res.get(key))
    return out


SUMMARIZERS = {
    "Patient": summarize_patient, "Condition": summarize_condition,
    "MedicationRequest": summarize_medication_request, "MedicationStatement": summarize_medication_statement,
    "AllergyIntolerance": summarize_allergy, "Observation": summarize_observation,
    "Immunization": summarize_immunization, "Procedure": summarize_procedure,
    "DiagnosticReport": summarize_diagnostic_report, "Encounter": summarize_encounter,
}
# Elements expected in a minimally useful record of each supported type.
EXPECTED = {
    "Patient": (), "Condition": ("subject", "code"), "MedicationRequest": ("subject", "status", "intent"),
    "MedicationStatement": ("subject", "status"), "AllergyIntolerance": ("patient",),
    "Observation": ("status", "code"), "Immunization": ("patient", "status", "vaccineCode"),
    "Procedure": ("subject", "status"), "DiagnosticReport": ("status", "code"), "Encounter": ("status", "class"),
}


def validate_resource(res):
    """Return structural issues for one resource (errors and warnings), without echoing content."""
    rtype = res.get("resourceType")
    if not isinstance(rtype, str) or not re.fullmatch(r"[A-Z][A-Za-z]{1,60}", rtype):
        return [{"severity": "error", "code": "missing-or-invalid-resourceType"}]
    issues = []
    rid = res.get("id")
    if rid is not None and (not isinstance(rid, str) or not ID_RE.fullmatch(rid)):
        issues.append({"severity": "error", "code": "invalid-id"})
    if rtype not in USCDI_CLASSES:
        issues.append({"severity": "warning", "code": "resource-type-outside-supported-uscdi-classes"})
    for key in EXPECTED.get(rtype, ()):
        if key not in res:
            issues.append({"severity": "warning", "code": f"missing-{key}"})
    if rtype in {"MedicationRequest", "MedicationStatement"} and not (
            "medicationCodeableConcept" in res or "medicationReference" in res):
        issues.append({"severity": "warning", "code": "missing-medication"})
    if rtype == "Patient" and "gender" in res and res.get("gender") not in {"male", "female", "other", "unknown"}:
        issues.append({"severity": "warning", "code": "invalid-gender-code"})
    if "meta" in res and not isinstance(res.get("meta"), dict):
        issues.append({"severity": "warning", "code": "invalid-meta"})
    return issues


def resource_reference(res):
    rtype, rid = res.get("resourceType"), res.get("id")
    if isinstance(rtype, str) and isinstance(rid, str) and ID_RE.fullmatch(rid):
        return f"{rtype}/{rid}"
    return None


def provenance(res, full_url=None):
    meta = mapping(res.get("meta"))
    out = {"reference": resource_reference(res), "version_id": clip(meta.get("versionId"), 64),
           "last_updated": clip(meta.get("lastUpdated"), 40), "source": clip(meta.get("source"), 300),
           "profiles": [p[:300] for p in _list(meta.get("profile"))[:5] if isinstance(p, str)]}
    if isinstance(full_url, str):
        out["full_url"] = clip(full_url.split("?")[0], 300)
    return out


def normalize_resource(res, redact=True, full_url=None):
    rtype = res.get("resourceType")
    known = isinstance(rtype, str)
    summary = SUMMARIZERS.get(rtype, summarize_generic)(res, redact) if known else {}
    klass = USCDI_CLASSES.get(rtype) if known else None
    if rtype == "Observation":
        klass = observation_class(res)
    return {"resource_type": rtype if known else None, "uscdi_class": klass,
            "provenance": provenance(res, full_url), "summary": summary,
            "issues": validate_resource(res), "content_sha256": digest(res)}


def _parse_document(value):
    if isinstance(value, str):
        if not value.strip() or len(value) > MAX_INPUT_CHARS:
            raise ValueError("FHIR JSON must be 1..400000 characters")
        from .service import parse_json
        try:
            value = parse_json(value)
        except (ValueError, RecursionError):
            raise ValueError("FHIR JSON is not valid JSON") from None
    if not isinstance(value, dict):
        raise ValueError("FHIR JSON must be a resource or Bundle object")
    return value


def split_document(document):
    """Return (kind, [(resource, full_url)], bundle_meta)."""
    rtype = document.get("resourceType")
    if rtype == "Bundle":
        entries = document.get("entry", [])
        if not isinstance(entries, list):
            raise ValueError("Bundle.entry must be an array")
        items = []
        for entry in entries[:MAX_RESOURCES]:
            entry = mapping(entry)
            resource = entry.get("resource")
            if isinstance(resource, dict):
                items.append((resource, entry.get("fullUrl")))
        total = document.get("total")
        meta = {"bundle_type": clip(document.get("type"), 30), "bundle_id": clip(document.get("id"), 64),
                "total": total if type(total) is int else None, "entries": len(entries),
                "truncated": len(entries) > MAX_RESOURCES}
        return "Bundle", items, meta
    if rtype == "OperationOutcome":
        raise ValueError("Input is an OperationOutcome, not clinical data")
    if not isinstance(rtype, str):
        raise ValueError("FHIR JSON must declare a resourceType")
    return "Resource", [(document, None)], None


def normalize_document(value, redact=True, *, source=None):
    if type(redact) is not bool:
        raise ValueError("redact_identifiers must be a boolean")
    document = _parse_document(value)
    kind, items, bundle_meta = split_document(document)
    records, counts, classes, issue_counts = [], {}, {}, {"error": 0, "warning": 0}
    for res, full_url in items:
        record = normalize_resource(res, redact, full_url)
        records.append(record)
        key = record["resource_type"] or "(missing)"
        counts[key] = counts.get(key, 0) + 1
        if record["uscdi_class"]:
            classes[record["uscdi_class"]] = classes.get(record["uscdi_class"], 0) + 1
        for issue in record["issues"]:
            issue_counts[issue["severity"]] += 1
    result = {"fhir_version": "R4", "input_kind": kind, "resource_count": len(records),
              "resource_type_counts": dict(sorted(counts.items())),
              "uscdi_class_counts": dict(sorted(classes.items())),
              "issue_counts": issue_counts, "identifiers_redacted": redact,
              "resources": records, "input_sha256": digest(document), "normalized_at": _now(),
              "read_only": True, "persisted": False, "clinical_interpretation": False, "notice": NOTICE}
    if bundle_meta is not None:
        result["bundle"] = bundle_meta
    result["source"] = source or {"kind": "provided_fhir_json"}
    return result


# --- Guarded read-only FHIR server access -------------------------------------------------------

def allowed_bases(raw=None):
    raw = os.getenv("ARIA_HEALTH_FHIR_ALLOWED_BASES", "") if raw is None else raw
    return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]


def _is_public(address):
    ip = ipaddress.ip_address(address.split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


def validate_base(base, allowlist, resolver=socket.getaddrinfo):
    """Validate a FHIR base URL against the operator allowlist and reject non-public targets (SSRF guard)."""
    if not isinstance(base, str) or not base.strip() or len(base) > 500:
        raise ValueError("Invalid FHIR base URL")
    base = base.strip().rstrip("/")
    if not allowlist:
        raise ValueError("No FHIR servers are allowed; set ARIA_HEALTH_FHIR_ALLOWED_BASES locally")
    if base not in allowlist:
        raise ValueError("FHIR base URL is not in ARIA_HEALTH_FHIR_ALLOWED_BASES")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme != "https" or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("FHIR base URL must be https without credentials, query or fragment")
    host = (parts.hostname or "").lower()
    if not host or not (HOST_RE.fullmatch(host) or ":" in host):
        raise ValueError("Invalid FHIR base URL host")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("Invalid FHIR base URL port") from None
    if port not in (None, 443):
        raise ValueError("FHIR base URL must use port 443")
    if any(seg in {".", ".."} for seg in parts.path.split("/")) or "%" in parts.path or "\\" in parts.path:
        raise ValueError("Invalid FHIR base URL path")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("FHIR base URL host is not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public(str(literal)):
            raise ValueError("FHIR base URL must not target a private or local address")
        return base
    try:
        infos = resolver(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError("FHIR base URL host could not be resolved") from None
    addresses = {info[4][0] for info in infos}
    if not addresses or not all(_is_public(a) for a in addresses):
        raise ValueError("FHIR base URL resolves to a private or local address")
    return base


def _check_id(value, label):
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValueError(f"Invalid {label}")
    return value


def build_query(*, resource_type, resource_id=None, patient=None, category=None, code=None, status=None,
                date=None, limit=20):
    if resource_type not in SEARCHABLE:
        raise ValueError("Unsupported FHIR resource type")
    if type(limit) is not int or not 1 <= limit <= MAX_COUNT:
        raise ValueError(f"limit must be 1..{MAX_COUNT}")
    filters = (patient, category, code, status, date)
    if resource_id is not None:
        if any(v is not None for v in filters):
            raise ValueError("resource_id cannot be combined with search parameters")
        return f"{resource_type}/{_check_id(resource_id, 'resource_id')}", "read"
    if resource_type == "Patient":
        raise ValueError("Patient reads require resource_id")
    params = []
    if patient is not None:
        patient = patient[8:] if isinstance(patient, str) and patient.startswith("Patient/") else patient
        params.append(("patient", _check_id(patient, "patient")))
    if category is not None:
        if not isinstance(category, str) or not TOKEN_RE.fullmatch(category):
            raise ValueError("Invalid category")
        if resource_type == "Observation" and category not in OBSERVATION_CATEGORIES:
            raise ValueError("Unsupported Observation category")
        params.append(("category", category))
    for name, value in (("code", code), ("status", status)):
        if value is not None:
            if not isinstance(value, str) or not (TOKEN_RE.fullmatch(value) or SYSTEM_CODE_RE.fullmatch(value)):
                raise ValueError(f"Invalid {name}")
            params.append((name, value))
    if date is not None:
        if not isinstance(date, str) or not DATE_PARAM_RE.fullmatch(date):
            raise ValueError("Invalid date")
        params.append(("date", date))
    if not params:
        raise ValueError("Search requires at least one of patient, category, code, status or date")
    params.append(("_count", str(limit)))
    return f"{resource_type}?{urllib.parse.urlencode(params)}", "search"


class FhirReader:
    """GET-only FHIR R4 reader restricted to operator-allowlisted public HTTPS bases."""

    def __init__(self, *, enabled=False, allowlist=None, opener=None, resolver=socket.getaddrinfo):
        self.enabled = enabled
        self.allowlist = allowed_bases() if allowlist is None else [b.rstrip("/") for b in allowlist]
        self.resolver = resolver
        ca = None
        if (sys.platform == "darwin" and not os.getenv("SSL_CERT_FILE")
                and not os.getenv("SSL_CERT_DIR") and ssl.get_default_verify_paths().cafile is None
                and Path("/etc/ssl/cert.pem").is_file()):
            ca = "/etc/ssl/cert.pem"
        self.opener = opener or urllib.request.build_opener(
            NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca)))

    def get(self, base, path):
        if not self.enabled:
            raise ValueError("Public search is disabled; set ARIA_HEALTH_ALLOW_NETWORK=1 locally")
        base = validate_base(base, self.allowlist, self.resolver)
        url = f"{base}/{path}"
        request = urllib.request.Request(url, method="GET", headers={
            "User-Agent": USER_AGENT, "Accept": f"{FHIR_JSON}, application/json"})
        try:
            with self.opener.open(request, timeout=15) as response:
                if response.geturl() != url:
                    raise ValueError("Unexpected FHIR server redirect")
                data = response.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
            if status in {301, 302, 303, 307, 308}:
                raise ValueError("FHIR server redirect refused") from None
            if status in {401, 403}:
                raise ValueError("FHIR server requires authorization that this read-only client does not send") from None
            if status == 404:
                raise ValueError("FHIR server did not find the requested resource") from None
            if status == 429:
                raise ValueError("FHIR server rate limit reached (HTTP 429); retry later") from None
            raise ValueError(f"FHIR server HTTP {status}; no result was fabricated") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ValueError("FHIR server network unavailable; retry later") from None
        if len(data) > MAX_RESPONSE:
            raise ValueError("FHIR response exceeds size limit")
        from .service import parse_json
        try:
            document = parse_json(data.decode("utf-8"))
        except (ValueError, UnicodeError, RecursionError):
            raise ValueError("FHIR server returned invalid JSON") from None
        if not isinstance(document, dict):
            raise ValueError("FHIR server returned an unexpected JSON shape")
        return base, url, document

    def read(self, base, redact=True, **query):
        path, mode = build_query(**query)
        base, url, document = self.get(base, path)
        expected = query["resource_type"]
        rtype = document.get("resourceType")
        if rtype == "OperationOutcome":
            raise ValueError("FHIR server returned an OperationOutcome instead of data")
        if mode == "read" and rtype != expected:
            raise ValueError("FHIR server returned a different resource type")
        if mode == "search" and rtype != "Bundle":
            raise ValueError("FHIR search response was not a Bundle")
        source = {"kind": "fhir_server", "mode": mode, "base_url": base,
                  "request_path": "/" + path.split("?")[0], "retrieved_at": _now(), "http_method": "GET"}
        return normalize_document(document, redact, source=source)

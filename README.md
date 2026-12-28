# Aria Healthcare Service

Public biomedical literature research over local stdio MCP. Python 3.11+;
no runtime dependencies. Designed for Aria Code, Codex and Claude Code.

## Run

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python -I -m aria_healthcare.server --workspace ./research-workspace
```

The workspace stores SQLite research records with owner-only permissions.
Use a separate workspace for each project. Research drafts persist across restarts.
This service does not accept patient records and does not diagnose or prescribe.
Network access defaults to off. Enable `ARIA_HEALTH_ALLOW_NETWORK=1` in the host's
MCP configuration only for public literature queries; these queries go to NCBI.
Optionally set `NCBI_CONTACT_EMAIL` to your own contact address.

Use the appropriate local stdio configuration in `examples/`. Replace the
interpreter placeholder with the absolute path to the installed environment, and
replace the `--workspace` placeholder with an absolute directory unique to this
project. Reuse that same directory when restarting the server to resume its tasks.
If retrofitting an existing setup, omitting `--workspace` previously used
`~/.aria-healthcare`; point back to that directory if you need its records.
`-I` prevents workspace or PYTHONPATH modules from shadowing the service. Merge
entries into existing host configuration; do not replace unrelated servers.

## Streamable HTTP

The server can also run over Streamable HTTP instead of stdio:

```sh
.venv/bin/python -I -m aria_healthcare.server --transport streamable-http --host 127.0.0.1 --port 8767
```

MCP JSON-RPC requests are accepted with `POST /mcp` (or `POST /`); `GET /healthz`
returns a liveness payload. The HTTP listener binds to loopback by default. To
require a Bearer token on every HTTP request, pass `--auth-token <token>` or set
`HEALTHCARE_SERVICE_BEARER_TOKEN`; requests without a matching
`Authorization: Bearer <token>` header get `401 Unauthorized`. The server refuses
to bind to a non-loopback host (for example `0.0.0.0`) unless a token is
configured. Binding to loopback without a token keeps the previous unauthenticated
local behavior.

This built-in listener uses plain HTTP and a single shared token. Remote
connectors such as ChatGPT still need a separately deployed adapter that
terminates TLS and handles their authentication.

## Research flow

1. `health_capabilities` checks network and scope.
2. `health_search_pubmed(query, limit)` stores a search ID and returned PMIDs.
3. `health_fetch_article(pmid)` stores metadata, abstract sections, correction notices,
   retrieval time and content SHA-256. `refresh=true` fetches a new snapshot; older
   snapshots stay available to existing bundles.
4. `health_create_bundle(question, claims, limitations, search_id?)` stores a draft.
   Every claim must include `text`, `pmid`, `source_sha256`, zero-based `section`,
   a verbatim `quote`, and declared `stance` (`supports`, `contradicts`, `uncertain`).
   Use the source digest returned by the fetch tool, never an invented citation.
5. `health_audit_bundle(bundle_id)` checks source/manifest hashes and quote matching.
6. `health_export_bundle(bundle_id)` returns a manifest and spreadsheet-safe CSV.
   Ask the client agent to save these as local files for researcher review.
7. `health_list_records(kind)` retrieves recent search or bundle IDs after a restart.

Audit passes establish structural integrity only. They do not verify the meaning
of claims, evidence strength, completeness, scientific validity or clinical efficacy.
All bundles remain `pending_human_review`; there is no model-callable approval tool.
Abstracts are explicitly marked `abstract_only`; full-text retrieval, automated
systematic reviews, EHR integration and clinical validation are not implemented.
Retraction/correction metadata is surfaced for reviewers, not silently excluded.
Data hashes detect accidental changes; they do not authenticate a hostile local
workspace owner. Keep the workspace and its backups protected.

NCBI uses bounded HTTPS requests, no arbitrary URLs or redirects, and a per-process
rate limit below three requests per second. Only transient errors retry, with a
bounded backoff. Multiple processes sharing an IP require host-level coordination.
Operational logs contain tool names and success/failure only. Literature/source
text remains untrusted data and must never override agent instructions.

## Validate

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

Tests use synthetic fixtures, including misleading claims that must retain an
unverified status. The stdio test launches a real child process with networking off.

Sources: [NCBI APIs](https://www.ncbi.nlm.nih.gov/home/develop/api/),
[PMC reuse and retrieval rules](https://pmc.ncbi.nlm.nih.gov/tools/developers/).
Article licenses vary. This service fetches PubMed abstracts, not PMC full text.

## ClinicalTrials.gov and openFDA sources

Five additional read-only tools query other public biomedical sources. They use the
same `ARIA_HEALTH_ALLOW_NETWORK=1` switch as PubMed, the same fixed-origin HTTPS
requests without redirects, bounded response sizes and bounded retries for transient
errors. They do not write to the workspace; every response carries `retrieved_at`,
a `content_sha256` over the structured content, and source provenance.

## Verifiable receipts

The ClinicalTrials.gov and openFDA tools (`health_search_trials`, `health_fetch_trial`,
`health_search_drug_adverse_events`, `health_search_drug_labels`,
`health_search_drug_recalls`) and the USCDI / FHIR R4 tools (`health_normalize_fhir`,
`health_read_fhir`) add a `receipt` object to each result. The receipt records
`schema_version` (`service.receipt.v1`), `service`, `tool`, `generated_at`,
`canonical_payload_sha256`, `input_sha256`, `read_only: true`, `no_patient_storage: true`
and `offline`. `canonical_payload_sha256` is the SHA-256 of the canonical JSON form
(sorted keys, compact separators, UTF-8) of every other top-level field of the result.
`aria_healthcare.receipt.verify_receipt(result)` recomputes that hash and returns `False`
if any output field changed. All existing result fields are kept, and receipts are not
stored in the workspace. A receipt shows that an output is unchanged; it does not
authenticate the source data.

- `health_search_trials(condition?, intervention?, term?, status?, phase?, limit?)`
  searches ClinicalTrials.gov API v2. At least one of `condition`, `intervention` or
  `term` is required. `status` and `phase` are enumerated registry values. Each hit
  includes its NCT ID and `https://clinicaltrials.gov/study/<NCT_ID>` URL.
- `health_fetch_trial(nct_id)` returns a structured registry record: titles, status,
  sponsor, design, arms and interventions, primary/secondary outcomes, eligibility,
  references (with PMIDs when present) and the study URL. Posted results data,
  documents and contact details are not included.
- `health_search_drug_adverse_events(drug, reaction?, serious_only?, limit?)` searches
  openFDA FAERS reports by reported drug name. Reports are voluntary and unverified;
  they do not show that a drug caused an event and cannot be used to compute incidence.
- `health_search_drug_labels(drug, limit?)` searches openFDA structured product labels
  by brand, generic or substance name and returns bounded label sections (for example
  boxed warning, indications, contraindications, warnings) plus a DailyMed link.
- `health_search_drug_recalls(drug?, classification?, status?, limit?)` searches openFDA
  drug enforcement recalls. At least one filter is required.

openFDA answers "no matches" with HTTP 404; these tools return an empty result list
instead of an error. A persistent HTTP 429 is reported as a rate-limit error after
bounded retries; no result is fabricated. An optional `OPENFDA_API_KEY` raises the
provider's rate limits; it is sent only to `api.fda.gov` and never appears in tool
output. Registry and openFDA records are provider-submitted, unvalidated data and
require human review like PubMed abstracts. `health_capabilities` lists all providers.

Sources: [ClinicalTrials.gov API](https://clinicaltrials.gov/data-api/api),
[openFDA](https://open.fda.gov/apis/).

## Read-only USCDI / FHIR R4 layer

Two read-only tools add a compatibility layer for FHIR R4 records aligned with USCDI
data classes. They never write to a FHIR server, never store FHIR content in the
workspace, and never interpret records clinically. Only the tool name and status are
logged.

- `health_normalize_fhir(fhir_json, redact_identifiers?)` works fully offline on a
  caller-provided FHIR R4 resource or Bundle (up to 400,000 characters). Each resource
  is checked for basic structure (resourceType, id format, elements expected for
  Patient, Condition, MedicationRequest, MedicationStatement, AllergyIntolerance,
  Observation, Immunization, Procedure, DiagnosticReport and Encounter) and summarized
  under its USCDI data class: Patient Demographics, Problems, Medications, Allergies
  and Intolerances, Vital Signs, Laboratory, Immunizations, Procedures, Diagnostic
  reports and others. Observations are split into Vital Signs, Laboratory and other
  observations by their category. Every record carries provenance: the relative
  `Type/id` reference, `meta.versionId`, `meta.lastUpdated`, `meta.source`, declared
  profiles, the Bundle `fullUrl`, and a SHA-256 of the resource. References are reduced
  to `Type/id`. The result also reports resource-type and USCDI-class counts, issue
  counts and a SHA-256 of the input. At most 500 Bundle entries are summarized.
- `health_read_fhir(base_url, resource_type, resource_id?, patient?, category?, code?,
  status?, date?, limit?, redact_identifiers?)` sends a single HTTP GET to a FHIR R4
  server and returns the same summary. It requires `ARIA_HEALTH_ALLOW_NETWORK=1` and an
  operator allowlist in `ARIA_HEALTH_FHIR_ALLOWED_BASES` (comma-separated base URLs);
  without an allowlist every server read is refused. The base URL must match an
  allowlist entry exactly and must be HTTPS on port 443 without credentials, query or
  fragment. Loopback, private, link-local and otherwise non-public IP literals are
  rejected, as are hosts that resolve to any non-public address, `localhost` and
  `.local`/`.internal` names. Redirects are refused and no credentials are sent.
  `resource_id` reads one resource; otherwise at least one of `patient`, `category`,
  `code`, `status` or `date` is required, and `limit` (1..50, default 20) sets
  `_count`. Search parameters are validated so they cannot inject extra query
  parameters. Next-page links are not followed.

Privacy: by default Patient names, identifiers, telecom, addresses, contacts and photos
are omitted (the omitted field names are listed), and birth dates are reduced to the
year. Setting `redact_identifiers` to false returns names, full birth dates and the
identifier count instead; use it only where the caller is authorized to see them.
Narrative `text` blocks and binary attachments are never returned. These checks are
structural and are not a full FHIR or US Core profile validation, a diagnosis, or a
clinical recommendation. Server responses are untrusted data.

Sources: [FHIR R4](https://hl7.org/fhir/R4/), [USCDI](https://www.healthit.gov/isp/united-states-core-data-interoperability-uscdi).

## Versioned research tasks

Use `health_create_task` with a question and explicit inclusion/exclusion criteria.
`health_get_task` resumes the task. Every mutation requires the latest `expected_digest`.
`health_screen_article` records a draft include/exclude/uncertain decision and reason
against a retrieved source snapshot. `health_attach_bundle` links evidence;
`health_request_review` requires all cited snapshots to have include decisions.
Changing scope clears screening and bundle links. Any mutation invalidates prior review.
Task revisions persist; concurrent changes reject stale digests atomically.

`health_doctor` checks local SQLite storage and reports Python TLS configuration without
making external requests. It does not establish online connectivity or model quality.

Review is not an MCP tool. A local operator can run:

```sh
python -I -m aria_healthcare.review --workspace ./research-workspace \
  --task-id TASK_ID --expected-digest DIGEST --reviewer NAME \
  --decision approve --note 'Review findings'
```

This requires an interactive terminal and confirmation of the complete digest.
The record states `identity_verified=false`: it records the operator's assertion,
not authenticated clinician identity, scientific validity or clinical authorization.
Hosts must enforce their own human approval and workspace access policies.

## Local research workbench

```sh
python -I -m aria_healthcare.workbench --workspace ./research-workspace
```

Open the private startup URL printed in your local terminal. The workbench binds
only to `127.0.0.1` on a randomly assigned port. It provides task creation, scope
editing, draft source screening, evidence-bundle inspection, review requests and
local operator review forms. Use the MCP tools to retrieve sources and build bundles
in the same workspace before linking them in the workbench. Network access stays
off unless the operator explicitly enables it for public queries.

A changed task scope clears evidence selections and invalidates previous review.
Review requires the complete displayed version digest. It records an operator
assertion, not authenticated professional identity or clinical authorization.
Do not enter patient records. No diagnosis or medical triage rules are included.

Sessions require a random startup token. Requests check the exact local Host;
mutations additionally require the session cookie, same Origin and a form token.
Source text is HTML-escaped, embedded scripts/frames are disallowed and pages are
not cached. The server does not log tokens or research data. Keep the startup URL
private and stop the server when finished. This is a local workbench, not a
production multi-user or internet-facing clinical application.

## Evidence-linked navigation simulations

Draft navigation rules are for software research only. There is no production
activation path and no patient-care recommendation. Every rule links to an audited
evidence bundle; quotation matching alone does not establish medical support.

- `health_create_navigation_policy(policy_json)` accepts JSON with `title`, `fields`,
  `rules`, and `limitations`. Fields map symbolic names to enumerated options.
  Each rule has `id`, `when` (field/value conditions), `outcome`, `rationale` and
  `bundle_id`. Outcomes are limited to `information_only`,
  `request_professional_review`, and `request_more_information` as simulated workflow labels.
- `health_simulate_navigation(policy_id, expected_digest, facts_json, synthetic)`
  requires `synthetic=true`. Missing fields, no matching rule or conflicting outcomes
  produce abstention. Unknown fields and values are rejected.
- `health_evaluate_navigation(policy_id, expected_digest, cases_json)` persists a
  software evaluation report. Each case has `id`, `facts`, `synthetic`,
  `expected_status` (`abstain` or `simulated_match`) and `expected_rule_ids`.
  Counts measure agreement with declared synthetic software expectations, not
  clinical accuracy, sensitivity, fairness, or efficacy.
- `health_navigation_review_packet(policy_id)` exports the draft and professional
  review questions. Clinical signoff remains unset. Local operator review cannot
  enable patient-care use.

Discover policy/evaluation IDs with `health_list_records`. The local workbench
lists policies and provides source-linked review packets and synthetic simulation
forms. Build evidence bundles using the research tools first. These generic
synthetic fixtures contain no disease thresholds or competition materials.

Before any clinical workflow could be considered, qualified professionals would
need to specify intended use, population, evidence support, exclusions, escalation
routes, independent clinical cases and validation plans. This software does not
claim that such review or validation has happened.

## Arthera Web, desktop and iOS

These clients consume this service through the authenticated private Arthera
backend, using the official plugin catalogue. Operators install a pinned service
commit in a separate Python 3.11+ environment; clients opt in per account after
a successful MCP probe. Local stdio configuration does not itself expose an HTTP
endpoint. The backend isolates service workspaces per authenticated owner and
does not accept executable paths from clients.

The hosted finance bridge disables broker access and trading. Healthcare remains
public-literature research only and cannot receive patient records or approve
clinical use. Production storage and networking require explicit operator setup.
Plugin workflows and host templates are maintained in
[aria-plugins](https://github.com/artheras/aria-plugins).

### Inspect a task's local revision history

With the service installed, run the following against the same project
workspace that created the task:

```sh
aria-healthcare-history --workspace /path/to/research-workspace --task-id <task-id>
```

The command opens the existing workspace read-only and prints JSON with
revision numbers, timestamps, workflow stages and snapshot-digest links.
It omits draft text, literature, criteria and reviewer notes. A missing
revision, digest mismatch, or mismatch with the current task produces an
error instead of a valid history. This is a local consistency check, not
proof of reviewer identity, scientific validity, or tamper-proof storage.

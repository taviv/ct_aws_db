# ClinicalTrials.gov Pipeline — all phases, S3 Parquet + DuckDB

Weekly pipeline that pulls clinical trials from the
[ClinicalTrials.gov v2 API](https://clinicaltrials.gov/data-api/api), stores them as Parquet on
S3, and serves three dashboards. No database, no VPC, nothing running between runs.

Which studies are loaded is set by two stack parameters. By default that is every phased
study (Early Phase 1 → Phase 4, ~224k). `QueryTerm=AREA[Phase]PHASE1 StartYear=2016` limits it
to Phase 1 (including Phase 1/2) studies starting in 2016 or later (~35k).

On top of the raw data, each study's conditions get ICD-10-CM codes (see [Condition codes](#condition-codes)):
deterministic MeSH/text mappings first, then an optional LLM tier that reads the protocol text. The three
dashboards are described under [Dashboards](#dashboards).

## Architecture

Three processes write data: the weekly pipeline (Step Functions), the monthly Reference function, and
LLM coding runs started by hand from CloudShell. All state is in two S3 buckets: `data` (private:
raw, staging, curated snapshots, reference tables, caches) and `site` (dashboards and their JSON).

```
EventBridge (weekly) ──► Step Functions
                          │
                          ├─ StartRun / FetchPage* / FinalizeFetch   (FetchFunction)
                          │     only studies updated since last run, only needed fields
                          │     → s3://data/raw/<run_id>/page_NNNN.ndjson
                          │
                          ├─ Map: TransformPage (×10 in parallel)    (TransformFunction, DuckDB)
                          │     → s3://data/staging/<run_id>/<table>/page_NNNN.parquet
                          │
                          └─ BuildSnapshot                           (BuildFunction, DuckDB)
                                current snapshot − changed studies + staged rows
                                + study_condition_codes from reference/CURRENT.json (if built)
                                → s3://data/curated/<run_id>/<table>/data.parquet
                                → s3://data/curated/CURRENT.json      (atomic pointer)
                                → s3://site/data/overview.json        (dashboard data, per phase group)
                                → Glue tables (Athena)                 → state/watermark.json

EventBridge (monthly) or `make reference` ──► ReferenceFunction (DuckDB)
      ICD-10-CM (CMS) + MONDO + Wikidata + curated CSVs (src/ct_pipeline/data/)
      [+ UMLS, key in Secrets Manager]  + reference/llm_cache.json (verified LLM answers)
      → s3://data/reference/<version>/<table>/data.parquet + reference/CURRENT.json
      → recode: same studies, new study_condition_codes (run id <timestamp>-recode),
        overview.json and Glue tables republished; no refetch

CloudShell: `make llm-code` ──► Amazon Bedrock (Claude Haiku 4.5)
      study_text of the current snapshot → s3://data/reference/llm_cache.json
      (published as via='llm' by the next ReferenceFunction run)

CloudFront ──► /*.html, /data/*  → S3 site bucket (private, OAC)
           └─► /api/query?...    → QueryFunction URL (IAM auth, only CloudFront can call it)
                                    DuckDB over the CURRENT snapshot, cached 15 min
```

Every published snapshot is immutable; `curated/CURRENT.json` is the only thing a run swaps, so readers
(Query function, Athena via Glue, `overview.json`) always see one complete snapshot. Reference data is
versioned the same way (`reference/CURRENT.json`), and each snapshot records the `ref_version` it was coded with.

## Why this design

| | Before (Aurora) | Now (S3 Parquet) |
|---|---|---|
| Always-on cost | Aurora Serverless v2 + VPC | none (S3 storage, a few Lambda minutes/week) |
| Weekly run | refetch + reload every study | only studies with `LastUpdatePostDate` ≥ last run − 1 day |
| API payload | full JSON | `fields=protocolSection,derivedSection,hasResults` (~50% smaller) |
| Phase 2/3 scale | multi-row `INSERT` exceeds PostgreSQL's 65,535 parameter limit | no inserts; columnar files |
| Overview dashboard | 11 SQL queries per page view | one static JSON per run |
| Ad-hoc SQL | psql into the VPC | Athena (`clinical_trials` database) or DuckDB locally |
| Deployment | ~25 manual CLI steps, hardcoded ARNs | `make deploy` (SAM) |
| Rollback | — | keep last N snapshots; repoint `CURRENT.json` |

## Repository layout

```
src/ct_pipeline/      one package; handlers.py has the Fetch, Transform, Build and Reference handlers
  config.py           settings from env vars
  storage.py          S3 / local-directory store (local runs and tests need no AWS)
  fetch.py            API client: start / fetch_page / finalize
  transform.py        DuckDB SQL: NDJSON page → one Parquet file per table
  build.py            merge into new snapshot, overview JSON, watermark, pruning
  queries.py          dashboard SQL shared by build and query API
  query_api.py        Query function (Function URL) handler
  reference.py        reference data: ICD-10-CM, MeSH crosswalks, curated CSVs, LLM codes
  umls.py             optional UMLS lookups (cached, rate limited)
  data/               curated mesh_overrides.csv and condition_text_rules.csv
  glue.py             registers the snapshot in the Glue catalog
  db.py               DuckDB connections that spill only under CT_WORK_DIR
  verify.py           data integrity checks behind `make verify`
  llm.py              LLM condition coding (Bedrock) for studies without an exact code
  registries.py       deterministic EU (CTIS/EudraCT), Health Canada, FDA, EMA & NOC linkers
  drug_names.py       UNII + NCI Thesaurus drug-name resolver and regional product matcher
  treatments.py       treatment modality & target classification
  publications.py     PubMed primary results-paper extraction
  registry_agent.py   bounded Bedrock Converse tool-use verifier + deterministic guardrails
  registry_pipeline.py  Phase 3 regulatory-linking pipeline, S3 caching, and Parquet table publisher
scripts/condition_stats.py  condition-coding coverage per phase behind `make condition-stats`
scripts/llm_code.py   LLM coding runs and evaluation behind `make llm-eval` / `make llm-code` / `make llm-try`
scripts/coding_accuracy.py  per-chapter precision/recall vs hand labels behind `make coding-accuracy`
scripts/recruiting_codes.py  LLM-first codes for recruiting US/Canada phase 3 trials, `make recruiting-codes`
scripts/registry_links.py    Pilot: FDA, Health Canada and EU links, treatment type, drug names, approvals and the PubMed results paper for 10 large company-run phase 3 trials
scripts/registry_verify.py   Bedrock tool-use verifier benchmark (10-trial gold table + unseen `--sample` mode, `make registry-verify`)
scripts/registry_pipeline.py  Phase 3 DuckDB/S3 regulatory-linking CLI (`make registry-run` / `registry-cloud` / `registry-status` / `registry-publish`)
scripts/umls_coverage.py  what UMLS would add, behind `make umls-coverage`
statemachine/         Step Functions definitions (ASL: `pipeline.asl.json`, `llm.asl.json`, `registry.asl.json`)
template.yaml         SAM template: buckets, functions, state machine, schedule, CloudFront, Athena
dashboard/            static dashboards (Chart.js), see "Dashboards"
scripts/              local_pipeline.py, dev_server.py, verify.py
tests/                pytest (fixtures are real API records)
```

## Data model

All tables are keyed by `nct_id`. One row per study in `studies` and `study_text`.

| Table | Contents |
|---|---|
| `studies` | status, dates, design, enrollment, lead sponsor, eligibility, FDA flags, `phases` (list), `phase_group` (e.g. `PHASE1/PHASE2`, `NA`), `start_end` (start → completion, days), `last_update_post_date`, `generic_names` (`; `-separated resolved generic drug names when regulatory linking has been published) |
| `study_text` | `brief_summary`, `detailed_description`, `eligibility_criteria` (free text, kept apart so the main table stays small) |
| `study_phases` | one row per phase |
| `study_conditions` | condition names |
| `study_interventions` | type, name, description |
| `study_outcomes` | primary / secondary / other outcome measures |
| `study_locations` | facility, status, city, state, country, zip, latitude/longitude |
| `study_sponsors` | lead sponsor and collaborators (`sponsor_type`, name, class) |
| `condition_mesh_terms`, `intervention_mesh_terms` | MeSH terms and ancestors from `derivedSection` |
| `study_condition_codes` | structured condition codes (ICD-10-CM, ICD-11, MONDO, UMLS CUI) per study, with `via`, `match_type`, `source`, `evidence` (the verified protocol quote, for `via='llm'`), ICD-10 chapter/block/category and `ref_version` (see below) |
| `study_registry_links` | EU (`CTIS` / `EudraCT`) and Health Canada trial registry links per Phase 3 study (`region`, `source`, `record_id`, unified `status`, `match_method`, `evidence_quote`, `reason`, `verified_by`, `model`, `prompt_version`) |
| `study_approval_links` | trial-specific regulatory approval attribution (`status`, `us_record_id`, `eu_record_id`, `ca_record_id`, `evidence_quote`, `reason`, `flags`) and primary PubMed results paper (`paper_pmid`, `paper_status`, `met_primary_endpoint`, `shared_paper`) |
| `study_drug_products` | product-level drug identity per tested drug per Phase 3 study (`name_in_trial`, `generic_name`, `company_codes`, `treatment_type`, `acts_on`, and regional `match_`/`brand_`/`record_`/`approved_` for US, EU, Canada) |

### Condition codes

ClinicalTrials.gov publishes no ICD codes, only free-text conditions and the MeSH terms it derives from them.
`study_condition_codes` is computed during Build from those plus versioned reference data:

| `via` | Meaning |
|---|---|
| `mesh` | one of the study's condition MeSH terms maps to the code |
| `text` | a curated rule matches a free-text condition name (e.g. "Healthy Volunteers" → `Z00.6`), or UMLS maps the normalised name to exactly one concept with an ICD-10-CM code |
| `intervention` | `Z23` (encounter for immunization) for vaccine trials: the study accepts healthy volunteers and its title or an intervention mentions a vaccine. An LLM `Z00` is not published for these |
| `llm` | for studies with no exact code from `mesh`/`text`: an ICD-10-CM category chosen by the LLM tier from the protocol text, with the verified quote in `evidence` (see below) |
| `mesh_ancestor` | fallback when the study has no ICD-10-CM code otherwise: the most specific code reachable from a MeSH ancestor (`match_type = 'broad'`) |

`match_type` is `exact` (same concept) or `broad` (the code is broader than the condition). Crosswalk
sources, best first: curated overrides (`src/ct_pipeline/data/mesh_overrides.csv`), MONDO (CC BY 4.0), UMLS (MeSH and
ICD-10-CM sharing a concept), Wikidata (CC0), then UMLS via SNOMED CT and NLM's SNOMED CT → ICD-10-CM
map (`broad`). ICD-10-CM itself (CMS, public domain) is downloaded for the current fiscal year, and every
ICD-10-CM code is validated against it.

The Reference function (`make reference`, also monthly) writes `reference/<version>/{icd10cm_codes,
condition_code_map,condition_text_map,condition_text_rules,condition_llm_codes}` plus `reference/CURRENT.json`, then republishes the current snapshot
with recomputed codes (run id `<timestamp>-recode`), so no refetch is needed. Reference tables are also
registered in Glue for Athena:

```sql
SELECT c.icd10_chapter, i.chapter_title, count(DISTINCT c.nct_id) AS studies
FROM study_condition_codes c JOIN icd10cm_codes i ON i.code = c.code
WHERE c.code_system = 'ICD10CM' GROUP BY 1, 2 ORDER BY 3 DESC;
```

To add a mapping, edit the curated CSVs and redeploy, then `make reference`.

**UMLS (optional).** With a [UMLS licence](https://uts.nlm.nih.gov/uts/signup-login), store your API key in
Secrets Manager as `ct-pipeline/umls-api-key` (stack parameter `UmlsSecretName`); without it the UMLS sources
are skipped. `make umls-coverage` measures what UMLS adds to the current snapshot without publishing anything.
The Reference function then looks up each condition MeSH term and repeated condition name through the UMLS
REST API, caching results for 180 days in `reference/umls_cache.json`; lookups that don't fit in one run
resume on the next. Each term's UMLS codes are collapsed to their common parent within one ICD-10-CM
category (e.g. R11.1 and R11.10 → R11.1); codes spanning categories are dropped as ambiguous. UMLS and SNOMED CT content is licensed: it stays in the private data bucket, and
only the derived ICD-10-CM codes (public domain) appear in `study_condition_codes`. For local runs, set
`UMLS_API_KEY` in the environment.

**LLM tier (optional, Amazon Bedrock).** For studies with no exact ICD-10-CM code, `scripts/llm_code.py` sends
the protocol (titles, conditions, interventions, the first 2,000 characters of the summary and of the detailed
description, the first 8,000 of the eligibility criteria with the exclusion criteria cut out) to a Bedrock model together with the full ICD-10-CM
category list as a cached system prompt. The model must pick at most 12 categories from that list and quote the
protocol text supporting each one; answers whose quote is not in the protocol, or is only in the exclusion
criteria, are not published. Answers are
cached per study in `reference/llm_cache.json`, keyed by a hash of the
model input, so reruns only send new or changed studies. Codes are category level (e.g. C34, E11); `low`
confidence and the catch-all categories C76-C80 and C96 (ill-defined, secondary or unspecified sites) are published as
`match_type='broad'`. An LLM Z00 (healthy volunteers) is published only for studies that accept healthy volunteers
(`studies.healthy_volunteers`); the model also uses it for patients with no named disease. LLM codes never replace
an exact code.

```bash
make llm-eval MODEL=<model or inference-profile id>                     # scorecard: ~300 studies with exact MeSH codes
make llm-code MODEL=<model or inference-profile id> ARGS="--limit 1000" # code studies without an exact code (resumable)
make llm-code MODEL=<model or inference-profile id> ARGS="--phase PHASE3,PHASE2/PHASE3" # only these phase groups
make reference                                                          # publish them as via='llm'
make llm-try MODEL=<model or inference-profile id>                      # table for 10 ambiguous Phase 3 studies
```

`make llm-try` is a quick manual check that writes no cache: it samples studies with no exact code and a vague
condition name ("Solid Tumors", "Advanced Cancer", ...), sends only the text fields in `--fields` (default
`brief_summary`), and prints the codes with their quotes. `ARGS="--ids NCT07815665,NCT07522073 --fields
brief_summary,eligibility_criteria --review try.csv"` picks the studies, adds fields and writes a CSV to check.

Where the specifics are: `study_text` has three free-text fields, `brief_summary`, `detailed_description` and
`eligibility_criteria`. For basket studies the tumor types are often named only in the eligibility criteria
(NCT05001516, "Advanced Solid Tumors": the Phase Ib inclusion criteria list gastric/GEJ, pancreatic, biliary,
MSI-H colorectal, esophageal and ovarian mucinous carcinoma; the summary and description stay generic). In others
they are in the title or summary (NCT07522073: "Solid Tumors", title says KRAS G12D pancreatic ductal
adenocarcinoma). Eligibility text is often long: 42% of all LLM targets exceed 3,000 characters, but only about 3% of the
Phase 3 targets exceed the 8,000 sent.

`ARGS="--review answers.csv"` writes every answer to a CSV; `--price-in/--price-out/--price-cache-read/
--price-cache-write` (USD per million tokens) add a cost estimate.

**Long runs without CloudShell (`make llm-code-cloud`).** CloudShell stops background jobs when the session goes
idle, so long runs go to the `LlmStateMachine` Step Functions loop instead. Each `LlmFunction` pass downloads the
current snapshot, codes the same targets as `make llm-code` until 3 minutes before its 15-minute Lambda timeout,
saving `reference/llm_cache.json` every 50 studies. The loop starts another pass while the last one stopped early and
still coded something, then invokes `ReferenceFunction` (as `make reference`) to publish the codes, so the dashboard
updates by itself. Studies already in the cache are not sent again, so a stopped run resumes where it left off.
Bedrock costs the same as `make llm-code`; Lambda and Step Functions add cents.

```bash
make deploy        # once, creates LlmFunction + LlmStateMachine
make llm-code-cloud MODEL=<model or inference-profile id> ARGS="--phase PHASE3,PHASE2/PHASE3 --price-in 1 --price-out 5 --price-cache-read 0.1 --price-cache-write 1.25"
make llm-status    # latest run: RUNNING/SUCCEEDED/FAILED, passes, studies still to code, tokens, estimated cost
```

`ARGS` takes `--phase`, `--limit`, `--workers`, the prices, and `--no-publish` (skip the final Reference run).
A run ends without publishing as FAILED if a pass raises (e.g. no Bedrock access to the model); if a pass makes no
progress because every call failed, the loop stops and publishes what is cached. `make llm-status` shows the error.

### Regulatory & publication linking (Phase 3)

Links Phase 3 (`PHASE3`, `PHASE2/PHASE3`) ClinicalTrials.gov studies to EU trial records (CTIS + declared EudraCT),
Health Canada trial records (by NCT and sponsor protocol code with version-suffix normalization and sponsor check),
approved drug products (FDA Drugs@FDA + NDC biologics, EMA medicines + PSUSA, Health Canada NOC), trial-specific
FDA label citations, and primary PubMed results papers.

Product-level drug approval (`study_drug_products`) is kept strictly separate from trial-specific approval attribution
(`study_approval_links`). All registry, paper, and approval statuses share one consistent 3-tier scale:

| Status | Meaning |
|---|---|
| `Verified` | Direct, explicit evidence grounded in a retrieved regulatory record, FDA label, or paper with a verbatim quote |
| `Possible` | Plausible link without explicit trial-specific confirmation (e.g., positive trial matching an approved product/indication without an FDA label citation, or a CT.gov-declared historical EudraCT ID that cannot be fetched automatically) |
| `Unverified` | No grounded match, negative trial, population/timing mismatch, no matched product, or missing evidence |

**Deterministic-first + bounded Bedrock verifier.** Every target study runs deterministic linking ($0). Completed
studies with a matched drug product or registry candidate are then verified through a bounded Bedrock Converse
tool-use loop (`us.amazon.nova-lite-v1:0`, max 5 read-only tool steps across Health Canada, CTIS, openFDA labels,
Health Canada NOC, and PubMed) with code-enforced guardrails: ungrounded IDs are dropped, `Verified` requires a
verbatim quote in retrieved evidence, generic FDA indication quotes are rejected as trial-specific verification,
direct NCT-in-FDA-label citations are anchored deterministically, and negative trials cannot be positively attributed.
Pass `--include-all` to run Bedrock on ongoing or zero-candidate studies as well.

**S3 caching & serverless execution.** Bulk regulatory dumps, openFDA labels (keyed by `application_number`), and
batched CT.gov secondary IDs are cached under `s3://<DataBucket>/reference/regulatory/`. Per-trial results are saved
every 25 studies to `reference/registry_verify_cache.json` (keyed by `PROMPT_VERSION` and model ID), so interrupted
runs resume automatically. `RegistryStateMachine` loops 12-minute `RegistryFunction` passes until complete and then
invokes `ReferenceFunction` to publish `study_registry_links`, `study_approval_links`, `study_drug_products`, and the
`studies.generic_names` column into `curated/CURRENT.json` and Glue/Athena.

```bash
# Benchmark on 10-trial gold table or fresh unseen sample:
make registry-verify MODEL=us.amazon.nova-lite-v1:0
make registry-verify MODEL=us.amazon.nova-lite-v1:0 ARGS="--sample 20 --seed 42"

# DuckDB / S3 pipeline (CloudShell or local):
make registry-run MODEL=us.amazon.nova-lite-v1:0 ARGS="--dry-run"   # free count & cost estimate
make registry-cloud MODEL=us.amazon.nova-lite-v1:0 ARGS="--limit 50" # 50-trial smoke test
make registry-cloud MODEL=us.amazon.nova-lite-v1:0                 # full resumable Phase 3 backfill
make registry-status                                               # progress, passes, cost, or error
make registry-publish                                              # republish Parquet + Glue from cache
```

Example Athena / DuckDB query using `studies.generic_names` and trial-specific approval links:

```sql
SELECT s.nct_id, s.brief_title, s.generic_names, a.status AS approval_status, a.us_record_id, a.paper_pmid
FROM studies s
LEFT JOIN study_approval_links a USING (nct_id)
WHERE s.generic_names ILIKE '%semaglutide%';
```

### Recruiting-trial codes (draft for patient trial search)

`make recruiting-codes` codes every recruiting Phase 3 or Phase 2/3 study with a site in the United States or Canada
with the LLM, LLM-first: a study keeps the model's publishable codes (verified quote, not low confidence or catch-all)
and falls back to the rules' exact codes only when the model has none, as the `llm_first:<model>` scoring arm.
Supplementary categories are left out. Without `--go` it only prints the study count and estimated cost; answers already
in the production, eval or coding-accuracy caches for the same model and prompt are reused. Output: one row per study
and code (title, conditions, US/Canada states, code, label, source, evidence, URL) in `./recruiting/codes_<model>.csv`
and `analysis/recruiting/` of the data bucket; nothing is published to the dashboard or Athena.

```
make recruiting-codes MODEL=us.anthropic.claude-sonnet-4-6 ARGS="--price-in 3.3 --price-out 16.5 --price-cache-read 0.33"
make recruiting-codes MODEL=us.anthropic.claude-sonnet-4-6 ARGS="--go --price-in 3.3 --price-out 16.5 --price-cache-read 0.33"
```

### Coding accuracy experiment

`make coding-accuracy` measures the published ICD-10-CM codes against hand labels, per chapter, so each medical area
gets a go / fix / develop call. Unlike `make llm-xeval` (deterministic vs LLM codes), the answer key is a human label
per study and category. Phase 3 only by default; healthy-volunteer and vaccine trials are excluded as in xeval.
Outputs go to `analysis/coding_accuracy/` in the data bucket and to `./coding_accuracy/`.

```
make coding-accuracy ARGS="sample"                       # 50 studies per top-8 chapter + the xeval random 300; free
make coding-accuracy ARGS="code --models A,B,C"          # per model: studies already answered, to code, est. cost
make coding-accuracy ARGS="code --models A,B,C --go --price-in 3.3 --price-out 16.5 --price-cache-read 0.33"
make coding-accuracy ARGS="sheet --models A,B,C --pilot 4"   # coding_accuracy/labels_pilot.csv (~4 per chapter)
make coding-accuracy ARGS="sheet --models A,B,C"             # coding_accuracy/labels.csv
make coding-accuracy ARGS="score --labels coding_accuracy/labels.csv --cascade A,B"
```

- **Sample.** A study belongs to a chapter when any published code (exact or broad) or a condition/title keyword points
  there, so studies the pipeline missed can still be drawn. The xeval random sample (seed 1) is used first, and is
  also scored on its own as the unstratified "Random sample". 10% of studies are blind, 10% go to a second reviewer.
- **Arms.** Each model writes its own cache (`analysis/coding_accuracy/llm_cache_<model>.json`); answers already in the
  production or eval cache for the same model and prompt are copied, so the current Haiku 4.5 arm is mostly free.
  `code` without `--go` sends nothing to Bedrock.
- **Sheet.** `predictions.json` freezes every system's codes. `labels.csv` has one row per candidate category (the
  union of the published codes and every arm's verified codes, without saying who proposed them) and one
  "add missing" row per study. Fill `correct` (y/n), `primary` (y), `error_type` (1–8, see `ERROR_TYPES` in
  `src/ct_pipeline/accuracy.py`) and `missing_codes` (e.g. `*C34, E11`; `*` marks the main diagnosis). Blind studies
  have no candidates: write the codes in `missing_codes`. Label all models' candidates before scoring; a code a model
  adds later needs a new label.
  Supplementary categories (B95–B97, T36–T50, V–Y, and Z codes other than Z00/Z23) are left out of the sheet, the
  gold set and every system's predictions (`accuracy.SUPPLEMENTARY`).
- **Score.** Per chapter and system (`published`, `mesh_only`, `rules_only`, `llm_only:<model>`,
  `combined:<model>`, `llm_first:<model>`, optional `combined:cascade`): code-level precision/recall/F1 on exact codes with 95%
  study-clustered bootstrap intervals, primary-diagnosis hit rate, coverage, error types and a go/fix/develop call
  (`--min-precision 0.9 --min-recall 0.85 --min-primary 0.9`). `combined:<model>` adds the model's codes only where
  the rules have no exact code, as production does; `llm_first:<model>` is the reverse: the model's publishable codes
  stand, and the rules' codes are used only where the model has none. McNemar compares each combined and LLM-first
  arm's primary hits with the published codes; `--second FILE` adds Cohen's kappa. Studies with an unlabeled candidate are skipped and counted.

## Dashboards

Static Chart.js pages in `dashboard/`, uploaded to the site bucket by `make deploy` (or `make dashboards`)
and served through CloudFront under the `DashboardUrl` stack output. Every page has a phase-group selector.

| Page | What it shows | Data |
|---|---|---|
| `/` (`dashboard.html`), Overview | summary cards; status; studies started by year; top 15 conditions (spelling variants merged, healthy volunteers as one bar); top 15 countries; ICD-10-CM chapters and top 15 categories (catch-all codes and healthy-population categories Z00/Z23 left out; the latter get their own card, with the number of vaccine trials); sponsor class; intervention types; enrollment size; the 25 most recently started studies | `data/overview.json` |
| `/dashboard_duration.html`, Study Duration | start → completion duration of completed studies: summary, histogram, by start year, by sponsor, by phase, list of studies; filters for phase, start year, country, multi-country and healthy volunteers | `/api/query` (duration queries); phase list from `data/overview.json` |
| `/dashboard_llm.html`, LLM Coding | what the LLM tier adds: share of studies with an exact ICD-10-CM code before and after it, split into broad → exact and no code → exact; the top 15 categories it added; 10 example studies (conditions as written, earlier broad codes, LLM codes, quoted protocol evidence, link to ClinicalTrials.gov); the evaluation scorecard and method | `data/overview.json` (`llm_*` queries) |

`data/overview.json` is written by Build and by every recode (`overview_payload` in `build.py`). It holds one
block per phase group plus `ALL`, each with the result of every query in `OVERVIEW_QUERIES`. So:

- A change to an overview query reaches the dashboard only after the next run or `make reference`;
  `make deploy` alone updates the HTML and the API, not `overview.json`.
- CloudFront caches `/data/*` for up to 15 minutes. To see a new `overview.json` at once:
  `aws cloudfront create-invalidation --distribution-id <DistributionId output> --paths "/data/*"`.
- To add a chart, add a query to `OVERVIEW_QUERIES` and draw it in the page's JavaScript. To add a page,
  add its link to the `<nav>` of every page.

On the LLM Coding page, "before" means the deterministic (`mesh`/`text`) codes alone. "No code → exact" also
counts studies whose only earlier code was a `mesh_ancestor` fallback, because Build skips that fallback for
studies that get LLM codes. The scorecard is static text in `dashboard_llm.html` (300 Phase 3 and Phase 2/3
studies, scored against their MeSH-derived codes, which are themselves imperfect); update it after a new
`make llm-eval`. The page opens on Phase 3, the first phase group the LLM tier was run for.

## Deploy

Prerequisites: AWS CLI credentials, [SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html), Python 3.13 or Docker (`make build` uses a Docker build automatically when Python 3.13 is not installed).
[AWS CloudShell](https://console.aws.amazon.com/cloudshell) has all of these; clone the repo there and run:

```bash
make deploy      # sam build + sam deploy (--guided the first time, saving samconfig.toml) + upload dashboards
make backfill    # first load / after changing QueryTerm or StartYear: full fetch, replaces the snapshot
make run         # incremental run now (the schedule does this weekly)
make verify      # data integrity checks (see "Verifying the data")
make condition-stats  # ICD-10-CM coding coverage per phase (read-only)
```

Use `make deploy` rather than `sam deploy`: plain `sam deploy` does not upload the dashboard
HTML (`make dashboards` does that on its own).

Stack parameters:

| Parameter | Default | |
|---|---|---|
| `QueryTerm` | `AREA[Phase](EARLY_PHASE1 OR PHASE1 OR PHASE2 OR PHASE3 OR PHASE4)` | [Essie expression](https://clinicaltrials.gov/find-studies/constructing-complex-search-queries) selecting studies, e.g. `AREA[Phase]PHASE1` or `AREA[StudyType]INTERVENTIONAL` |
| `StartYear` | — | only studies starting in/after this year |
| `BuildMemorySize` | 3008 | Build Lambda memory (MB); new accounts are capped at 3008 |
| `QueryReservedConcurrency` | 0 | reserved concurrency for the query API (0 = none) |
| `Schedule` | `cron(0 6 ? * MON *)` | incremental run schedule |
| `ReferenceSchedule` | `cron(0 3 2 * ? *)` | reference refresh + recode schedule |
| `UmlsSecretName` | `ct-pipeline/umls-api-key` | Secrets Manager secret with the UMLS API key (optional) |
| `KeepSnapshots` | 3 | curated snapshots kept for rollback |
| `RawRetentionDays` | 180 | raw NDJSON lifecycle |
| `GlueDatabaseName` | `clinical_trials` | Athena database |

Always filter on a field with `AREA[Field]...`. A bare word is a free-text search:
`QueryTerm=PHASE1` also matches ~2k non-Phase-1 studies that only mention "phase 1" in their text.

To change a parameter, edit `parameter_overrides` in `samconfig.toml` (or rerun
`sam deploy --guided`), then `make deploy`. `sam deploy --parameter-overrides ...` on the command
line is not saved, so the next `make deploy` would revert it. After changing `QueryTerm` or
`StartYear`, run `make backfill` so the snapshot matches the new filter.

```bash
aws cloudformation describe-stacks --stack-name ct-pipeline --query "Stacks[0].Parameters" --output table
aws cloudformation describe-stacks --stack-name ct-pipeline --query "Stacks[0].Outputs" --output table
```

The query API is only reachable through CloudFront (the Function URL requires SigV4 signed by
CloudFront's OAC) and returns generic error messages. Put CloudFront behind an auth layer
(e.g. Cognito / Lambda@Edge / IP allow-list) if the dashboards must not be public.

Lambda sizing (`template.yaml`, Python 3.13):

| Function | Memory | Timeout | `/tmp` |
|---|---|---|---|
| Fetch | 512 MB | 2 min | default |
| Transform (one 1,000-study page) | 2048 MB | 5 min | 2 GB |
| Build | `BuildMemorySize` (3008 MB) | 15 min | 10 GB |
| Reference | `BuildMemorySize` (3008 MB) | 15 min | 10 GB |
| Query | 2048 MB | 30 s | 2 GB |

The Lambda code directory is read-only. All DuckDB work, including spill files, goes under
`CT_WORK_DIR` (`/tmp/ct`) via `ct_pipeline.db.connect`, so never call `duckdb.connect()` directly.

## Operations

The weekly schedule (an EventBridge rule created with the stack) starts an incremental run every
Monday 06:00 UTC. Each run fetches only studies updated since the previous successful run, merges
them into the current snapshot, and republishes the dashboards' data. A second rule runs the
Reference function on the 2nd of every month at 03:00 UTC (`ReferenceSchedule`): it refreshes the reference
data (new ICD-10-CM release, crosswalks, UMLS cache, LLM answers) and recodes the current snapshot.
LLM coding is never scheduled; it runs only when started with `make llm-code`.

```bash
# schedule is enabled
aws events list-rules --query "Rules[?contains(Name,'Weekly')].[Name,State,ScheduleExpression]" --output table

# recent runs
SM=$(aws cloudformation describe-stacks --stack-name ct-pipeline --query "Stacks[0].Outputs[?OutputKey=='StateMachineArn'].OutputValue" --output text)
aws stepfunctions list-executions --state-machine-arn $SM --max-results 5 --query "executions[].[name,status,startDate,stopDate]" --output table

# why the latest run failed
ARN=$(aws stepfunctions list-executions --state-machine-arn $SM --max-results 1 --query "executions[0].executionArn" --output text)
aws stepfunctions get-execution-history --execution-arn $ARN --reverse-order --max-results 25 \
  --query "events[?ends_with(type,'Failed') || ends_with(type,'TimedOut')].[type, taskFailedEventDetails.error || executionFailedEventDetails.error, taskFailedEventDetails.cause || executionFailedEventDetails.cause]" --output json
```

A failed run changes nothing: `CURRENT.json`, the watermark and the dashboards keep the previous
snapshot, and the next run starts from that watermark. Before the first successful run,
CloudFront returns 403 for `data/overview.json` and the API returns 500, so the dashboards are
empty. After a run, the dashboards can take up to 15 minutes to show it (CloudFront cache).

### Query API

`GET /api/query?name=<query>&phase=&year=&country=&multicountry=&healthy_volunteers=`

Queries: `duration_summary`, `duration_histogram`, `duration_by_year`, `duration_by_sponsor`,
`duration_by_phase`, `duration_studies`, plus every overview query (`summary_stats`,
`status_breakdown`, `studies_by_year`, `top_conditions`, `top_countries`, `sponsor_class`,
`fda_regulated`, `intervention_types`, `enrollment_distribution`, `recent_studies`,
`phase_groups`, `countries_completed`, `icd10_chapters`, `top_icd10_categories`, `llm_coverage`,
`llm_top_categories`, `llm_examples`). Duration queries cover completed studies only. `POST` with
`{"query": ..., "filters": {...}}` is also accepted.

### Ad-hoc SQL

Athena (workgroup = stack name, database `clinical_trials`):

```sql
SELECT phase_group, count(*) AS studies, approx_percentile(start_end, 0.5) AS median_days
FROM studies WHERE overall_status = 'COMPLETED' GROUP BY 1 ORDER BY 1;
```

One study's protocol text from CloudShell (prints CSV):

```bash
ID=NCT05001516
Q=$(aws athena start-query-execution --work-group ct-pipeline --query-execution-context Database=clinical_trials \
  --query-string "SELECT s.nct_id, s.brief_title, t.brief_summary, t.detailed_description, t.eligibility_criteria FROM studies s LEFT JOIN study_text t ON t.nct_id = s.nct_id WHERE s.nct_id = '$ID'" \
  --query QueryExecutionId --output text)
sleep 5
aws s3 cp "$(aws athena get-query-execution --query-execution-id $Q --query QueryExecution.ResultConfiguration.OutputLocation --output text)" -
```

DuckDB on a laptop, straight from S3:

```sql
INSTALL httpfs; LOAD httpfs; CREATE SECRET (TYPE s3, PROVIDER credential_chain);
SELECT * FROM read_parquet('s3://<data-bucket>/curated/<run_id>/studies/data.parquet') LIMIT 10;
```

### Verifying the data

`make verify` (needs AWS credentials, e.g. CloudShell) checks the published snapshot and prints PASS / WARN / FAIL per check:

| Check | Passes when |
|---|---|
| Latest pipeline run | the newest Step Functions execution SUCCEEDED |
| Snapshot freshness | `CURRENT.json` is at most 8 days old |
| Row counts | every Parquet file has the row count recorded in `CURRENT.json` |
| Unique studies | one row per `nct_id` in `studies` and `study_text` |
| Matches ClinicalTrials.gov | the snapshot's NCT IDs equal the API's for the stack's `QueryTerm`/`StartYear` (within 1%: the source changes between weekly runs) |
| Start year filter | no study starts before `StartYear` |
| Orphan rows | every child-table row has a study |
| Durations | no completion date before the start date (WARN only: that is how the source has it) |
| Condition codes | `study_condition_codes` exists, every ICD-10-CM row has a chapter, and at least 50% of studies are coded (WARN below that) |
| Dashboard overview / API | `data/overview.json` and `api/query` serve the current run with the same numbers as the snapshot |
| Spot check vs source | title, status, start/completion dates and phases of 20 random studies equal the API's (studies updated since the snapshot are skipped) |

It exits non-zero if anything fails, so it can also run after `make backfill` in scripts.

### Rollback

Each snapshot is immutable. To roll back, copy an older `curated/<run_id>/` reference into
`curated/CURRENT.json` (the previous run id is recorded in it as `previous_run_id`). The
query API picks up the change within 5 minutes; rerun a build to regenerate `overview.json`.

## Local development (no AWS)

```bash
make install                 # pip install -r requirements-dev.txt
make test                    # pytest
make lint                    # ruff + cfn-lint
make local MAX_PAGES=3       # fetch 3 pages from the live API → ./local/{data,site}
make serve                   # dashboards + /api on http://localhost:8000
```

CI (`.github/workflows/ci.yml`) runs ruff, pytest, cfn-lint, `sam validate --lint` and `sam build`
on every pull request.

`scripts/local_pipeline.py --data s3://bucket --site s3://site-bucket` runs the same code
against real buckets.

## Configuration (Lambda environment)

| Variable | Default | |
|---|---|---|
| `CT_DATA_URI` | — | `s3://bucket[/prefix]` or local path |
| `CT_SITE_URI` | — | where `data/overview.json` is written |
| `CT_QUERY_TERM` | all phases | API `query.term` |
| `CT_FIELDS` | `protocolSection,derivedSection,hasResults` | API `fields` |
| `CT_PAGE_SIZE` | 1000 | API max |
| `CT_START_YEAR` | — | |
| `CT_GLUE_DATABASE` | — | register Glue tables when set |
| `CT_KEEP_SNAPSHOTS` | 3 | |
| `CT_WORK_DIR` | `/tmp/ct` | scratch space |

## Migrating from the Aurora version

1. `make deploy && make backfill`.
2. Check the new dashboards, then delete the old Aurora cluster, its VPC endpoints/security
   groups, the old Lambdas, the pg8000 layer, the old state machine and its schedule.
   The old raw NDJSON in S3 can be deleted or kept; the new pipeline does not read it.

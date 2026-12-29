"""
Bounded Bedrock Converse tool-use agent that verifies and navigates trial-to-registry and
trial-to-approval links.

Stage 1 (deterministic): build a compact trial dossier with pre-matched EU/Canada records,
matched drug products, full FDA label excerpts fetched by application number, Health Canada
NOC supplements, and the top PubMed results paper.

Stage 2 (Bedrock Converse loop, capped at MAX_TOOL_STEPS): inspect the dossier; only when a
link is missing or ambiguous, call read-only lookup tools backed by local caches/APIs, then
call `record_verification`.

Stage 3 (code guardrails): verify that every returned record ID appeared in the dossier or a
tool output, and that every `Verified` claim carries a verbatim quote present in the retrieved
text (via `ct_pipeline.llm.evidence_found`).
"""

import hashlib
import re
from collections.abc import Callable
from datetime import datetime, timezone

from ct_pipeline import llm
from ct_pipeline import registries as reg

PROMPT_VERSION = "v4"
MAX_TOOL_STEPS = 5
FINAL_TOOL = "record_verification"

LINK_STATUSES = ("Verified", "Possible", "Unverified")
REGISTRY_STATUSES = LINK_STATUSES
APPROVAL_STATUSES = LINK_STATUSES
ENDPOINT_STATUSES = ("yes", "no", "unclear", "none")

# Rough on-demand USD per 1M tokens (input, output) for cost reporting; actual billing is AWS's.
MODEL_PRICING = {
    "nova-micro": (0.035, 0.14),
    "nova-lite": (0.06, 0.24),
    "nova-pro": (0.80, 3.20),
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet": (3.00, 15.00),
}

SYSTEM_PROMPT = """You audit regulatory and publication links for a single completed Phase 3 clinical trial.

Core rules (strict):
1. Judge ONLY from the provided trial dossier and tool results. Never rely on memory for registry IDs,
   application numbers, approval dates, or trial outcomes.
2. Separate drug approval from trial-specific approval. That a drug is approved in the US, EU, or Canada
   does NOT mean THIS trial supported an approval. Never mark `regulatory_approval.status` as "Verified"
   from drug name + post-trial approval date alone.
3. `regulatory_approval.status` tiers (choose carefully):
   - "Verified": a retrieved regulatory document (such as an FDA drug label's clinical studies section or
     an official supplement/review) explicitly identifies THIS trial (by NCT ID, trial acronym, protocol ID,
     or distinctive trial design + enrollment + endpoint) AND you copy a verbatim `evidence_quote` from
     that retrieved text.
   - "Possible": no retrieved regulatory document explicitly cites THIS trial, BUT the trial had positive
     results (`met_primary_endpoint = "yes"`) AND the tested drug and studied indication align with an
     approved product (e.g. an approved combination/drug for the same condition, or a positive Phase 3 trial
     whose approval attribution still requires confirmation). Always populate `us_record_id`, `eu_record_id`,
     and/or `ca_record_id` with the matched product ID(s) from the dossier for both "Verified" and "Possible".
     Include flag "approval_predates_trial" if the listed approval predates trial completion, and
     "shared_paper" if the publication covers multiple NCTs.
   - "Unverified": the trial failed its primary endpoint (`met_primary_endpoint = "no"`, flag
     "negative_trial"), OR studied only a narrow/regional subpopulation not established as supporting the
     authorization (flag "population_mismatch", e.g. a single-country male cohort for a broadly approved
     vaccine), OR has no results publication / evidence linking it to an approval (flag "missing_evidence").
4. Explicit rules:
   - If a publication reports multiple NCTs ("also reports NCT..."), set `results_paper.shared_paper = true`,
     include flag "shared_paper", and evaluate regulatory evidence for THIS NCT only.
   - Missing results paper alone is "missing_evidence", not proof of a wrong drug match.
5. Registry record verification (`eu_registry` and `canada_registry` — keep these strictly separate; NEVER
   copy Health Canada text into `eu_registry` or EU text into `canada_registry`):
   - "Verified": a retrieved EU CTIS or Health Canada portal record matches this trial on BOTH identifier
     (NCT, EU CT number, or protocol ID) AND trial substance (title, sponsor, drug), with a verbatim quote
     from THAT region's retrieved record.
   - "Possible": a retrieved candidate record aligns strongly on protocol/title/sponsor/drug without full
     cross-confirmation, OR an EU EudraCT number is declared on CT.gov (`EUDRACT_NUMBER`) where automated
     EU CTR retrieval is unavailable.
   - "Unverified": no matching record was retrieved for that region, or the record does not match this trial.

Navigation order:
1. Read the pre-loaded dossier first. If all four blocks (`eu_registry`, `canada_registry`, `results_paper`,
   `regulatory_approval`) can be decided from the dossier, call `record_verification` immediately with 0
   tool calls.
2. Only when needed (at most 4 tool calls total):
   - If a matched FDA NDA/BLA label wasn't searched for the trial's acronym or protocol ID, call
     `search_fda_label`.
   - If Health Canada or EU CTIS is missing or unconfirmed, run at most 1 targeted search
     (`search_health_canada` or `search_ctis`).
   - If Health Canada supplemental indications need checking for a matched brand, call `search_hc_noc`.
   - If no results paper was pre-loaded, run at most 1 `search_pubmed` call using the acronym and drug name.
3. Always finish by calling `record_verification` once."""

TOOLS = [
    {
        "toolSpec": {
            "name": "search_health_canada",
            "description": (
                "Search the cached Health Canada Clinical Trial Search Portal by sponsor, drug, protocol number, "
                "or title keywords when exact NCT/protocol matching missed or needs confirmation."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Protocol number, acronym, or title words"},
                        "sponsor": {"type": "string", "description": "Sponsor name fragment (optional)"},
                        "drug": {"type": "string", "description": "Generic or brand drug name (optional)"},
                    },
                    "required": ["query"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "search_ctis",
            "description": (
                "Fetch a specific EU CTIS record by EU CT number (from the dossier) or search CTIS "
                "public trials by NCT number, acronym, protocol code, or drug + sponsor."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "EU CT number, NCT ID, acronym, or search phrase"},
                    },
                    "required": ["query"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "search_fda_label",
            "description": (
                "Fetch the openFDA drug label for a matched FDA NDA/BLA number listed in the dossier "
                "(only call when the dossier has a US/FDA application number) and return indications_and_usage "
                "plus clinical_studies excerpts matching query terms (NCT ID, acronym, or protocol number)."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "application_number": {
                            "type": "string",
                            "description": "FDA NDA or BLA number from the dossier's matched products",
                        },
                        "query": {
                            "type": "string",
                            "description": "Terms to search inside clinical_studies (NCT ID, acronym, or protocol ID)",
                        },
                    },
                    "required": ["application_number"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "search_hc_noc",
            "description": (
                "Search cached Health Canada Notice of Compliance (NOC) original approvals and supplemental "
                "indications for a brand or active ingredient."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "brand_or_ingredient": {"type": "string", "description": "Brand name or active ingredient"},
                    },
                    "required": ["brand_or_ingredient"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "search_pubmed",
            "description": (
                "Search PubMed for results papers using trial acronym, drug name, and condition when "
                "NCT-based PubMed lookup returned no results paper."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "PubMed search query (trial acronym and drug name)"},
                    },
                    "required": ["query"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": FINAL_TOOL,
            "description": "Record the final verified linkage assessment for this trial.",
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "eu_registry": {
                            "type": "object",
                            "properties": {
                                "status": {"type": "string", "enum": list(REGISTRY_STATUSES)},
                                "record_id": {"type": "string", "description": "EU CT / EudraCT ID or empty string"},
                                "evidence_quote": {
                                    "type": "string",
                                    "description": "Verbatim quote from retrieved EU record supporting the status",
                                },
                                "reason": {"type": "string"},
                            },
                            "required": ["status", "record_id", "evidence_quote", "reason"],
                        },
                        "canada_registry": {
                            "type": "object",
                            "properties": {
                                "status": {"type": "string", "enum": list(REGISTRY_STATUSES)},
                                "record_id": {
                                    "type": "string",
                                    "description": "Health Canada control number or empty string",
                                },
                                "evidence_quote": {
                                    "type": "string",
                                    "description": "Verbatim quote from retrieved HC record supporting the status",
                                },
                                "reason": {"type": "string"},
                            },
                            "required": ["status", "record_id", "evidence_quote", "reason"],
                        },
                        "results_paper": {
                            "type": "object",
                            "properties": {
                                "status": {"type": "string", "enum": list(REGISTRY_STATUSES)},
                                "pmid": {"type": "string", "description": "PubMed ID or empty string"},
                                "met_primary_endpoint": {"type": "string", "enum": list(ENDPOINT_STATUSES)},
                                "shared_paper": {"type": "boolean"},
                                "evidence_quote": {"type": "string"},
                                "reason": {"type": "string"},
                            },
                            "required": [
                                "status",
                                "pmid",
                                "met_primary_endpoint",
                                "shared_paper",
                                "evidence_quote",
                                "reason",
                            ],
                        },
                        "regulatory_approval": {
                            "type": "object",
                            "properties": {
                                "status": {"type": "string", "enum": list(APPROVAL_STATUSES)},
                                "us_record_id": {
                                    "type": "string",
                                    "description": "FDA NDA/BLA from dossier (set for Verified and Possible) or empty",
                                },
                                "eu_record_id": {
                                    "type": "string",
                                    "description": "EMA product ID from dossier (set for Verified and Possible)",
                                },
                                "ca_record_id": {
                                    "type": "string",
                                    "description": "Health Canada NOC from dossier (set for Verified and Possible)",
                                },
                                "evidence_quote": {
                                    "type": "string",
                                    "description": "Verbatim quote from regulatory text (required if Verified)",
                                },
                                "reason": {"type": "string"},
                                "flags": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "Zero or more of: negative_trial, approval_predates_trial, "
                                        "shared_paper, population_mismatch, missing_evidence"
                                    ),
                                },
                            },
                            "required": [
                                "status",
                                "us_record_id",
                                "eu_record_id",
                                "ca_record_id",
                                "evidence_quote",
                                "reason",
                                "flags",
                            ],
                        },
                    },
                    "required": ["eu_registry", "canada_registry", "results_paper", "regulatory_approval"],
                }
            },
        }
    },
]


def _truncate(text: str | None, limit: int) -> str:
    s = " ".join((text or "").split())
    return s if len(s) <= limit else s[:limit].rstrip() + " [...]"


def extract_label_snippets(label_doc: dict, queries: list[str], max_chars: int = 4500) -> str:
    """Compact text from an openFDA drug label: brand/app header, indications_and_usage, and
    clinical_studies excerpts around any query term (NCT, acronym, protocol ID, enrollment)."""
    if not label_doc:
        return ""
    fda = label_doc.get("openfda") or {}
    brand = ", ".join((fda.get("brand_name") or [])[:2])
    app = ", ".join((fda.get("application_number") or [])[:2])
    eff = label_doc.get("effective_time") or ""
    indications = _truncate(" ".join(label_doc.get("indications_and_usage") or []), 1400)
    cs_text = " ".join(" ".join(label_doc.get("clinical_studies") or []).split())

    parts = [f"FDA Label {app} ({brand}, effective {eff})"]
    if indications:
        parts.append(f"Indications and Usage: {indications}")

    hits = []
    seen_spans = []
    terms = [q.strip() for q in queries if q and len(q.strip()) >= 3]
    for term in dict.fromkeys(terms):
        for m in re.finditer(re.escape(term), cs_text, re.I):
            start = max(0, m.start() - 300)
            end = min(len(cs_text), m.end() + 500)
            if any(not (end < s or start > e) for s, e in seen_spans):
                continue
            seen_spans.append((start, end))
            hits.append(f"[match '{term}']: ...{cs_text[start:end]}...")
            if len(hits) >= 4:
                break
        if len(hits) >= 4:
            break

    if hits:
        parts.append("Clinical Studies excerpts:\n" + "\n".join(hits))
    elif cs_text:
        parts.append("Clinical Studies (no query match; opening excerpt): " + _truncate(cs_text, 1200))
    return _truncate("\n".join(parts), max_chars)


def _trial_query_terms(ps: dict) -> list[str]:
    ident = ps["identificationModule"]
    terms = [ident["nctId"]]
    if ident.get("acronym"):
        terms.append(ident["acronym"])
    org_id = (ident.get("orgStudyIdInfo") or {}).get("id")
    if org_id and len(org_id) >= 4:
        terms.append(org_id)
    for s in ident.get("secondaryIdInfos") or []:
        sid = s.get("id") or ""
        if len(sid) >= 5:
            terms.append(sid)
    return list(dict.fromkeys(terms))


def build_dossier(
    ps: dict,
    links: list[dict],
    drugs: list[dict],
    paper: dict,
    fda_labels_by_app: dict[str, dict] | None = None,
    noc_uses_by_brand: dict[str, list[tuple[str, str]]] | None = None,
) -> tuple[str, set[str], str]:
    """Assemble (dossier_text, allowed_ids, evidence_corpus) for one trial."""
    ident = ps["identificationModule"]
    status = ps.get("statusModule") or {}
    design = ps.get("designModule") or {}
    sponsor = (ps.get("sponsorCollaboratorsModule") or {}).get("leadSponsor", {}).get("name", "")
    conditions = (ps.get("conditionsModule") or {}).get("conditions") or []
    summary = (ps.get("descriptionModule") or {}).get("briefSummary") or ""
    nct_id = ident["nctId"]
    acronym = ident.get("acronym") or ""
    protocols = [
        p
        for p in [(ident.get("orgStudyIdInfo") or {}).get("id")]
        + [s.get("id") for s in ident.get("secondaryIdInfos") or []]
        if p
    ]

    allowed_ids: set[str] = {nct_id}
    evidence_parts: list[str] = []

    lines = [
        f"TRIAL: {nct_id}" + (f" ({acronym})" if acronym else ""),
        f"Brief title: {ident.get('briefTitle') or ''}",
    ]
    if ident.get("officialTitle"):
        lines.append(f"Official title: {ident['officialTitle']}")
    lines += [
        f"Sponsor: {sponsor}",
        f"Protocol / secondary IDs: {', '.join(protocols) or 'none'}",
        f"Phase: {', '.join(design.get('phases') or [])} | "
        f"Enrollment: {(design.get('enrollmentInfo') or {}).get('count')}",
        f"Dates: start={(status.get('startDateStruct') or {}).get('date', '')}, "
        f"primary_completion={(status.get('primaryCompletionDateStruct') or {}).get('date', '')}, "
        f"completion={(status.get('completionDateStruct') or {}).get('date', '')}",
        f"Conditions: {'; '.join(conditions)}",
    ]
    if summary:
        lines.append("Brief summary: " + _truncate(summary, 1200))

    lines.append("\nDRUGS & MATCHED PRODUCTS:")
    matched_apps = []
    matched_ca_brands = []
    for d in drugs:
        lines.append(
            f"- {d.get('name_in_trial')} -> generic={d.get('generic_name') or 'unknown'}, "
            f"type={d.get('treatment_type')}, codes={d.get('company_codes') or 'none'}"
        )
        for region, key_c in (("US/FDA", "us"), ("EU/EMA", "eu"), ("Canada/HC", "ca")):
            rec = (d.get(f"record_{key_c}") or "").split(" ")[0]
            if rec:
                allowed_ids.add(rec)
            brand = d.get(f"brand_{key_c}") or ""
            match = d.get(f"match_{key_c}") or ""
            appr = d.get(f"approved_{key_c}") or ""
            lines.append(f"  {region}: match={match}; brand={brand}; id={rec}; approved={appr}")
            if key_c == "us" and rec and match == "own product":
                matched_apps.append(rec)
            if key_c == "ca" and brand and match == "own product":
                matched_ca_brands.extend(b.split(" (")[0].strip().upper() for b in brand.split(","))
        if d.get("trial_use_us"):
            lines.append(f"  US heuristic trial_use: {d['trial_use_us']}")
        if d.get("trial_use_ca"):
            lines.append(f"  CA heuristic trial_use: {d['trial_use_ca']}")

    eu_links = [r for r in links if (r.get("source") or "").startswith("EU")]
    hc_links = [r for r in links if (r.get("source") or "").startswith("Health Canada")]
    fda_links = [r for r in links if (r.get("source") or "").startswith("FDA")]

    def _add_link_section(heading: str, section_links: list[dict]) -> None:
        lines.append(f"\n{heading}:")
        if not section_links:
            lines.append("- none")
            return
        for r in section_links:
            rid = str(r.get("record_id") or "")
            if rid:
                allowed_ids.add(rid)
            entry = (
                f"- [{r.get('source')}] method={r.get('method')} id={rid} "
                f"date={r.get('record_date') or ''} title={r.get('record_title') or ''} "
                f"detail={r.get('record_detail') or ''} check={r.get('check') or ''}"
            )
            lines.append(entry)
            if r.get("check") != "not checked automatically":
                evidence_parts.append(entry)

    _add_link_section("PRE-LOADED EU REGISTRY LINKS", eu_links)
    _add_link_section("PRE-LOADED HEALTH CANADA REGISTRY LINKS", hc_links)
    if fda_links:
        _add_link_section("PRE-LOADED FDA LABEL NCT CITATIONS", fda_links)

    query_terms = _trial_query_terms(ps)
    if fda_labels_by_app:
        label_blocks = []
        for app in dict.fromkeys(matched_apps):
            doc = fda_labels_by_app.get(app)
            if doc:
                snippet = extract_label_snippets(doc, query_terms)
                if snippet:
                    allowed_ids.add(app)
                    label_blocks.append(snippet)
                    evidence_parts.append(snippet)
        if label_blocks:
            lines.append("\nPRE-LOADED FDA LABEL EXCERPTS (by application number):")
            lines.extend(label_blocks)

    if noc_uses_by_brand and matched_ca_brands:
        noc_lines = []
        for b in dict.fromkeys(matched_ca_brands):
            for nb, uses in noc_uses_by_brand.items():
                if f"{nb} ".startswith(f"{b} "):
                    for dt, reason in uses[:6]:
                        noc_lines.append(f"- {nb} ({dt}): {reason}")
        if noc_lines:
            lines.append("\nHEALTH CANADA NOC INDICATION SUPPLEMENTS:")
            lines.extend(noc_lines[:10])
            evidence_parts.extend(noc_lines[:10])

    lines.append("\nPRE-LOADED PUBMED RESULTS PAPER:")
    if paper and paper.get("pmid"):
        pmid = str(paper["pmid"])
        allowed_ids.add(pmid)
        p_block = (
            f"PMID {pmid} ({paper.get('journal', '')} {paper.get('published', '')})\n"
            f"Title: {paper.get('paper_title', '')}\n"
            f"Conclusion: {paper.get('conclusion', '')}\n"
            f"Check: {paper.get('check', '')}"
        )
        lines.append(p_block)
        evidence_parts.append(p_block)
    else:
        lines.append(f"none found ({(paper or {}).get('check', '')})")

    dossier_text = "\n".join(lines)
    evidence_corpus = "\n\n".join(evidence_parts)
    return dossier_text, allowed_ids, evidence_corpus


class ToolExecutor:
    """Executes the agent's read-only navigation tools against local caches and injected API fetchers."""

    def __init__(
        self,
        hc_rows: list[dict],
        noc_uses: dict[str, list[tuple[str, str]]],
        fetch_fda_label: Callable[[str], dict | None],
        fetch_ctis_record: Callable[[str], tuple[str, dict] | None],
        search_ctis_api: Callable[[str], list[dict]],
        search_pubmed_api: Callable[[str], list[dict]],
    ):
        self.hc_rows = hc_rows
        self.noc_uses = noc_uses
        self.fetch_fda_label = fetch_fda_label
        self.fetch_ctis_record = fetch_ctis_record
        self.search_ctis_api = search_ctis_api
        self.search_pubmed_api = search_pubmed_api

    def run(self, name: str, args: dict) -> tuple[str, set[str], str]:
        """Returns (tool_output_text, new_allowed_ids, new_evidence_text)."""
        if name == "search_health_canada":
            return self._search_hc(args.get("query", ""), args.get("sponsor", ""), args.get("drug", ""))
        if name == "search_ctis":
            return self._search_ctis(args.get("query", ""))
        if name == "search_fda_label":
            return self._search_fda_label(args.get("application_number", ""), args.get("query", ""))
        if name == "search_hc_noc":
            return self._search_hc_noc(args.get("brand_or_ingredient", ""))
        if name == "search_pubmed":
            return self._search_pubmed(args.get("query", ""))
        return f"Unknown tool: {name}", set(), ""

    def _search_hc(self, query: str, sponsor: str, drug: str) -> tuple[str, set[str], str]:
        q_clean = (query or "").strip()
        q_low = q_clean.lower()
        tokens = set(re.findall(r"[a-z0-9]{3,}", f"{query} {sponsor} {drug}".lower()))
        norm_q = reg.normalize_protocol(query)
        q_variants = reg.protocol_variants(query)
        scored = []
        for r in self.hc_rows:
            cid = str(r.get("Control number") or "").strip()
            reg_url = str(r.get("Registry URL") or "").lower()
            proto_variants = reg.protocol_variants(r.get("Protocol number"))
            blob = " ".join(
                str(r.get(k) or "")
                for k in (
                    "Control number",
                    "Protocol number",
                    "Official protocol title",
                    "Sponsor",
                    "Treatment",
                    "Registry URL",
                )
            )
            low = blob.lower()
            score = sum(1 for t in tokens if t in low)
            if q_clean and cid and q_clean == cid:
                score += 10
            if q_low and q_low.startswith("nct") and q_low in reg_url:
                score += 10
            if q_variants and (q_variants & proto_variants):
                score += 8
            elif norm_q and len(norm_q) >= 4 and norm_q in reg.normalize_protocol(r.get("Protocol number")):
                score += 6
            if sponsor and sponsor.lower().split()[0] in (r.get("Sponsor") or "").lower():
                score += 2
            if drug and drug.lower() in (r.get("Treatment") or "").lower():
                score += 3
            if score >= 2:
                scored.append((score, r))
        scored.sort(key=lambda x: -x[0])
        if not scored:
            return "No matching Health Canada portal records found.", set(), ""
        lines, ids = [], set()
        for _, r in scored[:6]:
            cid = str(r.get("Control number") or "")
            if cid:
                ids.add(cid)
            lines.append(
                f"Control={cid} | Protocol={r.get('Protocol number')} | Approved={r.get('Approved')} | "
                f"Sponsor={r.get('Sponsor')} | Treatment={r.get('Treatment')} | "
                f"RegistryURL={r.get('Registry URL')} | Title={_truncate(r.get('Official protocol title'), 220)}"
            )
        text = "\n".join(lines)
        return text, ids, text

    def _search_ctis(self, query: str) -> tuple[str, set[str], str]:
        q = (query or "").strip()
        if not q:
            return "Empty CTIS query.", set(), ""
        m = reg.EU_NUMBER.search(q)
        if m:
            found = self.fetch_ctis_record(m[1])
            if found:
                full, d = found
                app = d.get("authorizedApplication") or {}
                details = (app.get("authorizedPartI") or {}).get("trialDetails") or {}
                ids_obj = details.get("clinicalTrialIdentifiers") or {}
                nct = ((ids_obj.get("secondaryIdentifyingNumbers") or {}).get("nctNumber") or {}).get("number") or ""
                eudract = (app.get("eudraCt") or {}).get("eudraCtCode") or ""
                text = (
                    f"CTIS {full} | status={d.get('ctStatus')} | decision={str(d.get('decisionDate') or '')[:10]} | "
                    f"nct={nct or 'none'} | eudract={eudract or 'none'} | title={ids_obj.get('fullTitle') or ''}"
                )
                return text, {full, m[1]} | ({eudract} if eudract else set()), text
        hits = self.search_ctis_api(q)
        if not hits:
            return f"No CTIS records found for '{q}'.", set(), ""
        lines, ids = [], set()
        for h in hits[:5]:
            ct_num = str(h.get("ctNumber") or "")
            if ct_num:
                ids.add(ct_num)
            lines.append(
                f"CTIS {ct_num} | status={h.get('ctStatus')} | sponsor={h.get('sponsor')} | "
                f"title={_truncate(h.get('ctTitle'), 220)}"
            )
        text = "\n".join(lines)
        return text, ids, text

    def _search_fda_label(self, app_number: str, query: str) -> tuple[str, set[str], str]:
        app = re.sub(r"\s+", "", (app_number or "").upper())
        if not app:
            return "Missing application_number.", set(), ""
        doc = self.fetch_fda_label(app)
        if not doc:
            return f"No openFDA drug label found for {app}.", set(), ""
        terms = [t for t in re.split(r"[\s,;]+", query or "") if len(t) >= 3]
        text = extract_label_snippets(doc, terms)
        return text or f"Empty label text for {app}.", {app}, text

    def _search_hc_noc(self, brand_or_ingredient: str) -> tuple[str, set[str], str]:
        needle = (brand_or_ingredient or "").strip().upper()
        if not needle:
            return "Empty query.", set(), ""
        lines = []
        for brand, uses in self.noc_uses.items():
            if needle in brand:
                for dt, reason in uses[:8]:
                    lines.append(f"{brand} ({dt}): {reason}")
        if not lines:
            return f"No Health Canada NOC indication supplements found for '{brand_or_ingredient}'.", set(), ""
        text = "\n".join(lines[:12])
        return text, set(), text

    def _search_pubmed(self, query: str) -> tuple[str, set[str], str]:
        q = (query or "").strip()
        if not q:
            return "Empty PubMed query.", set(), ""
        articles = self.search_pubmed_api(q)
        if not articles:
            return f"No PubMed articles found for '{q}'.", set(), ""
        lines, ids = [], set()
        for a in articles[:5]:
            pmid = str(a.get("pmid") or "")
            if pmid:
                ids.add(pmid)
            lines.append(
                f"PMID {pmid} ({a.get('journal', '')} {a.get('published', '')}) | "
                f"cites={sorted(a.get('cites') or [])} | title={a.get('title', '')} | "
                f"conclusion={_truncate(a.get('conclusion'), 400)}"
            )
        text = "\n".join(lines)
        return text, ids, text


def _clean_id(val: str | None, allowed_ids: set[str], notes: list[str], field: str) -> str:
    rid = (val or "").strip()
    if not rid:
        return ""
    if rid in allowed_ids:
        return rid
    # Allow matching the base EU number without -00 suffix if the full CTIS number is allowed
    for allowed in allowed_ids:
        if allowed.startswith(rid) or rid.startswith(allowed):
            return allowed
    notes.append(f"{field}: dropped ungrounded id '{rid}'")
    return ""


def _direct_nct_label_citation(evidence_corpus: str, allowed_ids: set[str]) -> tuple[str, str] | None:
    """If an FDA label excerpt in `evidence_corpus` has an exact `[match 'NCT...']` hit,
    return `(application_number, verbatim_snippet)`."""
    ncts = [i for i in allowed_ids if re.fullmatch(r"NCT\d{8}", i)]
    if not ncts or "FDA Label " not in evidence_corpus:
        return None
    for block in evidence_corpus.split("FDA Label ")[1:]:
        app_m = re.match(r"((?:NDA|BLA)\d+)", block)
        if not app_m:
            continue
        app_id = app_m.group(1)
        for nct in ncts:
            hit_m = re.search(rf"\[match '{re.escape(nct)}'\]:\s*([^\n]+)", block, re.I)
            if hit_m:
                raw_line = hit_m.group(1).strip().strip(".")
                pos = raw_line.lower().find(nct.lower())
                start = max(0, pos - 90)
                end = min(len(raw_line), pos + 130)
                return app_id, raw_line[start:end].strip()
    return None


def _quote_cites_trial(quote: str, evidence_corpus: str, allowed_ids: set[str]) -> bool:
    """Reject generic FDA Indications quotes when the label had no trial-identifier match."""
    if "FDA Label " not in evidence_corpus:
        return True
    ncts = [i for i in allowed_ids if re.fullmatch(r"NCT\d{8}", i)]
    if any(n.lower() in quote.lower() for n in ncts):
        return True
    matched_lines = re.findall(r"\[match '[^']+'\]:\s*[^\n]+", evidence_corpus)
    if matched_lines:
        return llm.evidence_found(quote, "\n".join(matched_lines))
    if "no query match; opening excerpt" in evidence_corpus:
        return False
    return True


def validate_verification(raw: dict, allowed_ids: set[str], evidence_corpus: str) -> dict:
    """Deterministic post-validation guardrails: ID grounding, verbatim quote checks, and negative-trial gating."""
    notes: list[str] = []
    raw = raw or {}

    def check_registry(block_name: str) -> dict:
        b = raw.get(block_name) or {}
        status = b.get("status") if b.get("status") in LINK_STATUSES else "Unverified"
        rid = _clean_id(b.get("record_id"), allowed_ids, notes, f"{block_name}.record_id")
        quote = str(b.get("evidence_quote") or "").strip()
        reason = str(b.get("reason") or "").strip()
        if not rid and status != "Unverified":
            notes.append(f"{block_name}: downgraded {status} -> Unverified (no id)")
            status = "Unverified"
        quote_ok = len(quote) >= 8 and llm.evidence_found(quote, evidence_corpus)
        if status == "Verified" and not quote_ok:
            notes.append(f"{block_name}: downgraded Verified -> Possible (quote_not_found)")
            status = "Possible"
        if block_name == "eu_registry" and status == "Verified" and rid:
            m = reg.EU_NUMBER.search(rid)
            if m and int(m[2]) < reg.CTIS_FIRST_SERIAL and rid not in evidence_corpus:
                notes.append("eu_registry: downgraded Verified -> Possible (unchecked_eudract)")
                status = "Possible"
        return {
            "status": status,
            "record_id": rid,
            "evidence_quote": quote,
            "quote_found": quote_ok,
            "reason": reason,
        }

    eu_reg = check_registry("eu_registry")
    ca_reg = check_registry("canada_registry")

    pb = raw.get("results_paper") or {}
    p_status = pb.get("status") if pb.get("status") in LINK_STATUSES else "Unverified"
    pmid = _clean_id(pb.get("pmid"), allowed_ids, notes, "results_paper.pmid")
    met = pb.get("met_primary_endpoint") if pb.get("met_primary_endpoint") in ENDPOINT_STATUSES else "unclear"
    p_quote = str(pb.get("evidence_quote") or "").strip()
    p_quote_ok = len(p_quote) >= 8 and llm.evidence_found(p_quote, evidence_corpus)
    if p_status != "Unverified" and not pmid:
        p_status = "Unverified"
    shared_detected = bool(re.search(r"also reports NCT\d{8}", evidence_corpus))
    shared_paper = bool(pb.get("shared_paper")) or shared_detected
    paper_res = {
        "status": p_status,
        "pmid": pmid,
        "met_primary_endpoint": met,
        "shared_paper": shared_paper,
        "evidence_quote": p_quote,
        "quote_found": p_quote_ok,
        "reason": str(pb.get("reason") or "").strip(),
    }

    ab = raw.get("regulatory_approval") or {}
    a_status = ab.get("status") if ab.get("status") in LINK_STATUSES else "Unverified"
    us_id = _clean_id(ab.get("us_record_id"), allowed_ids, notes, "regulatory_approval.us_record_id")
    eu_id = _clean_id(ab.get("eu_record_id"), allowed_ids, notes, "regulatory_approval.eu_record_id")
    ca_id = _clean_id(ab.get("ca_record_id"), allowed_ids, notes, "regulatory_approval.ca_record_id")
    a_quote = str(ab.get("evidence_quote") or "").strip()
    a_quote_ok = len(a_quote) >= 8 and llm.evidence_found(a_quote, evidence_corpus)
    flags = [str(f) for f in (ab.get("flags") or []) if isinstance(f, str)]

    if met == "no" and "negative_trial" not in flags:
        flags.append("negative_trial")
    if met == "yes" and "negative_trial" in flags:
        flags = [f for f in flags if f != "negative_trial"]
        notes.append("regulatory_approval: cleared contradictory negative_trial flag (met_primary_endpoint=yes)")
    if shared_paper and "shared_paper" not in flags:
        flags.append("shared_paper")

    direct_hit = _direct_nct_label_citation(evidence_corpus, allowed_ids)
    if a_status == "Verified" and not a_quote_ok:
        notes.append("regulatory_approval: downgraded Verified -> Possible (quote_not_found)")
        a_status = "Possible"
    if a_status == "Verified" and not _quote_cites_trial(a_quote, evidence_corpus, allowed_ids):
        notes.append("regulatory_approval: downgraded Verified -> Possible (generic_indication_quote)")
        a_status = "Possible"
    if a_status == "Verified" and not (us_id or eu_id or ca_id):
        notes.append("regulatory_approval: downgraded Verified -> Possible (no grounded product id)")
        a_status = "Possible"
    if direct_hit and met != "no":
        hit_app, hit_quote = direct_hit
        flags = [f for f in flags if f not in ("missing_evidence", "negative_trial")]
        if a_status != "Verified" or us_id != hit_app:
            us_id = hit_app
            a_quote = hit_quote
            a_quote_ok = True
            a_status = "Verified"
            notes.append(f"regulatory_approval: anchored Verified from direct FDA label NCT citation ({hit_app})")
    if "negative_trial" in flags and a_status in ("Verified", "Possible"):
        notes.append(f"regulatory_approval: downgraded {a_status} -> Unverified (negative_trial)")
        a_status = "Unverified"
    if not pmid and a_status == "Possible":
        if "missing_evidence" not in flags:
            flags.append("missing_evidence")
        notes.append("regulatory_approval: downgraded Possible -> Unverified (missing_evidence)")
        a_status = "Unverified"
    if a_status == "Possible" and not (us_id or eu_id or ca_id):
        notes.append("regulatory_approval: downgraded Possible -> Unverified (no grounded product id)")
        a_status = "Unverified"

    approval_res = {
        "status": a_status,
        "us_record_id": us_id,
        "eu_record_id": eu_id,
        "ca_record_id": ca_id,
        "evidence_quote": a_quote,
        "quote_found": a_quote_ok,
        "reason": str(ab.get("reason") or "").strip(),
        "flags": sorted(set(flags)),
    }

    return {
        "eu_registry": eu_reg,
        "canada_registry": ca_reg,
        "results_paper": paper_res,
        "regulatory_approval": approval_res,
        "guardrail_notes": notes,
    }


def estimate_cost_usd(model_id: str, usage: dict[str, int]) -> float | None:
    low = (model_id or "").lower()
    rates = next((v for k, v in MODEL_PRICING.items() if k in low), None)
    if not rates:
        return None
    in_tok = usage.get("inputTokens", 0) + usage.get("cacheWriteInputTokens", 0)
    cache_read = usage.get("cacheReadInputTokens", 0)
    out_tok = usage.get("outputTokens", 0)
    return (in_tok * rates[0] + cache_read * rates[0] * 0.1 + out_tok * rates[1]) / 1_000_000


def input_hash(dossier_text: str, model_id: str, version: str = PROMPT_VERSION) -> str:
    return hashlib.sha256(f"{version}\n{model_id}\n{dossier_text}".encode()).hexdigest()[:16]


class BedrockRegistryAgent:
    """Bounded Bedrock Converse tool-use loop for verifying one trial's regulatory links."""

    def __init__(self, model_id: str, client=None, max_steps: int = MAX_TOOL_STEPS, max_tokens: int = 1500):
        if not model_id:
            raise ValueError("Bedrock model id is empty")
        self.model_id = model_id
        self.max_steps = max_steps
        self.max_tokens = max_tokens
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "bedrock-runtime", config=Config(retries={"mode": "adaptive", "max_attempts": 10}, read_timeout=120)
            )
        return self._client

    def verify(
        self,
        dossier_text: str,
        allowed_ids: set[str],
        evidence_corpus: str,
        executor: ToolExecutor,
    ) -> dict:
        allowed = set(allowed_ids)
        corpus_parts = [evidence_corpus]
        messages = [{"role": "user", "content": [{"text": dossier_text}]}]
        usage: dict[str, int] = {}
        trace: list[dict] = []
        raw_answer: dict | None = None

        for step in range(self.max_steps + 1):
            final_turn = step == self.max_steps
            tool_config: dict = {"tools": TOOLS}
            if final_turn:
                tool_config["toolChoice"] = {"tool": {"name": FINAL_TOOL}}
            resp = self.client.converse(
                modelId=self.model_id,
                system=[{"text": SYSTEM_PROMPT}, {"cachePoint": {"type": "default"}}],
                messages=messages,
                toolConfig=tool_config,
                inferenceConfig={"maxTokens": self.max_tokens, "temperature": 0},
            )
            for k, v in (resp.get("usage") or {}).items():
                if isinstance(v, int):
                    usage[k] = usage.get(k, 0) + v

            msg = resp["output"]["message"]
            messages.append(msg)
            tool_uses = [b["toolUse"] for b in msg.get("content", []) if "toolUse" in b]

            if not tool_uses:
                if final_turn:
                    raise llm.LlmError(f"Agent did not call {FINAL_TOOL} (stopReason={resp.get('stopReason')})")
                messages.append(
                    {
                        "role": "user",
                        "content": [{"text": f"Finish your audit now by calling {FINAL_TOOL}."}],
                    }
                )
                continue

            results_content = []
            for tu in tool_uses:
                if tu["name"] == FINAL_TOOL:
                    raw_answer = tu.get("input") or {}
                    break
                out_text, new_ids, new_ev = executor.run(tu["name"], tu.get("input") or {})
                allowed |= new_ids
                if new_ev:
                    corpus_parts.append(new_ev)
                trace.append(
                    {
                        "tool": tu["name"],
                        "input": tu.get("input") or {},
                        "new_ids": sorted(new_ids),
                        "chars": len(out_text),
                    }
                )
                results_content.append(
                    {
                        "toolResult": {
                            "toolUseId": tu["toolUseId"],
                            "content": [{"text": out_text}],
                        }
                    }
                )

            if raw_answer is not None:
                break
            if results_content:
                messages.append({"role": "user", "content": results_content})

        if raw_answer is None:
            raise llm.LlmError(f"Agent exceeded {self.max_steps} steps without calling {FINAL_TOOL}")

        validated = validate_verification(raw_answer, allowed, "\n\n".join(corpus_parts))
        return {
            "h": input_hash(dossier_text, self.model_id),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model": self.model_id,
            "prompt": PROMPT_VERSION,
            "result": validated,
            "trace": trace,
            "usage": usage,
            "cost_usd": estimate_cost_usd(self.model_id, usage),
        }


def score_against_gold(results: dict[str, dict], gold_rows: list[dict]) -> dict:
    """Compare agent classifications against hand-labeled gold rows across approval, EU, and Canada."""
    totals = {"approval": [0, 0], "eu": [0, 0], "canada": [0, 0]}
    rows = []
    for g in gold_rows:
        nct = g["nct_id"]
        entry = results.get(nct)
        if not entry:
            continue
        res = entry["result"]
        got = {
            "approval": res["regulatory_approval"]["status"],
            "eu": res["eu_registry"]["status"],
            "canada": res["canada_registry"]["status"],
        }
        row = {"nct_id": nct, "drug": g.get("drug", "")}
        for dim in ("approval", "eu", "canada"):
            exp = g[dim]
            ok = got[dim] == exp
            totals[dim][0] += int(ok)
            totals[dim][1] += 1
            row[f"{dim}_expected"] = exp
            row[f"{dim}_got"] = got[dim]
            row[f"{dim}_ok"] = ok
        row["tool_calls"] = len(entry.get("trace") or [])
        row["guardrail_notes"] = entry["result"].get("guardrail_notes") or []
        rows.append(row)
    return {"totals": totals, "rows": rows}

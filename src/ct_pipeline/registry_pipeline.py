"""
DuckDB / S3 pipeline integration for Phase 3 trial-to-registry and trial-to-approval linking.

Mirrors the ICD-10 LLM tier (`llm.py` + `llm_run.py` + `LlmStateMachine`):
  - Reads Phase 3 trials (`PHASE3`, `PHASE2/PHASE3`) from the active curated Parquet snapshot.
  - Caches bulk regulatory reference files, openFDA labels, and CT.gov secondary IDs under
    `reference/regulatory/` in the data bucket so Lambda/CloudShell passes avoid re-downloading.
  - Stores resumable per-trial results (deterministic links + Bedrock verification) in
    `reference/registry_verify_cache.json`, saved every SAVE_EVERY studies.
  - `publish_registry_tables` writes three Parquet tables into the curated snapshot (and Glue):
      * `study_registry_links`   (EU & Canada registry records, unified Verified/Possible/Unverified)
      * `study_approval_links`   (trial-specific regulatory approval + PubMed results paper)
      * `study_drug_products`    (product-level drug identity, modality/target, US/EU/CA approvals)
"""

import csv
import io
import itertools
import json
import logging
import re
import subprocess
import time
import urllib.parse
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from . import publications as pub
from . import registries as reg
from . import registry_agent as agent
from . import treatments
from .build import attach_snapshot
from .config import CURRENT_KEY
from .db import connect
from .drug_names import INACTIVE, DrugNames, key, read_substances
from .fetch import API_BASE_URL
from .reference import http_get
from .storage import Store

logger = logging.getLogger(__name__)

REGISTRY_CACHE_KEY = "reference/registry_verify_cache.json"
REGISTRY_SOURCES_PREFIX = "reference/regulatory/"
SECONDARY_IDS_KEY = "reference/regulatory/phase3_secondary_ids.json"
FDA_LABEL_PREFIX = "reference/regulatory/fda_labels/"

DEFAULT_PHASES = ("PHASE3", "PHASE2/PHASE3")
SNAPSHOT_TABLES = ("studies", "study_text", "study_conditions", "study_interventions", "study_sponsors")
REGISTRY_TABLES = ("study_registry_links", "study_approval_links", "study_drug_products")
APPROVAL_CATALOG_TABLE = "regulatory_approvals"
APPROVAL_TRIAL_LINKS_TABLE = "approval_trial_links"
SAVE_EVERY = 25

HC_PORTAL = "https://recherche-essais-cliniques.canada.ca"
NOC_API = "https://health-products.canada.ca/api/notice-of-compliance"
CTIS = "https://euclinicaltrials.eu"
OPENFDA_LABELS_NCT = "https://api.fda.gov/drug/label.json?search=clinical_studies:NCT*&limit=100"
OPENFDA_LABEL_APP = "https://api.fda.gov/drug/label.json"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
OPENFDA_FILES = "https://download.open.fda.gov/other"
EMA_REPORTS = "https://www.ema.europa.eu/en/documents/report/medicines-output"
NDC_FILES = [f"ndc_listing_{i}.zip" for i in (1, 2, 3)]
BULK_SOURCES = {
    "drugsfda.zip": "https://download.open.fda.gov/drug/drugsfda/drug-drugsfda-0001-of-0001.json.zip",
    "ema.json": f"{EMA_REPORTS}-medicines_json-report_en.json",
    "ema_psusa.json": f"{EMA_REPORTS}-periodic_safety_update_report_single_assessments-output-json-report_en.json",
    "noc.json": f"{NOC_API}/noticeofcompliancemain/?lang=en&type=json",
    "noc_ingredients.json": f"{NOC_API}/medicinalingredient/?lang=en&type=json",
    "noc_brands.json": f"{NOC_API}/drugproduct/?lang=en&type=json",
} | {n: f"{OPENFDA_FILES}/nsde/other-nsde-{i:04}-of-0003.json.zip" for i, n in enumerate(NDC_FILES, 1)}
THESAURUS_URL = "https://evs.nci.nih.gov/ftp1/NCI_Thesaurus/Thesaurus.FLAT.zip"
SUBSTANCES_URL = f"{OPENFDA_FILES}/substance/other-substance-0001-of-0001.json.zip"
REGULATORS = {"FDA": "us", "EMA": "eu", "Health Canada": "ca"}
PRODUCT_MATCH_TIERS = frozenset({"own product", "same drug", "same drug, other form"})

TABLE_SCHEMAS = {
    "study_registry_links": [
        ("nct_id", "VARCHAR"),
        ("region", "VARCHAR"),
        ("source", "VARCHAR"),
        ("record_id", "VARCHAR"),
        ("status", "VARCHAR"),
        ("match_method", "VARCHAR"),
        ("evidence_quote", "VARCHAR"),
        ("reason", "VARCHAR"),
        ("verified_by", "VARCHAR"),
        ("model", "VARCHAR"),
        ("prompt_version", "VARCHAR"),
        ("verified_at", "VARCHAR"),
    ],
    "study_approval_links": [
        ("nct_id", "VARCHAR"),
        ("status", "VARCHAR"),
        ("us_record_id", "VARCHAR"),
        ("eu_record_id", "VARCHAR"),
        ("ca_record_id", "VARCHAR"),
        ("evidence_quote", "VARCHAR"),
        ("reason", "VARCHAR"),
        ("flags", "VARCHAR"),
        ("paper_pmid", "VARCHAR"),
        ("paper_status", "VARCHAR"),
        ("met_primary_endpoint", "VARCHAR"),
        ("shared_paper", "BOOLEAN"),
        ("verified_by", "VARCHAR"),
        ("model", "VARCHAR"),
        ("prompt_version", "VARCHAR"),
        ("verified_at", "VARCHAR"),
    ],
    "study_drug_products": [
        ("nct_id", "VARCHAR"),
        ("name_in_trial", "VARCHAR"),
        ("generic_name", "VARCHAR"),
        ("company_codes", "VARCHAR"),
        ("treatment_type", "VARCHAR"),
        ("acts_on", "VARCHAR"),
        ("match_us", "VARCHAR"),
        ("brand_us", "VARCHAR"),
        ("record_us", "VARCHAR"),
        ("approved_us", "VARCHAR"),
        ("match_eu", "VARCHAR"),
        ("brand_eu", "VARCHAR"),
        ("record_eu", "VARCHAR"),
        ("approved_eu", "VARCHAR"),
        ("match_ca", "VARCHAR"),
        ("brand_ca", "VARCHAR"),
        ("record_ca", "VARCHAR"),
        ("approved_ca", "VARCHAR"),
    ],
    "regulatory_approvals": [
        ("agency", "VARCHAR"),
        ("region", "VARCHAR"),
        ("record_id", "VARCHAR"),
        ("application_type", "VARCHAR"),
        ("submission_class", "VARCHAR"),
        ("is_novel", "BOOLEAN"),
        ("brand_name", "VARCHAR"),
        ("active_ingredients", "VARCHAR"),
        ("sponsor", "VARCHAR"),
        ("approval_date", "VARCHAR"),
        ("approval_year", "INTEGER"),
        ("marketing_status", "VARCHAR"),
        ("url", "VARCHAR"),
    ],
    "approval_trial_links": [
        ("region", "VARCHAR"),
        ("record_id", "VARCHAR"),
        ("nct_id", "VARCHAR"),
        ("source", "VARCHAR"),
        ("evidence_quote", "VARCHAR"),
    ],
}


def _q(path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


# ---------------------------------------------------------------- snapshot reading


def open_phase3_snapshot(store: Store, work: Path, tables=SNAPSHOT_TABLES) -> tuple[dict, object]:
    """Download the active snapshot's study tables into `work/snapshot` and return `(current, con)`."""
    current = store.get_json(CURRENT_KEY)
    if current is None:
        raise RuntimeError("No published snapshot yet (curated/CURRENT.json)")
    for table in tables:
        store.download(current["tables"][table], work / "snapshot" / table / "data.parquet")
    con = connect(work)
    attach_snapshot(con, work / "snapshot", list(tables))
    return current, con


def phase3_targets(con, phases: tuple[str, ...] = DEFAULT_PHASES, completed_only: bool = False) -> list[str]:
    """Return sorted NCT IDs in the target phase groups (default: PHASE3, PHASE2/PHASE3)."""
    status_clause = "AND overall_status = 'COMPLETED'" if completed_only else ""
    rows = con.execute(
        f"SELECT nct_id FROM studies WHERE list_contains(?::VARCHAR[], phase_group) {status_clause} ORDER BY nct_id",
        [list(phases)],
    ).fetchall()
    return [r[0] for r in rows]


def load_study_ps_map(con, nct_ids: list[str], secondary_ids_by_nct: dict[str, list[dict]] | None = None) -> dict:
    """Reconstruct CT.gov-style `protocolSection` dicts directly from the DuckDB snapshot."""
    if not nct_ids:
        return {}
    sec_map = secondary_ids_by_nct or {}
    studies = con.execute(
        """
        SELECT s.nct_id, s.brief_title, s.official_title, s.acronym, s.org_study_id,
               s.overall_status, s.start_date, s.primary_completion_date, s.completion_date,
               s.last_update_post_date, s.phases, s.enrollment_count, s.lead_sponsor_name,
               s.lead_sponsor_class, s.has_results, t.brief_summary
        FROM studies s
        LEFT JOIN study_text t USING (nct_id)
        WHERE s.nct_id IN (SELECT unnest(?::VARCHAR[]))
        """,
        [nct_ids],
    ).fetchall()

    conds: dict[str, list[str]] = {}
    for nct, c in con.execute(
        "SELECT nct_id, condition_name FROM study_conditions WHERE nct_id IN (SELECT unnest(?::VARCHAR[]))",
        [nct_ids],
    ).fetchall():
        if c:
            conds.setdefault(nct, []).append(c)

    intervs: dict[str, list[dict]] = {}
    for nct, itype, name, desc in con.execute(
        "SELECT nct_id, intervention_type, name, description FROM study_interventions "
        "WHERE nct_id IN (SELECT unnest(?::VARCHAR[]))",
        [nct_ids],
    ).fetchall():
        intervs.setdefault(nct, []).append({"type": itype or "", "name": name or "", "description": desc or ""})

    out = {}
    for (
        nct,
        brief,
        official,
        acronym,
        org_id,
        status,
        start_dt,
        prim_dt,
        comp_dt,
        last_upd_dt,
        phases,
        enroll,
        sponsor,
        sponsor_cls,
        has_res,
        summary,
    ) in studies:
        out[nct] = {
            "identificationModule": {
                "nctId": nct,
                "briefTitle": brief or "",
                "officialTitle": official or "",
                "acronym": acronym or "",
                "orgStudyIdInfo": {"id": org_id} if org_id else {},
                "secondaryIdInfos": sec_map.get(nct) or [],
            },
            "statusModule": {
                "overallStatus": status or "",
                "startDateStruct": {"date": str(start_dt)} if start_dt else {},
                "primaryCompletionDateStruct": {"date": str(prim_dt)} if prim_dt else {},
                "completionDateStruct": {"date": str(comp_dt)} if comp_dt else {},
                "lastUpdatePostDateStruct": {"date": str(last_upd_dt)} if last_upd_dt else {},
            },
            "designModule": {
                "phases": list(phases or []),
                "enrollmentInfo": {"count": enroll} if enroll is not None else {},
            },
            "sponsorCollaboratorsModule": {
                "leadSponsor": {"name": sponsor or "", "class": sponsor_cls or ""},
            },
            "conditionsModule": {"conditions": conds.get(nct) or []},
            "armsInterventionsModule": {"interventions": intervs.get(nct) or []},
            "descriptionModule": {"briefSummary": summary or ""},
            "hasResults": bool(has_res),
        }
    return out


# ---------------------------------------------------------------- S3-backed regulatory sources


def fetch_secondary_ids_batch(nct_ids: list[str], batch_size: int = 100) -> dict[str, list[dict]]:
    """Batch-fetch `secondaryIdInfos` (EudraCT, CTIS, secondary protocol IDs) from CT.gov v2 API."""
    out: dict[str, list[dict]] = {}
    for i in range(0, len(nct_ids), batch_size):
        chunk = nct_ids[i : i + batch_size]
        params = urllib.parse.urlencode(
            {"filter.ids": ",".join(chunk), "fields": "NCTId,SecondaryIdInfo", "pageSize": len(chunk)}
        )
        body = http_get(f"{API_BASE_URL}?{params}")
        if not body:
            continue
        page = json.loads(body)
        for s in page.get("studies") or []:
            ident = (s.get("protocolSection") or {}).get("identificationModule") or {}
            nct = ident.get("nctId")
            if nct:
                out[nct] = ident.get("secondaryIdInfos") or []
        time.sleep(0.25)
    return out


def ensure_secondary_ids(
    store: Store, nct_ids: list[str], fetcher: Callable[[list[str]], dict[str, list[dict]]] | None = None
) -> dict[str, list[dict]]:
    """Load cached secondaryIdInfos from S3 and batch-fetch only missing NCTs."""
    cached_map = store.get_json(SECONDARY_IDS_KEY) or {}
    missing = [n for n in nct_ids if n not in cached_map]
    if missing:
        fn = fetcher or fetch_secondary_ids_batch
        fetched = fn(missing)
        for n in missing:
            cached_map[n] = fetched.get(n) or []
        store.put_json(SECONDARY_IDS_KEY, cached_map)
    return cached_map


DEFAULT_SOURCE_TTL_DAYS = 7.0


def _is_fresh(mtime: float | None, max_age_days: float | None) -> bool:
    if max_age_days is None or mtime is None:
        return True
    return (time.time() - mtime) < max_age_days * 86400


def _s3_cached_bytes(
    store: Store,
    local_dir: Path,
    name: str,
    produce: Callable[[], bytes],
    max_age_days: float | None = DEFAULT_SOURCE_TTL_DAYS,
    refresh: bool = False,
) -> bytes:
    """Three-tier cache: local disk -> S3 `reference/regulatory/<name>` -> `produce()`."""
    local = local_dir / name
    if not refresh and local.exists() and _is_fresh(local.stat().st_mtime, max_age_days):
        return local.read_bytes()
    key_name = f"{REGISTRY_SOURCES_PREFIX}{name}"
    if not refresh and _is_fresh(store.get_mtime(key_name), max_age_days):
        cached = store.get_bytes(key_name)
        if cached is not None:
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(cached)
            return cached
    logger.info("Downloading regulatory source %s", name)
    try:
        body = produce()
    except Exception as exc:
        stale = store.get_bytes(key_name)
        if stale is not None:
            logger.warning("Refresh of %s failed (%s); falling back to cached copy", name, exc)
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(stale)
            return stale
        raise
    if not body:
        raise RuntimeError(f"Empty response for regulatory source {name}")
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(body)
    store.upload(local, key_name)
    return body


def _download_fda_nct_labels() -> bytes:
    out, skip = [], 0
    while True:
        page = json.loads(http_get(f"{OPENFDA_LABELS_NCT}&skip={skip}"))
        for r in page["results"]:
            text = " ".join(r.get("clinical_studies", []))
            fda = r.get("openfda", {})
            out.append(
                {
                    "set_id": r["set_id"],
                    "application": (fda.get("application_number") or [""])[0],
                    "applications": list(dict.fromkeys(fda.get("application_number") or [])),
                    "brand": (fda.get("brand_name") or r.get("spl_product_data_elements") or [""])[0][:80],
                    "holder": (fda.get("manufacturer_name") or [""])[0],
                    "effective": r.get("effective_time", ""),
                    "cites": {n: reg.label_excerpt(text, n) for n in sorted(set(reg.NCT.findall(text)))},
                }
            )
        skip += 100
        if skip >= page["meta"]["results"]["total"]:
            return json.dumps(out).encode()
        time.sleep(1.2)


def _download_health_canada_portal(work_dir: Path) -> bytes:
    import html as _html
    import http.cookiejar
    import shutil

    jar_path = work_dir / "hc_cookies.txt"
    has_curl = shutil.which("curl") is not None
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def get(url: str) -> bytes:
        if has_curl:
            cmd = ["curl", "-fsSL", "-m", "120", "-c", str(jar_path), "-b", str(jar_path), url]
            return subprocess.run(cmd, capture_output=True, check=True).stdout
        req = urllib.request.Request(url, headers={"User-Agent": "ct-pipeline/1.0"})
        with opener.open(req, timeout=120) as resp:
            return resp.read()

    page = get(f"{HC_PORTAL}/en/search?page&_format=csv").decode("utf-8", "replace")
    for _ in range(600):
        step = re.search(r"URL=(/en/batch[^\"]*)", _html.unescape(page))
        if not step:
            break
        time.sleep(0.5)
        page = get(HC_PORTAL + step[1]).decode("utf-8", "replace")
    link = re.search(r"/sites/[\w/.-]*views_data_export/[\w/.-]+\.csv", page.replace("\\/", "/"))
    jar_path.unlink(missing_ok=True)
    if not link:
        raise RuntimeError("Health Canada portal export did not produce a CSV link")
    rows = csv.DictReader(io.StringIO(get(HC_PORTAL + link[0]).decode("utf-8-sig")))
    return json.dumps([{k: v for k, v in r.items() if not k.startswith("Contact")} for r in rows]).encode()


def _unzip_json(blob: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        return json.loads(z.read(z.namelist()[0]))


def _national_moieties(names: DrugNames, assessments: list[dict]) -> dict[frozenset, str]:
    out = {}
    for text, url in reg.ema_national_substances(assessments).items():
        uniis, _ = names.resolve({"name": text.replace(";", " / ")})
        out.setdefault(names.moieties(uniis), url)
    return out


def load_regulatory_sources(
    store: Store,
    work_dir: Path,
    max_age_days: float | None = DEFAULT_SOURCE_TTL_DAYS,
    refresh: bool = False,
) -> dict:
    """Load all bulk regulatory reference indexes, caching raw files in S3 `reference/regulatory/`."""
    src_dir = work_dir / "reg_sources"
    src_dir.mkdir(parents=True, exist_ok=True)
    get = lambda name, fn: _s3_cached_bytes(  # noqa: E731
        store, src_dir, name, fn, max_age_days=max_age_days, refresh=refresh
    )

    hc_rows = json.loads(get("health_canada_trials.json", lambda: _download_health_canada_portal(src_dir)))
    labels = {}
    for lab in json.loads(get("fda_labels_nct.json", _download_fda_nct_labels)):
        for n in lab["cites"]:
            labels.setdefault(n, []).append(lab)

    raw = {n: get(n, lambda u=u: http_get(u)) for n, u in BULK_SOURCES.items()}
    drugsfda_docs = _unzip_json(raw["drugsfda.zip"])["results"]
    ndc_docs = [r for n in NDC_FILES for r in _unzip_json(raw[n])["results"]]
    in_drugsfda = {r["application_number"] for r in drugsfda_docs}
    ema_docs = json.loads(raw["ema.json"])["data"]
    psusa_docs = json.loads(raw["ema_psusa.json"])["data"]
    noc_main = json.loads(raw["noc.json"])
    noc_ing = json.loads(raw["noc_ingredients.json"])
    noc_brands = json.loads(raw["noc_brands.json"])

    products = {
        "FDA": reg.fda_products(drugsfda_docs) + reg.fda_listed_biologics(ndc_docs, in_drugsfda),
        "EMA": reg.ema_products(ema_docs),
        "Health Canada": reg.noc_products(noc_main, noc_ing, noc_brands),
    }
    substances = json.loads(
        get("substance_records.json", lambda: json.dumps(read_substances(http_get(SUBSTANCES_URL))).encode())
    )
    thesaurus = treatments.read_thesaurus(get("ncit.zip", lambda: http_get(THESAURUS_URL)))
    names = DrugNames(substances, [p for ps in products.values() for p in ps], thesaurus)
    combo_moieties = {
        p["moieties"] for shelf in products.values() for p in shelf if p.get("moieties") and len(p["moieties"]) >= 2
    }
    return {
        "hc_rows": hc_rows,
        "hc": reg.index_health_canada(hc_rows),
        "labels": labels,
        "names": names,
        "products": products,
        "combo_moieties": combo_moieties,
        "ema_national": _national_moieties(names, psusa_docs),
        "new_uses": reg.noc_new_uses(noc_main, noc_brands),
    }


def make_fda_label_fetcher(store: Store, local_dir: Path) -> Callable[[str], dict | None]:
    """Return a cached fetcher `app_number -> openFDA label dict | None` backed by local disk + S3."""
    mem: dict[str, dict | None] = {}
    lbl_dir = local_dir / "fda_labels"
    lbl_dir.mkdir(parents=True, exist_ok=True)

    def fetch(app_number: str) -> dict | None:
        app = re.sub(r"\s+", "", (app_number or "").upper())
        if not app:
            return None
        if app in mem:
            return mem[app]
        local = lbl_dir / f"{app}.json"
        s3_key = f"{FDA_LABEL_PREFIX}{app}.json"
        if local.exists():
            doc = json.loads(local.read_text(encoding="utf-8"))
            mem[app] = doc or None
            return mem[app]
        doc = store.get_json(s3_key)
        if doc is not None:
            local.write_text(json.dumps(doc), encoding="utf-8")
            mem[app] = doc or None
            return mem[app]
        params = urllib.parse.urlencode({"search": f'openfda.application_number:"{app}"', "limit": 1})
        try:
            body = http_get(f"{OPENFDA_LABEL_APP}?{params}")
            data = json.loads(body) if body else {}
            doc = (data.get("results") or [None])[0]
        except Exception:
            doc = None
        store.put_json(s3_key, doc or {})
        local.write_text(json.dumps(doc or {}), encoding="utf-8")
        mem[app] = doc
        time.sleep(0.3)
        return doc

    return fetch


def fetch_ctis_record(eu_number: str) -> tuple[str, dict] | None:
    for suffix in ("00", "01", "02"):
        number = f"{eu_number}-{suffix}"
        try:
            body = http_get(f"{CTIS}/ctis-public-api/retrieve/{number}")
        except RuntimeError:
            continue
        if body:
            return number, json.loads(body)
    return None


def search_ctis_api(query: str) -> list[dict]:
    import urllib.request

    payload = json.dumps({"pagination": {"page": 1, "size": 5}, "searchCriteria": {"containAll": query}}).encode()
    req = urllib.request.Request(
        f"{CTIS}/ctis-public-api/search",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "ct-aws-db"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read()).get("data") or []
    except Exception:
        return []


def search_pubmed_api(query: str) -> list[dict]:
    try:
        time.sleep(0.4)
        es_params = urllib.parse.urlencode({"db": "pubmed", "term": query, "retmode": "json", "retmax": 5})
        es = json.loads(http_get(f"{EUTILS}/esearch.fcgi?{es_params}"))
        pmids = (es.get("esearchresult") or {}).get("idlist") or []
        if not pmids:
            return []
        time.sleep(0.4)
        xml_body = http_get(
            f"{EUTILS}/efetch.fcgi?{urllib.parse.urlencode({'db': 'pubmed', 'id': ','.join(pmids), 'retmode': 'xml'})}"
        )
        return pub.parse_articles(xml_body)
    except Exception:
        return []


# ---------------------------------------------------------------- deterministic linking


def link_trial_deterministic(
    ps: dict, data: dict, ctis_fetcher: Callable[[str], tuple[str, dict] | None] = fetch_ctis_record
) -> list[dict]:
    """Deterministic trial-to-registry links (EU CTIS, EudraCT, Health Canada portal, FDA NCT labels)."""
    ident = ps["identificationModule"]
    nct_id = ident["nctId"]
    title = ident.get("officialTitle") or ident.get("briefTitle") or ""
    eu = reg.eu_numbers(ident)
    rows = []

    transitioned = set()
    for number in sorted(eu["ctis"]):
        found = ctis_fetcher(number)
        row = {"source": "EU: CTIS", "method": "id", "record_id": number, "check": "not found in CTIS"}
        if found:
            full, d = found
            app = d.get("authorizedApplication") or {}
            details = (app.get("authorizedPartI") or {}).get("trialDetails") or {}
            ids = details.get("clinicalTrialIdentifiers") or {}
            theirs = ((ids.get("secondaryIdentifyingNumbers") or {}).get("nctNumber") or {}).get("number") or ""
            transitioned.add((app.get("eudraCt") or {}).get("eudraCtCode"))
            countries = app.get("memberStatesConcerned") or []
            check = "CTIS names this NCT" if nct_id in theirs else f"CTIS names {theirs or 'no NCT'}"
            sim = f"title words shared {reg.title_similarity(title, ids.get('fullTitle')):.0%}"
            row |= {
                "record_id": full,
                "record_title": ids.get("fullTitle"),
                "record_detail": f"{d.get('ctStatus')}; {', '.join(sorted(c['mscName'] for c in countries))}",
                "record_date": (d.get("decisionDate") or "")[:10],
                "check": f"{check}; {sim}",
            }
        rows.append(row)

    for number in sorted(eu["eudract"]):
        confirmed = "CTIS lists the same EudraCT number" if number in transitioned else "not checked automatically"
        rows.append({"source": "EU: EudraCT register", "method": "id", "record_id": number, "check": confirmed})

    sponsor = (ps.get("sponsorCollaboratorsModule") or {}).get("leadSponsor", {}).get("name")
    protocols = [ident.get("orgStudyIdInfo", {}).get("id")] + [s.get("id") for s in ident.get("secondaryIdInfos") or []]
    study_proto_keys = {k for p in protocols for k in reg.protocol_variants(p)}
    for r, method in reg.health_canada_links({"nct_id": nct_id, "protocols": protocols}, *data["hc"], sponsor=sponsor):
        same = bool(reg.protocol_variants(r.get("Protocol number")) & study_proto_keys)
        sim = f"title words shared {reg.title_similarity(title, r.get('Official protocol title')):.0%}"
        proto_note = "matches" if same else f"differs: {r.get('Protocol number') or ''}"
        rows.append(
            {
                "source": "Health Canada: trial portal",
                "method": method,
                "record_id": r.get("Control number") or r.get("Protocol number") or "",
                "record_title": r.get("Official protocol title") or "",
                "record_detail": f"{r.get('Trial status', '')}; {r.get('Sponsor', '')}; {r.get('Treatment', '')}",
                "record_date": r.get("Approved") or "",
                "check": f"protocol number {proto_note}; {sim}",
            }
        )

    for lab in data["labels"].get(nct_id, []):
        d = lab.get("effective") or ""
        rows.append(
            {
                "source": "FDA: drug label",
                "method": "id",
                "record_id": lab.get("application") or lab.get("set_id") or "",
                "record_title": lab.get("brand") or "",
                "record_detail": lab.get("holder") or "",
                "record_date": f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) >= 8 else "",
                "check": f"label text: ...{lab['cites'].get(nct_id, '')}...",
            }
        )
    return rows


def drug_rows_deterministic(ps: dict, data: dict) -> list[dict]:
    """Deterministic product-level drug identity, modality/target, and US/EU/CA approvals."""
    names, ident = data["names"], ps["identificationModule"]
    nct_id = ident["nctId"]
    labels = data["labels"].get(nct_id, [])
    sponsor = (ps.get("sponsorCollaboratorsModule") or {}).get("leadSponsor", {}).get("name") or ""
    titles = [ident.get("officialTitle"), ident.get("briefTitle")]
    groups = {}
    for x in reg.tested_drugs(ps.get("armsInterventionsModule") or {}):
        uniis, how = names.resolve(x)
        for longer in [] if uniis else reg.expand_abbreviation(x["name"], titles):
            uniis, how = names.resolve({"name": longer})
            if uniis:
                how = f"trial title: {longer}"
                break
        g = groups.setdefault(names.moieties(uniis) or x["name"], {"uniis": uniis, "how": how, "in_trial": []})
        g["in_trial"].append(x)

    # Also synthesize combination-product groups when separate tested-drug interventions
    # match an approved fixed-dose / co-packaged combination (e.g. cagrilintide + semaglutide -> Glemway).
    resolved_groups = [g for g in groups.values() if g["uniis"]]
    if len(resolved_groups) >= 2:
        combo_index = data.get("combo_moieties")
        if combo_index is None:
            combo_index = {
                p["moieties"]
                for r in REGULATORS
                for p in data["products"].get(r, ())
                if p.get("moieties") and len(p["moieties"]) >= 2
            }
        for k in range(2, min(len(resolved_groups), 3) + 1):
            for comb in itertools.combinations(resolved_groups, k):
                c_uniis = tuple(dict.fromkeys(u for g in comb for u in g["uniis"]))
                c_moieties = names.moieties(c_uniis)
                if len(c_moieties) >= 2 and c_moieties not in groups and c_moieties in combo_index:
                    groups[c_moieties] = {
                        "uniis": c_uniis,
                        "how": "trial combination",
                        "in_trial": [x for g in comb for x in g["in_trial"]],
                    }

    label_brands = {key(lab["brand"].split(" ")[0]) for lab in labels if lab.get("brand")}
    cited = {lab["application"] for lab in labels if lab.get("application")}
    rows = []
    for g in groups.values():
        uniis = g["uniis"]
        others = list(dict.fromkeys(o for x in g["in_trial"] for o in x.get("otherNames") or []))
        spelled = {key(n) for n in [x["name"] for x in g["in_trial"]] + others} | label_brands
        kind, acts_on = names.describe(uniis) if uniis else ("", "")
        if kind in ("", treatments.BIOLOGICAL, treatments.NOT_IDENTIFIED):
            trial_text = {"name": g["in_trial"][0]["name"], "otherNames": others + [t for t in titles if t]}
            found = (treatments.type_from_trial(t) for t in (*g["in_trial"], trial_text))
            kind = next((k for k in found if k != treatments.NOT_IDENTIFIED), kind or treatments.NOT_IDENTIFIED)
        row = {
            "treatment_type": kind,
            "acts_on": acts_on,
            "name_in_trial": "; ".join(dict.fromkeys(x["name"] for x in g["in_trial"])),
            "generic_name": " + ".join(names.by_unii[u]["name"].lower() for u in uniis),
            "company_codes": ", ".join(names.company_codes(uniis)[:6]) if len(uniis) == 1 else "",
        }
        shelves = [data["products"][x] for x in REGULATORS]
        found = [names.matches(uniis, shelf, sponsor, spelled) if uniis else [] for shelf in shelves]
        spelled |= {key(p["name"]) for hits in found for p, match in hits if match == "own product"}
        for regulator, c in REGULATORS.items():
            route = reg.named_route(g["in_trial"][0]["name"])
            shelf = data["products"][regulator]
            hits = names.matches(uniis, shelf, sponsor, spelled, cited=cited, route=route) if uniis else []
            if not hits:
                national = data["ema_national"].get(names.moieties(uniis)) if regulator == "EMA" and uniis else None
                row[f"match_{c}"] = "national approvals only" if national else "none found" if uniis else "not searched"
                continue
            p, match = hits[0]
            brands = {}
            for h, m in hits:
                if (m, h["moieties"]) == (match, p["moieties"]) and h["name"]:
                    brands.setdefault(h["name"].upper(), h["approved"])
            brands_list = [
                b if d == p["approved"] or match != "own product" else f"{b} ({d})" for b, d in brands.items()
            ]
            more = f" (+{len(brands_list) - 3} more)" if len(brands_list) > 3 else ""
            covers = " + ".join(names.by_unii[u]["name"].lower() for u in p["substances"])
            status = p.get("status") if p.get("status") in INACTIVE else ""
            row |= {
                f"brand_{c}": ", ".join(brands_list[:3]) + more,
                f"match_{c}": f"{match}: {covers} only" if match == "one component" else match,
                f"approved_{c}": p["approved"] + (f" ({p['date_is']})" if p.get("date_is") else ""),
                f"record_{c}": p["id"] + (f" ({status.lower()})" if status else ""),
            }
        rows.append(row)
    return rows


def paper_row_deterministic(ps: dict, pubmed_search: Callable[[str], list[dict]] = search_pubmed_api) -> dict:
    """Find the primary PubMed results paper for a completed trial."""
    nct_id = ps["identificationModule"]["nctId"]
    articles = pubmed_search(f"{nct_id}[si] OR {nct_id}[tiab]")
    started = (ps.get("statusModule") or {}).get("startDateStruct", {}).get("date") or ""
    results = pub.results_papers(nct_id, articles, {}, started)
    if not results:
        return {"check": "no results paper names this trial in PubMed"}
    a = results[0]
    where = [
        text
        for text, yes in (
            ("NCT number in the abstract", nct_id in a["cites"]),
            ("NCT number indexed by PubMed", nct_id in a["indexed"]),
        )
        if yes
    ]
    also = sorted((a["cites"] | a["indexed"]) - {nct_id})
    if also:
        where.append(f"also reports {', '.join(also)}")
    return {
        "pmid": a["pmid"],
        "paper_title": a["title"],
        "journal": a["journal"],
        "published": a["published"],
        "conclusion": a["conclusion"],
        "check": "; ".join(where),
    }


def needs_bedrock(ps: dict, links: list[dict], drugs: list[dict], include_all: bool = False) -> bool:
    """Return True when Bedrock verification adds value (completed trial with a drug product or registry candidate)."""
    if include_all:
        return True
    if ((ps.get("statusModule") or {}).get("overallStatus") or "").upper() != "COMPLETED":
        return False
    if links:
        return True
    for d in drugs:
        for c in ("us", "eu", "ca"):
            if d.get(f"match_{c}") in PRODUCT_MATCH_TIERS:
                return True
    return False


def deterministic_verification(ps: dict, links: list[dict], drugs: list[dict], paper: dict) -> dict:
    """Produce a uniform 4-block verification result without calling Bedrock (for ongoing or zero-candidate trials)."""
    eu_links = [r for r in links if (r.get("source") or "").startswith("EU")]
    hc_links = [r for r in links if (r.get("source") or "").startswith("Health Canada")]
    fda_links = [r for r in links if (r.get("source") or "").startswith("FDA")]

    def _pick_eu() -> dict:
        ctis_hits = [r for r in eu_links if r.get("source") == "EU: CTIS" and "not found" not in (r.get("check") or "")]
        if ctis_hits:
            r = ctis_hits[0]
            st = "Verified" if "CTIS names this NCT" in (r.get("check") or "") else "Possible"
            return {
                "status": st,
                "record_id": r["record_id"],
                "evidence_quote": r.get("check") or "",
                "reason": "deterministic CTIS match",
            }
        eudract = [r for r in eu_links if r.get("source") == "EU: EudraCT register"]
        if eudract:
            return {
                "status": "Possible",
                "record_id": eudract[0]["record_id"],
                "evidence_quote": "",
                "reason": "EudraCT declared on CT.gov",
            }
        return {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": "no EU registry record"}

    def _pick_ca() -> dict:
        if not hc_links:
            return {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": "no Health Canada record"}
        r = hc_links[0]
        exact = r.get("method") == "id" and "protocol number matches" in (r.get("check") or "")
        return {
            "status": "Verified" if exact else "Possible",
            "record_id": r["record_id"],
            "evidence_quote": r.get("check") or "",
            "reason": f"deterministic HC ({r.get('method')})",
        }

    pmid = str((paper or {}).get("pmid") or "")
    shared = bool(re.search(r"also reports NCT\d{8}", (paper or {}).get("check") or ""))
    paper_res = {
        "status": "Verified" if pmid else "Unverified",
        "pmid": pmid,
        "met_primary_endpoint": "none" if not pmid else "unclear",
        "shared_paper": shared,
        "evidence_quote": "",
        "reason": (paper or {}).get("check") or "not searched (non-completed)",
    }

    if fda_links:
        r = fda_links[0]
        app_res = {
            "status": "Verified",
            "us_record_id": r["record_id"],
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": r.get("check") or "",
            "reason": "deterministic FDA label NCT citation",
            "flags": ["shared_paper"] if shared else [],
        }
    else:
        overall = (ps.get("statusModule") or {}).get("overallStatus") or ""
        reason = (
            f"non-completed trial ({overall}); deterministic linking only"
            if overall != "COMPLETED"
            else "no drug or registry candidates"
        )
        app_res = {
            "status": "Unverified",
            "us_record_id": "",
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": "",
            "reason": reason,
            "flags": ["missing_evidence"],
        }

    return {
        "eu_registry": _pick_eu(),
        "canada_registry": _pick_ca(),
        "results_paper": paper_res,
        "regulatory_approval": app_res,
        "guardrail_notes": [],
    }


# ---------------------------------------------------------------- resumable cloud/CLI pass


def _cached_entry_valid(
    entry: dict | None,
    model_id: str,
    ps: dict | None = None,
    include_all: bool = False,
) -> bool:
    if not entry or entry.get("prompt") != agent.PROMPT_VERSION:
        return False
    if entry.get("verified_by") == "bedrock" and entry.get("model") != model_id:
        return False
    if include_all and entry.get("verified_by") != "bedrock":
        return False
    if ps:
        sm = ps.get("statusModule") or {}
        cur_upd = (sm.get("lastUpdatePostDateStruct") or {}).get("date") or ""
        cur_status = (sm.get("overallStatus") or "").upper()
        if entry.get("last_update") and cur_upd and entry["last_update"] != cur_upd:
            return False
        if (
            entry.get("verified_by") == "deterministic"
            and cur_status == "COMPLETED"
            and entry.get("overall_status")
            and entry["overall_status"] != "COMPLETED"
        ):
            return False
    return True


def run_registry_pass(
    store: Store,
    work: Path,
    model_id: str,
    phases: tuple[str, ...] = DEFAULT_PHASES,
    limit: int | None = None,
    completed_only: bool = False,
    include_all: bool = False,
    deadline: float | None = None,
    agent_factory: Callable[[str], agent.BedrockRegistryAgent] | None = None,
    sources: dict | None = None,
    fetch_fda_label: Callable[[str], dict | None] | None = None,
    ctis_fetcher: Callable[[str], tuple[str, dict] | None] = fetch_ctis_record,
    ctis_searcher: Callable[[str], list[dict]] = search_ctis_api,
    pubmed_searcher: Callable[[str], list[dict]] = search_pubmed_api,
    secondary_id_fetcher: Callable[[list[str]], dict[str, list[dict]]] | None = None,
    refresh_sources: bool = False,
) -> dict:
    """One resumable, time-boxed Phase 3 registry-linking pass backed by S3 `reference/registry_verify_cache.json`."""
    work.mkdir(parents=True, exist_ok=True)
    _, con = open_phase3_snapshot(store, work)
    try:
        nct_ids = phase3_targets(con, phases=phases, completed_only=completed_only)
        if limit:
            nct_ids = nct_ids[:limit]
        sec_map = ensure_secondary_ids(store, nct_ids, fetcher=secondary_id_fetcher)
        ps_map = load_study_ps_map(con, nct_ids, sec_map)
    finally:
        con.close()

    cache: dict[str, dict] = store.get_json(REGISTRY_CACHE_KEY) or {}
    todo = [
        n for n in nct_ids if not _cached_entry_valid(cache.get(n), model_id, ps=ps_map.get(n), include_all=include_all)
    ]
    cached_count = len(nct_ids) - len(todo)

    info = {
        "studies": len(nct_ids),
        "cached": cached_count,
        "processed": 0,
        "bedrock_calls": 0,
        "deterministic_only": 0,
        "failed": 0,
        "usage": {},
        "complete": False,
    }
    if not todo:
        info["remaining"] = 0
        info["complete"] = True
        info["estimated_cost_usd"] = 0.0
        return info

    data = sources if sources is not None else load_regulatory_sources(store, work, refresh=refresh_sources)
    fda_fetcher = fetch_fda_label or make_fda_label_fetcher(store, work)
    runner = (agent_factory or agent.BedrockRegistryAgent)(model_id)
    executor = agent.ToolExecutor(
        hc_rows=data["hc_rows"],
        noc_uses=data["new_uses"],
        fetch_fda_label=fda_fetcher,
        fetch_ctis_record=ctis_fetcher,
        search_ctis_api=ctis_searcher,
        search_pubmed_api=pubmed_searcher,
    )

    since_save = 0
    stopped_early = False
    for nct in todo:
        if deadline is not None and time.monotonic() >= deadline:
            stopped_early = True
            break
        ps = ps_map.get(nct)
        if not ps:
            continue
        try:
            links = link_trial_deterministic(ps, data, ctis_fetcher=ctis_fetcher)
            drugs = drug_rows_deterministic(ps, data)
            use_llm = needs_bedrock(ps, links, drugs, include_all=include_all)
            paper = paper_row_deterministic(ps, pubmed_search=pubmed_searcher) if use_llm else {}
            if use_llm:
                matched_apps = [
                    (d.get("record_us") or "").split(" ")[0]
                    for d in drugs
                    if d.get("record_us") and d.get("match_us") == "own product"
                ]
                fda_labels_by_app = {app: doc for app in dict.fromkeys(matched_apps) if (doc := fda_fetcher(app))}
                dossier, allowed, corpus = agent.build_dossier(
                    ps, links, drugs, paper, fda_labels_by_app=fda_labels_by_app, noc_uses_by_brand=data["new_uses"]
                )
                entry = runner.verify(dossier, allowed, corpus, executor)
                entry["verified_by"] = "bedrock"
                entry["links"] = links
                entry["drugs"] = drugs
                for k, v in (entry.get("usage") or {}).items():
                    if isinstance(v, int):
                        info["usage"][k] = info["usage"].get(k, 0) + v
                info["bedrock_calls"] += 1
            else:
                entry = {
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "model": "",
                    "prompt": agent.PROMPT_VERSION,
                    "verified_by": "deterministic",
                    "result": deterministic_verification(ps, links, drugs, paper),
                    "links": links,
                    "drugs": drugs,
                    "trace": [],
                    "usage": {},
                    "cost_usd": 0.0,
                }
                info["deterministic_only"] += 1
            sm = ps.get("statusModule") or {}
            entry["overall_status"] = (sm.get("overallStatus") or "").upper()
            entry["last_update"] = (sm.get("lastUpdatePostDateStruct") or {}).get("date") or ""
            cache[nct] = entry
            info["processed"] += 1
            since_save += 1
            if since_save >= SAVE_EVERY:
                store.put_json(REGISTRY_CACHE_KEY, cache)
                since_save = 0
        except Exception as exc:
            logger.warning("Registry verify failed for %s: %s", nct, exc)
            info["failed"] += 1

    if since_save > 0:
        store.put_json(REGISTRY_CACHE_KEY, cache)

    info["remaining"] = info["studies"] - info["cached"] - info["processed"]
    info["complete"] = (not stopped_early) and info["failed"] == 0 and info["remaining"] == 0
    info["estimated_cost_usd"] = agent.estimate_cost_usd(model_id, info["usage"]) or 0.0
    return info


# ---------------------------------------------------------------- Parquet publishing


def _write_table(con, table_name: str, rows: list[tuple], out_dir: Path, order_by: str = "nct_id") -> int:
    cols = TABLE_SCHEMAS[table_name]
    ddl = ", ".join(f"{name} {dtype}" for name, dtype in cols)
    con.execute(f"CREATE OR REPLACE TEMP TABLE _reg_tmp ({ddl})")
    if rows:
        placeholders = ", ".join(["?"] * len(cols))
        con.executemany(f"INSERT INTO _reg_tmp VALUES ({placeholders})", rows)
    out = out_dir / table_name / "data.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    con.execute(f"COPY (SELECT * FROM _reg_tmp ORDER BY {order_by}) TO {_q(out)} (FORMAT parquet, COMPRESSION zstd)")
    return len(rows)


def publish_registry_tables(con, cache_entries: dict[str, dict], out_dir: Path) -> dict[str, int]:
    """Write `study_registry_links`, `study_approval_links`, and `study_drug_products` Parquet tables."""
    reg_rows: list[tuple] = []
    app_rows: list[tuple] = []
    drug_rows_out: list[tuple] = []

    valid_ncts = {r[0] for r in con.execute("SELECT nct_id FROM studies").fetchall()}
    for nct in sorted(cache_entries):
        if nct not in valid_ncts:
            continue
        entry = cache_entries[nct] or {}
        res = entry.get("result") or {}
        vby = entry.get("verified_by") or ("bedrock" if entry.get("model") else "deterministic")
        model = entry.get("model") or ""
        prompt = entry.get("prompt") or ""
        at = entry.get("at") or ""

        links = entry.get("links") or []
        eu_links = [r for r in links if (r.get("source") or "").startswith("EU")]
        hc_links = [r for r in links if (r.get("source") or "").startswith("Health Canada")]

        eu = res.get("eu_registry") or {}
        eu_rid = eu.get("record_id") or ""
        eu_src = next((r.get("source") for r in eu_links if r.get("record_id") == eu_rid), "")
        if not eu_src and eu_rid:
            m = reg.EU_NUMBER.search(eu_rid)
            eu_src = "EU: CTIS" if (m and int(m[2]) >= reg.CTIS_FIRST_SERIAL) else "EU: EudraCT register"
        eu_method = next((r.get("method") for r in eu_links if r.get("record_id") == eu_rid), "agent" if eu_rid else "")
        reg_rows.append(
            (
                nct,
                "EU",
                eu_src,
                eu_rid,
                eu.get("status") or "Unverified",
                eu_method,
                eu.get("evidence_quote") or "",
                eu.get("reason") or "",
                vby,
                model,
                prompt,
                at,
            )
        )

        ca = res.get("canada_registry") or {}
        ca_rid = ca.get("record_id") or ""
        ca_method = next((r.get("method") for r in hc_links if r.get("record_id") == ca_rid), "agent" if ca_rid else "")
        reg_rows.append(
            (
                nct,
                "CA",
                "Health Canada: trial portal" if ca_rid else "",
                ca_rid,
                ca.get("status") or "Unverified",
                ca_method,
                ca.get("evidence_quote") or "",
                ca.get("reason") or "",
                vby,
                model,
                prompt,
                at,
            )
        )

        app = res.get("regulatory_approval") or {}
        pap = res.get("results_paper") or {}
        app_rows.append(
            (
                nct,
                app.get("status") or "Unverified",
                app.get("us_record_id") or "",
                app.get("eu_record_id") or "",
                app.get("ca_record_id") or "",
                app.get("evidence_quote") or "",
                app.get("reason") or "",
                ",".join(app.get("flags") or []),
                pap.get("pmid") or "",
                pap.get("status") or "Unverified",
                pap.get("met_primary_endpoint") or "none",
                bool(pap.get("shared_paper")),
                vby,
                model,
                prompt,
                at,
            )
        )

        for d in entry.get("drugs") or []:
            drug_rows_out.append(
                (
                    nct,
                    d.get("name_in_trial") or "",
                    d.get("generic_name") or "",
                    d.get("company_codes") or "",
                    d.get("treatment_type") or "",
                    d.get("acts_on") or "",
                    d.get("match_us") or "",
                    d.get("brand_us") or "",
                    d.get("record_us") or "",
                    d.get("approved_us") or "",
                    d.get("match_eu") or "",
                    d.get("brand_eu") or "",
                    d.get("record_eu") or "",
                    d.get("approved_eu") or "",
                    d.get("match_ca") or "",
                    d.get("brand_ca") or "",
                    d.get("record_ca") or "",
                    d.get("approved_ca") or "",
                )
            )

    return {
        "study_registry_links": _write_table(con, "study_registry_links", reg_rows, out_dir),
        "study_approval_links": _write_table(con, "study_approval_links", app_rows, out_dir),
        "study_drug_products": _write_table(con, "study_drug_products", drug_rows_out, out_dir),
    }


def _year_int(iso: str) -> int | None:
    if iso and len(iso) >= 4 and iso[:4].isdigit():
        return int(iso[:4])
    return None


def build_regulatory_approvals_rows(
    drugsfda_docs: list[dict] | None = None,
    ema_docs: list[dict] | None = None,
    noc_main: list[dict] | None = None,
    noc_ing: list[dict] | None = None,
    noc_brands: list[dict] | None = None,
) -> list[tuple]:
    """Build one catalog row per original drug approval across FDA (NDA/BLA), EMA (EPAR), and Health Canada (NDS)."""
    rows: list[tuple] = []

    for r in drugsfda_docs or ():
        number = (r.get("application_number") or "").strip()
        if not (number.startswith("NDA") or number.startswith("BLA")):
            continue
        orig_subs = [
            s
            for s in (r.get("submissions") or ())
            if s.get("submission_type") == "ORIG"
            and s.get("submission_status") == "AP"
            and s.get("submission_status_date")
        ]
        if not orig_subs:
            continue
        earliest = min(orig_subs, key=lambda s: s["submission_status_date"])
        approved = reg.iso_date(earliest["submission_status_date"])
        sub_class = (earliest.get("submission_class_code") or "").strip().upper()
        app_type = "BLA" if number.startswith("BLA") else "NDA"
        is_novel = sub_class == "TYPE 1"
        prods = sorted(r.get("products") or (), key=lambda p: p.get("marketing_status") not in reg.ON_MARKET)
        brands = sorted({(p.get("brand_name") or "").strip() for p in prods if (p.get("brand_name") or "").strip()})
        ings = sorted(
            {
                (i.get("name") or "").strip()
                for p in prods
                for i in (p.get("active_ingredients") or ())
                if (i.get("name") or "").strip()
            }
        )
        mstatus = next(((p.get("marketing_status") or "").strip() for p in prods if p.get("marketing_status")), "")
        url = "https://www.accessdata.fda.gov/scripts/cder/daf/index.cfm?event=overview.process&ApplNo=" + re.sub(
            r"\D", "", number
        )
        rows.append(
            (
                "FDA",
                "US",
                number,
                app_type,
                sub_class,
                is_novel,
                "; ".join(brands),
                "; ".join(ings),
                (r.get("sponsor_name") or "").strip(),
                approved,
                _year_int(approved),
                mstatus,
                url,
            )
        )

    for m in ema_docs or ():
        d = (m.get("marketing_authorisation_date") or "").strip()
        if m.get("category") != "Human" or not re.fullmatch(r"\d\d/\d\d/\d{4}", d):
            continue
        number = (m.get("ema_product_number") or "").strip()
        if not number:
            continue
        approved = f"{d[6:]}-{d[3:5]}-{d[:2]}"
        is_generic = str(m.get("generic") or "").strip().lower() == "yes"
        is_biosimilar = str(m.get("biosimilar") or "").strip().lower() == "yes"
        sub_class = "Biosimilar" if is_biosimilar else ("Generic" if is_generic else "New Medicine")
        is_novel = not (is_generic or is_biosimilar)
        ings = "; ".join(sorted({x.strip() for x in (m.get("active_substance") or "").split(";") if x.strip()}))
        rows.append(
            (
                "EMA",
                "EU",
                number,
                "EPAR",
                sub_class,
                is_novel,
                (m.get("name_of_medicine") or "").strip(),
                ings,
                (m.get("marketing_authorisation_developer_applicant_holder") or "").strip(),
                approved,
                _year_int(approved),
                (m.get("medicine_status") or "").strip(),
                (m.get("medicine_url") or "").strip(),
            )
        )

    if noc_main:
        ing_by_noc: dict[str, set[str]] = {}
        for i in noc_ing or ():
            num = str(i.get("noc_number") or "").strip()
            name = (i.get("noc_pi_medic_ingr_name") or "").strip()
            if num and name:
                ing_by_noc.setdefault(num, set()).add(name)
        brand_by_noc: dict[str, set[str]] = {}
        for b in noc_brands or ():
            num = str(b.get("noc_number") or "").strip()
            name = (b.get("noc_br_brandname") or "").strip()
            if num and name:
                brand_by_noc.setdefault(num, set()).add(name)
        seen_noc: set[str] = set()
        for n in noc_main:
            if n.get("noc_on_submission_type") != "New Drug Submission (NDS)":
                continue
            num = str(n.get("noc_number") or "").strip()
            if not num or num in seen_noc:
                continue
            seen_noc.add(num)
            approved = (n.get("noc_date") or "").strip()[:10]
            rows.append(
                (
                    "Health Canada",
                    "CA",
                    num,
                    "NDS",
                    "NDS",
                    False,
                    "; ".join(sorted(brand_by_noc.get(num, ()))),
                    "; ".join(sorted(ing_by_noc.get(num, ()))),
                    (n.get("noc_manufacturer_name") or "").strip(),
                    approved,
                    _year_int(approved),
                    "",
                    f"https://health-products.canada.ca/noc-ac/nocInfo?no={num}&lang=eng",
                )
            )

    return rows


def publish_regulatory_approvals(
    con,
    store: Store,
    work_dir: Path,
    out_dir: Path,
    allow_download: bool = False,
    refresh: bool = False,
) -> int | None:
    """Write `regulatory_approvals/data.parquet` from S3-cached (or downloaded) FDA/EMA/HC bulk catalogs.

    Returns the row count written, or `None` if no bulk catalog files are available and `allow_download` is False.
    """
    needed = ("drugsfda.zip", "ema.json", "noc.json", "noc_ingredients.json", "noc_brands.json")
    src_dir = work_dir / "reg_sources"

    def _load(name: str) -> bytes | None:
        if allow_download or refresh:
            return _s3_cached_bytes(store, src_dir, name, lambda n=name: http_get(BULK_SOURCES[n]), refresh=refresh)
        local = src_dir / name
        if local.exists():
            return local.read_bytes()
        return store.get_bytes(f"{REGISTRY_SOURCES_PREFIX}{name}")

    blobs = {name: _load(name) for name in needed}
    if not any(blobs.values()):
        return None

    drugsfda_docs = _unzip_json(blobs["drugsfda.zip"])["results"] if blobs["drugsfda.zip"] else []
    ema_docs = json.loads(blobs["ema.json"])["data"] if blobs["ema.json"] else []
    noc_main = json.loads(blobs["noc.json"]) if blobs["noc.json"] else []
    noc_ing = json.loads(blobs["noc_ingredients.json"]) if blobs["noc_ingredients.json"] else []
    noc_brands = json.loads(blobs["noc_brands.json"]) if blobs["noc_brands.json"] else []

    rows = build_regulatory_approvals_rows(drugsfda_docs, ema_docs, noc_main, noc_ing, noc_brands)
    return _write_table(con, APPROVAL_CATALOG_TABLE, rows, out_dir, order_by="region, approval_date DESC, record_id")


def build_approval_trial_links_rows(fda_nct_labels: list[dict] | None = None) -> list[tuple]:
    """Build deterministic many-to-many `(region, record_id, nct_id, source, evidence_quote)` rows
    directly from OpenFDA drug-label Section 14 NCT citations."""
    best: dict[tuple[str, str, str], tuple[str, str]] = {}
    for lab in fda_nct_labels or ():
        apps = lab.get("applications") or ([lab["application"]] if lab.get("application") else [])
        cites = lab.get("cites") or {}
        eff = str(lab.get("effective") or "")
        for raw_app in apps:
            app = str(raw_app or "").strip().upper()
            if not app.startswith(("NDA", "BLA")):
                continue
            for nct_id, excerpt in cites.items():
                nct = str(nct_id or "").strip().upper()
                if not re.fullmatch(r"NCT\d{8}", nct):
                    continue
                quote = str(excerpt or "").strip()
                key_t = ("US", app, nct)
                prev = best.get(key_t)
                if prev is None or (eff, len(quote)) > (prev[0], len(prev[1])):
                    best[key_t] = (eff, quote)
    return [
        (region, record_id, nct_id, "FDA: drug label", quote)
        for (region, record_id, nct_id), (_, quote) in sorted(best.items())
    ]


def publish_approval_trial_links(
    con,
    store: Store,
    work_dir: Path,
    out_dir: Path,
    allow_download: bool = False,
    refresh: bool = False,
) -> int | None:
    """Write `approval_trial_links/data.parquet` from cached (or freshly downloaded) `fda_labels_nct.json`."""
    src_dir = work_dir / "reg_sources"
    name = "fda_labels_nct.json"
    if allow_download or refresh:
        blob = _s3_cached_bytes(store, src_dir, name, _download_fda_nct_labels, refresh=refresh)
    else:
        local = src_dir / name
        blob = local.read_bytes() if local.exists() else store.get_bytes(f"{REGISTRY_SOURCES_PREFIX}{name}")
    if not blob:
        return None
    labels = json.loads(blob)
    rows = build_approval_trial_links_rows(labels)
    return _write_table(con, APPROVAL_TRIAL_LINKS_TABLE, rows, out_dir, order_by="region, record_id, nct_id")


def enrich_studies_generic_names(con, out_dir: Path) -> None:
    """Add or refresh `generic_names` ('; '-joined distinct generic drug names) on `studies/data.parquet`."""
    studies_p = out_dir / "studies" / "data.parquet"
    drugs_p = out_dir / "study_drug_products" / "data.parquet"
    if not studies_p.exists() or not drugs_p.exists():
        return
    cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({_q(studies_p)})").fetchall()]
    base = "s.* EXCLUDE (generic_names)" if "generic_names" in cols else "s.*"
    tmp_p = out_dir / "studies" / "data.tmp.parquet"
    con.execute(f"""
        COPY (
            WITH agg AS (
                SELECT
                    nct_id,
                    string_agg(DISTINCT generic_name, '; ' ORDER BY generic_name) AS generic_names
                FROM read_parquet({_q(drugs_p)})
                WHERE generic_name IS NOT NULL AND trim(generic_name) <> ''
                GROUP BY nct_id
            )
            SELECT {base}, agg.generic_names
            FROM read_parquet({_q(studies_p)}) s
            LEFT JOIN agg USING (nct_id)
            ORDER BY s.nct_id
        ) TO {_q(tmp_p)} (FORMAT parquet, COMPRESSION zstd)
    """)
    tmp_p.replace(studies_p)

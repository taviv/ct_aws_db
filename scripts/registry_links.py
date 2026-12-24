#!/usr/bin/env python3
"""
Pilot: link completed Phase 3 trials to FDA, Health Canada and EU records and write sheets for hand validation.
review.html and review.csv have one row per trial; links.csv (registry records of the trial), drugs.csv (each
tested drug's names and brands) and papers.csv (the PubMed results paper) hold the details.

  python scripts/registry_links.py                    # seeded random sample of 10 trials started 2016+
  python scripts/registry_links.py --ids NCT03504397,NCT04246047
  python scripts/registry_links.py --approved         # only drugs approved in the US, EU or Canada

The sample is drawn from company-sponsored trials registered as Phase 3 only (not Phase 2/3) with at least 300
participants, to leave out small exploratory studies; approval status plays no part. It is stratified so that
every kind of link gets tested: 2 trials each with a EudraCT number, an EU CT number, a Health Canada portal
record and an FDA label citation, plus 2 drug trials with none of these. It is not an estimate of coverage.
With --approved it is 10 trials whose own drug or vaccine was approved, spread over the types of treatment.
Uses public sources only (no AWS); downloads are cached in <out>/cache.
"""

import argparse
import csv
import functools
import html
import io
import json
import random
import re
import subprocess
import sys
import time
import urllib.parse
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ct_pipeline import publications as pub  # noqa: E402
from ct_pipeline import registries as reg  # noqa: E402
from ct_pipeline import treatments  # noqa: E402
from ct_pipeline.drug_names import INACTIVE, DrugNames, key, read_substances  # noqa: E402
from ct_pipeline.fetch import API_BASE_URL  # noqa: E402
from ct_pipeline.reference import http_get  # noqa: E402

HC_PORTAL = "https://recherche-essais-cliniques.canada.ca"
NOC_API = "https://health-products.canada.ca/api/notice-of-compliance"
CTIS = "https://euclinicaltrials.eu"
OPENFDA_LABELS = "https://api.fda.gov/drug/label.json?search=clinical_studies:NCT*&limit=100"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
OPENFDA_FILES = "https://download.open.fda.gov/other"
EMA_REPORTS = "https://www.ema.europa.eu/en/documents/report/medicines-output"
NDC_FILES = [f"ndc_listing_{i}.zip" for i in (1, 2, 3)]
SOURCES = {
    "drugsfda.zip": "https://download.open.fda.gov/drug/drugsfda/drug-drugsfda-0001-of-0001.json.zip",
    "ema.json": f"{EMA_REPORTS}-medicines_json-report_en.json",
    "ema_psusa.json": f"{EMA_REPORTS}-periodic_safety_update_report_single_assessments-output-json-report_en.json",
    "noc.json": f"{NOC_API}/noticeofcompliancemain/?lang=en&type=json",
    "noc_ingredients.json": f"{NOC_API}/medicinalingredient/?lang=en&type=json",
    "noc_brands.json": f"{NOC_API}/drugproduct/?lang=en&type=json",
} | {n: f"{OPENFDA_FILES}/nsde/other-nsde-{i:04}-of-0003.json.zip" for i, n in enumerate(NDC_FILES, 1)}
THESAURUS = "https://evs.nci.nih.gov/ftp1/NCI_Thesaurus/Thesaurus.FLAT.zip"
DAILYMED = "https://dailymed.nlm.nih.gov/dailymed"
SUBSTANCES = f"{OPENFDA_FILES}/substance/other-substance-0001-of-0001.json.zip"
STRATA = ("EudraCT number", "EU CT number", "Health Canada record", "FDA label citation", "no registry id")
TRIAL = [
    "row",
    "nct_id",
    "trial_title",
    "trial_sponsor",
    "phase",
    "participants",
    "trial_start",
    "trial_completed",
    "sampled_for",
]
VERDICT = ["your_verdict", "your_notes"]
REVIEWER_FIELDS = ["type_ok", "drug_ok", "approvals_ok", "records_ok", "paper_ok", "your_notes"]
REVIEW_FIELDS = TRIAL + [
    "treatment_type", "acts_on", "drug_in_trial", "generic_name", "company_codes",
    "approval_us", "approval_eu", "approval_canada", "approval_for_this_trial_us", "approval_for_this_trial_canada",
    "eu_record", "health_canada_record", "fda_label", "pmid", "paper", "conclusion", "paper_check",
    *REVIEWER_FIELDS,
]  # fmt: skip
LINK_FIELDS = (
    TRIAL + ["source", "method", "record_id", "record_title", "record_detail", "record_date", "check", "url"] + VERDICT
)
REGULATORS = {"FDA": "us", "EMA": "eu", "Health Canada": "ca"}
PAPER_FIELDS = TRIAL + [
    "pmid", "paper_title", "journal", "published", "conclusion", "check", "other_result_pmids", "other_pmids",
    "results_on_ctgov", "url", "doi", *VERDICT,
]  # fmt: skip
DRUG_FIELDS = (
    TRIAL
    + [
        "name_in_trial",
        "other_names_in_trial",
        "treatment_type",
        "acts_on",
        "generic_name",
        "unii",
        "company_codes",
        "found_by",
    ]
    + [f"{field}_{c}" for c in REGULATORS.values() for field in ("brand", "match", "approved", "record", "url")]
    + ["trial_use_us", "trial_use_ca"]
    + VERDICT
)


PHASE3_FIELDS = (
    "IdentificationModule", "StatusModule", "SponsorCollaboratorsModule", "ArmsInterventionsModule",
    "DesignModule", "ConditionsModule", "ReferencesModule", "HasResults",
)  # fmt: skip


def cached(cache: Path, name: str, produce) -> bytes:
    path = cache / name
    if not path.exists():
        print(f"downloading {name}", file=sys.stderr)
        body = produce()
        if not body:
            sys.exit(f"No data for {name}")
        path.write_bytes(body)
    return path.read_bytes()


def completed_phase3(start_year: int) -> bytes:
    query = (
        "AREA[Phase]PHASE3 AND AREA[OverallStatus]COMPLETED AND AREA[StudyType]INTERVENTIONAL "
        f"AND AREA[StartDate]RANGE[{start_year}-01-01,MAX]"
    )
    studies, token = [], None
    while True:
        params = {"query.term": query, "pageSize": 1000} | ({"pageToken": token} if token else {})
        params["fields"] = ",".join(PHASE3_FIELDS)
        page = json.loads(http_get(f"{API_BASE_URL}?{urllib.parse.urlencode(params)}"))
        studies += [s["protocolSection"] | {"hasResults": s.get("hasResults", False)} for s in page["studies"]]
        token = page.get("nextPageToken")
        if not token:
            return json.dumps(studies).encode()
        time.sleep(0.5)


def fda_labels() -> bytes:
    """Labels whose clinical-studies section cites an NCT number, trimmed to an excerpt per citation."""
    out, skip = [], 0
    while True:
        page = json.loads(http_get(f"{OPENFDA_LABELS}&skip={skip}"))
        for r in page["results"]:
            text = " ".join(r.get("clinical_studies", []))
            fda = r.get("openfda", {})
            out.append(
                {
                    "set_id": r["set_id"],
                    "application": (fda.get("application_number") or [""])[0],
                    "brand": (fda.get("brand_name") or r.get("spl_product_data_elements") or [""])[0][:80],
                    "holder": (fda.get("manufacturer_name") or [""])[0],
                    "effective": r.get("effective_time", ""),
                    "cites": {n: reg.label_excerpt(text, n) for n in sorted(set(reg.NCT.findall(text)))},
                }
            )
        skip += 100
        if skip >= page["meta"]["results"]["total"]:
            return json.dumps(out).encode()
        time.sleep(1.5)


def health_canada_csv(cache: Path) -> bytes:
    """The portal exports through a cookie-bound batch: follow its refresh pages until it links the file."""
    jar = cache / "hc_cookies.txt"

    def get(url):
        cmd = ["curl", "-fsSL", "-m", "120", "-c", str(jar), "-b", str(jar), url]
        return subprocess.run(cmd, capture_output=True, check=True).stdout

    page = get(f"{HC_PORTAL}/en/search?page&_format=csv").decode("utf-8", "replace")
    for _ in range(600):
        step = re.search(r"URL=(/en/batch[^\"]*)", html.unescape(page))
        if not step:
            break
        time.sleep(0.5)
        page = get(HC_PORTAL + step[1]).decode("utf-8", "replace")
    link = re.search(r"/sites/[\w/.-]*views_data_export/[\w/.-]+\.csv", page.replace("\\/", "/"))
    jar.unlink(missing_ok=True)
    if not link:
        sys.exit("The Health Canada portal export did not produce a file")
    rows = csv.DictReader(io.StringIO(get(HC_PORTAL + link[0]).decode("utf-8-sig")))
    return json.dumps([{k: v for k, v in r.items() if not k.startswith("Contact")} for r in rows]).encode()


def health_canada_url(control_number: str, nct_id: str) -> str:
    """The record's own page; its address ends in a condition slug that only the search page gives."""
    search = f"{HC_PORTAL}/en/search?search_api_fulltext={urllib.parse.quote(control_number or nct_id)}"
    page = (http_get(search) or b"").decode("utf-8", "replace") if control_number else ""
    link = re.search(rf'href="(/en/clinical-trial/{re.escape(control_number)}-[^"]*)"', page)
    return HC_PORTAL + html.unescape(link[1]) if link else search


def ctis_record(eu_number: str) -> tuple[str, dict] | None:
    """The CTIS record under its latest resubmission suffix (-00 unless the trial was resubmitted)."""
    for suffix in ("00", "01", "02"):
        number = f"{eu_number}-{suffix}"
        try:
            body = http_get(f"{CTIS}/ctis-public-api/retrieve/{number}")
        except RuntimeError:
            continue
        if body:
            return number, json.loads(body)
    return None


def similarity_note(a: str, b: str) -> str:
    return f"title words shared {reg.title_similarity(a, b):.0%}"


def link_trial(ps: dict, data: dict) -> list[dict]:
    ident = ps["identificationModule"]
    nct_id = ident["nctId"]
    title = ident.get("officialTitle") or ident.get("briefTitle")
    eu = reg.eu_numbers(ident)
    rows = []

    transitioned = set()
    for number in sorted(eu["ctis"]):
        found = ctis_record(number)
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
            row |= {
                "record_id": full,
                "record_title": ids.get("fullTitle"),
                "record_detail": f"{d.get('ctStatus')}; {', '.join(sorted(c['mscName'] for c in countries))}",
                "record_date": (d.get("decisionDate") or "")[:10],
                "check": f"{check}; {similarity_note(title, ids.get('fullTitle'))}",
                "url": f"{CTIS}/ctis-public/view/{full}",
            }
        rows.append(row)
    for number in sorted(eu["eudract"]):
        confirmed = "CTIS lists the same EudraCT number" if number in transitioned else "not checked automatically"
        rows.append(
            {
                "source": "EU: EudraCT register",
                "method": "id",
                "record_id": number,
                "check": confirmed,
                "url": f"https://www.clinicaltrialsregister.eu/ctr-search/search?query={number}",
            }
        )

    sponsor = (ps.get("sponsorCollaboratorsModule") or {}).get("leadSponsor", {}).get("name")
    protocols = [ident.get("orgStudyIdInfo", {}).get("id")] + [s.get("id") for s in ident.get("secondaryIdInfos", [])]
    study_proto_keys = {k for p in protocols for k in reg.protocol_variants(p)}
    for r, method in reg.health_canada_links({"nct_id": nct_id, "protocols": protocols}, *data["hc"], sponsor=sponsor):
        same = bool(reg.protocol_variants(r["Protocol number"]) & study_proto_keys)
        rows.append(
            {
                "source": "Health Canada: trial portal",
                "method": method,
                "record_id": r["Control number"] or r["Protocol number"],
                "record_title": r["Official protocol title"],
                "record_detail": f"{r['Trial status']}; {r['Sponsor']}; {r['Treatment']}",
                "record_date": r["Approved"],
                "check": f"protocol number {'matches' if same else 'differs: ' + r['Protocol number']}; "
                + similarity_note(title, r["Official protocol title"]),
                "url": health_canada_url(r["Control number"], nct_id),
            }
        )

    for lab in data["labels"].get(nct_id, []):
        d = lab["effective"]
        rows.append(
            {
                "source": "FDA: drug label",
                "method": "id",
                "record_id": lab["application"] or lab["set_id"],
                "record_title": lab["brand"],
                "record_detail": lab["holder"],
                "record_date": f"{d[:4]}-{d[4:6]}-{d[6:8]}" if d else "",
                "check": f"label text: ...{lab['cites'][nct_id]}...",
                "url": f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={lab['set_id']}",
            }
        )

    return rows


def drug_rows(ps: dict, data: dict) -> list[dict]:
    """One row per distinct drug tested, with its brands and first approval per regulator."""
    names, ident = data["names"], ps["identificationModule"]
    nct_id = ident["nctId"]
    labels = data["labels"].get(nct_id, [])
    sponsor = ps["sponsorCollaboratorsModule"]["leadSponsor"]["name"]
    titles = [ident.get("officialTitle"), ident.get("briefTitle")]
    groups = {}
    for x in reg.tested_drugs(ps.get("armsInterventionsModule", {})):
        uniis, how = names.resolve(x)
        for longer in [] if uniis else reg.expand_abbreviation(x["name"], titles):
            uniis, how = names.resolve({"name": longer})
            if uniis:
                how = f"trial title: {longer}"
                break
        g = groups.setdefault(names.moieties(uniis) or x["name"], {"uniis": uniis, "how": how, "in_trial": []})
        g["in_trial"].append(x)
    label_brands = {key(lab["brand"].split(" ")[0]) for lab in labels}
    cited = {lab["application"] for lab in labels}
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
            "other_names_in_trial": "; ".join(others),
            "generic_name": " + ".join(names.by_unii[u]["name"].lower() for u in uniis),
            "unii": " + ".join(uniis),
            "company_codes": ", ".join(names.company_codes(uniis)[:6]) if len(uniis) == 1 else "",
            "found_by": g["how"],
        }
        shelves = [data["products"][x] for x in REGULATORS]
        found = [names.matches(uniis, shelf, sponsor, spelled) if uniis else [] for shelf in shelves]
        # FDA's list of vaccines has no company, so a brand that is the trial's own elsewhere counts here too
        spelled |= {key(p["name"]) for hits in found for p, match in hits if match == "own product"}
        for regulator, c in REGULATORS.items():
            route = reg.named_route(g["in_trial"][0]["name"])
            shelf = data["products"][regulator]
            hits = names.matches(uniis, shelf, sponsor, spelled, cited=cited, route=route) if uniis else []
            if not hits:
                national = data["ema_national"].get(names.moieties(uniis)) if regulator == "EMA" and uniis else None
                row[f"match_{c}"] = "national approvals only" if national else "none found" if uniis else "not searched"
                row[f"url_{c}"] = national
                continue
            p, match = hits[0]
            brands = {}
            for h, m in hits:
                if (m, h["moieties"]) == (match, p["moieties"]) and h["name"]:
                    brands.setdefault(h["name"].upper(), h["approved"])
            brands = [b if d == p["approved"] or match != "own product" else f"{b} ({d})" for b, d in brands.items()]
            more = f" (+{len(brands) - 3} more)" if len(brands) > 3 else ""
            covers = " + ".join(names.by_unii[u]["name"].lower() for u in p["substances"])
            status = p.get("status") if p.get("status") in INACTIVE else ""
            row |= {
                f"brand_{c}": ", ".join(brands[:3]) + more,
                f"match_{c}": f"{match}: {covers} only" if match == "one component" else match,
                f"approved_{c}": p["approved"] + (f" ({p['date_is']})" if p.get("date_is") else ""),
                f"record_{c}": p["id"] + (f" ({status.lower()})" if status else ""),
                f"url_{c}": p["url"],
                f"own_{c}": [h for h, m in hits if m == "own product"],
            }
        rows.append(row)
    return rows


@functools.cache
def label_first_citing(set_id: str, nct_id: str) -> str | None:
    """Date of the first published version of an FDA label that cites the trial; assumes later ones still do."""
    versions = json.loads(http_get(f"{DAILYMED}/services/v2/spls/{set_id}/history.json?pagesize=100"))
    history = sorted((v["spl_version"], v["published_date"]) for v in versions["data"]["history"])

    def cites(version: int) -> bool:
        time.sleep(0.3)
        body = http_get(f"{DAILYMED}/getFile.cfm?setid={set_id}&type=zip&version={version}")
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            return any(nct_id.encode() in z.read(n) for n in z.namelist() if n.endswith(".xml"))

    low, high = 0, len(history) - 1
    if not history or not cites(history[high][0]):
        return None
    while low < high:
        middle = (low + high) // 2
        low, high = (low, middle) if cites(history[middle][0]) else (middle + 1, high)
    return time.strftime("%Y-%m-%d", time.strptime(history[low][1], "%b %d, %Y"))


def add_trial_uses(ps: dict, rows: list[dict], data: dict) -> None:
    """The approval that this trial could have led to, as opposed to the drug's first one."""
    nct_id = ps["identificationModule"]["nctId"]
    done = ps["statusModule"].get("primaryCompletionDateStruct", {}).get("date", "")
    conditions = ps.get("conditionsModule", {}).get("conditions", [])
    for row in rows:
        us, ca = row.get("own_us"), row.get("own_ca")
        if us:
            ids = {p["id"] for p in us}
            cited_in = {x["set_id"] for x in data["labels"].get(nct_id, []) if x["application"] in ids}
            since = min(filter(None, (label_first_citing(s, nct_id) for s in cited_in)), default=None)
            row["trial_use_us"] = reg.us_trial_use(us, done, since)
        if ca:
            brands = {(p["name"] or "").upper() for p in ca} - {""}
            uses = {
                u
                for b, found in data["new_uses"].items()
                for u in found
                if any(f"{b} ".startswith(f"{x} ") for x in brands)
            }
            row["trial_use_ca"] = reg.canada_trial_use(ca, sorted(uses), conditions, done)


def pubmed(tool: str, **params) -> bytes:
    time.sleep(0.4)  # NCBI allows 3 requests a second without a key
    return http_get(f"{EUTILS}/{tool}.fcgi?{urllib.parse.urlencode({'db': 'pubmed', **params})}")


def paper_row(ps: dict) -> dict:
    """The main results paper of a trial, or a row saying none was found."""
    nct_id = ps["identificationModule"]["nctId"]
    listed = pub.listed_pmids(ps.get("referencesModule", {}))
    search = json.loads(pubmed("esearch", term=f"{nct_id}[si] OR {nct_id}[tiab]", retmode="json", retmax=100))
    pmids = list(dict.fromkeys([*search["esearchresult"]["idlist"], *listed]))
    articles = pub.parse_articles(pubmed("efetch", id=",".join(pmids), retmode="xml")) if pmids else []
    started = ps["statusModule"].get("startDateStruct", {}).get("date", "")
    results = pub.results_papers(nct_id, articles, listed, started)
    row = {"results_on_ctgov": f"https://clinicaltrials.gov/study/{nct_id}?tab=results" if ps["hasResults"] else ""}
    row["other_pmids"] = ", ".join(a["pmid"] for a in articles if a not in results)
    if not results:
        return row | {"check": "no results paper names this trial in PubMed"}
    a = results[0]
    where = [
        text
        for text, yes in (
            ("NCT number in the abstract", nct_id in a["cites"]),
            ("NCT number indexed by PubMed", nct_id in a["indexed"]),
            ("listed on ClinicalTrials.gov", a["pmid"] in listed),
        )
        if yes
    ]
    if nct_id not in a["cites"]:
        where.append("trial not named in the abstract, so check it is the right paper")
    if pub.is_side_study(a):
        where.append("a side or pooled analysis; no main results paper found")
    also = sorted((a["cites"] | a["indexed"]) - {nct_id})
    if also:
        where.append(f"also reports {', '.join(also)}")
    done = ps["statusModule"].get("primaryCompletionDateStruct", {}).get("date", "")
    if done and a["published"][:7] < done[:7]:
        where.append("published before the trial's primary completion, so possibly interim results")
    return row | {
        "pmid": a["pmid"],
        "paper_title": a["title"],
        "journal": a["journal"],
        "published": a["published"],
        "conclusion": a["conclusion"],
        "check": "; ".join(where),
        "other_result_pmids": ", ".join(x["pmid"] for x in results[1:]),
        "url": f"https://pubmed.ncbi.nlm.nih.gov/{a['pmid']}/",
        "doi": a["doi"],
    }


def stratified_sample(trials: dict, data: dict, seed: int, per_stratum: int) -> dict[str, str]:
    rng = random.Random(seed)
    pools = {s: [] for s in STRATA}
    for n in sorted(trials):
        eu = reg.eu_numbers(trials[n]["identificationModule"])
        member = [bool(eu["eudract"]), bool(eu["ctis"]), n in data["hc"][0], n in data["labels"]]
        member.append(not any(member) and bool(reg.tested_drugs(trials[n].get("armsInterventionsModule", {}))))
        for stratum, yes in zip(STRATA, member, strict=True):
            if yes:
                pools[stratum].append(n)
    picked = {}
    for stratum, pool in pools.items():
        print(f"{stratum}: {len(pool)} of {len(trials)} eligible trials", file=sys.stderr)
        free = [n for n in pool if n not in picked]
        picked |= dict.fromkeys(rng.sample(free, min(per_stratum, len(free))), stratum)
    return picked


def review_row(trial: dict, links: list[dict], drugs: list[dict], paper: dict) -> dict:
    """Everything found for a trial as {column: [(text, url, detail), ...]}, one entry per drug or record."""

    def approval(d, c):
        facts = " ".join(filter(None, (d.get(f"record_{c}"), d.get(f"approved_{c}"))))
        brand, match = d.get(f"brand_{c}"), d[f"match_{c}"]
        return (brand, d.get(f"url_{c}"), f"{match}; {facts}") if brand else (match, d.get(f"url_{c}"), "")

    def records(source):
        return [
            (r["record_id"], r.get("url"), "; ".join(filter(None, (r.get("record_date"), r["check"]))))
            for r in links
            if r["source"].startswith(source)
        ]

    found = bool(paper.get("pmid"))
    citation = f"{paper['journal']} {paper['published']}. {paper['paper_title']}" if found else ""
    posted = paper["results_on_ctgov"]
    return trial | {
        "treatment_type": [(d["treatment_type"], None, "") for d in drugs],
        "acts_on": [(d["acts_on"], None, "") for d in drugs if d["acts_on"]],
        "drug_in_trial": [(d["name_in_trial"], None, d["other_names_in_trial"]) for d in drugs],
        "generic_name": [(d["generic_name"] or "not identified", None, d["unii"]) for d in drugs],
        "company_codes": [(d["company_codes"], None, "") for d in drugs if d["company_codes"]],
        "approval_us": [approval(d, "us") for d in drugs],
        "approval_eu": [approval(d, "eu") for d in drugs],
        "approval_canada": [approval(d, "ca") for d in drugs],
        "approval_for_this_trial_us": [(d["trial_use_us"], None, "") for d in drugs if d.get("trial_use_us")],
        "approval_for_this_trial_canada": [(d["trial_use_ca"], None, "") for d in drugs if d.get("trial_use_ca")],
        "eu_record": records("EU"),
        "health_canada_record": records("Health Canada"),
        "fda_label": records("FDA"),
        "pmid": [(paper["pmid"], paper["url"], "")] if found else [],
        "paper": [(citation or "none found", None, "")]
        + ([("Results on ClinicalTrials.gov", posted, "")] if posted else []),
        "conclusion": [(paper["conclusion"], None, "")] if found else [],
        "paper_check": [(paper["check"], None, "")],
    }


def write_review(out: Path, rows: list[dict]) -> None:
    e = lambda v: html.escape(str(v or ""))  # noqa: E731

    def cell(items):
        texts = []
        for text, url, detail in items:
            text = f"<a href='{e(url)}' target=_blank rel=noopener>{e(text)}</a>" if url else e(text)
            texts.append(f"<div>{text}" + (f"<small>{e(detail)}</small>" if detail else "") + "</div>")
        return "<td>" + ("".join(texts) or "<span>none found</span>")

    def flat(items):
        return "\n".join(
            text + (f" [{detail}]" if detail else "") + (f" {url}" if url else "") for text, url, detail in items
        )

    head = ["Row", "Trial", "Treatment type", "Drug tested", "US approval", "EU approval", "Canada approval"]
    head += ["Approval linked to this trial"]
    head += ["Trial records (EU, Canada, FDA label)", "Results paper", "Authors' conclusion"]
    noted = any(r.get("your_notes") for r in rows)
    head += ["Your note"] if noted else []
    body = []
    for r in rows:
        facts = (
            f"{r['trial_sponsor']}. {r['phase']}, {r['participants']} participants, completed {r['trial_completed']}"
        )
        study = (r["nct_id"], f"https://clinicaltrials.gov/study/{r['nct_id']}", f"{r['trial_title']}. {facts}")
        records = [
            (f"{where} {text}", url, detail)
            for where, column in (("EU", "eu_record"), ("Canada", "health_canada_record"), ("FDA label", "fda_label"))
            for text, url, detail in r[column]
        ]
        paper = [(f"PMID {text}", url, r["paper"][0][0]) for text, url, _ in r["pmid"]] + r["paper"][bool(r["pmid"]) :]
        drug = [
            (text, None, "; ".join(filter(None, (names[0], other))))
            for (text, _, other), names in zip(r["drug_in_trial"], r["generic_name"], strict=True)
        ]
        uses = [("US", None, t) for t, _, _ in r["approval_for_this_trial_us"]]
        uses += [("Canada", None, t) for t, _, _ in r["approval_for_this_trial_canada"]]
        kinds = r["treatment_type"] + [("", None, t) for t, _, _ in r["acts_on"]]
        cells = [kinds, drug, r["approval_us"], r["approval_eu"], r["approval_canada"], uses]
        cells = [[study], *cells, records, paper + [("", None, r["paper_check"][0][0])], r["conclusion"]]
        cells += [[(r.get("your_notes", ""), None, "")]] if noted else []
        body.append(f"<tr><td>{r['row']}" + "".join(map(cell, cells)) + "</tr>")
    page = (
        "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        "<title>Phase 3 trials to review</title><style>"
        "body{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1c2733;background:#fff}"
        "p{margin:2px 0 12px;color:#4a5866;max-width:900px}.scroll{overflow-x:auto}"
        "table{border-collapse:collapse;min-width:2200px;width:100%}th{font-weight:600}"
        "th,td{border-bottom:1px solid #d9e0e6;padding:8px;text-align:left;vertical-align:top;overflow-wrap:anywhere}"
        "th:nth-child(1){min-width:32px}th:nth-child(3),th:nth-child(4){min-width:140px}th:nth-child(n+5):nth-child(-n+7){min-width:125px}"
        "th:nth-child(2),th:nth-child(n+8):nth-child(-n+10){width:12%}th:nth-child(11){width:14%}th:nth-child(12){min-width:200px}"
        "td div+div{margin-top:8px}a{color:#0b5cad}small{display:block;color:#4a5866}span{color:#4a5866}"
        "</style><h1>Phase 3 trials to review</h1><p>One row per trial. When a trial tests several drugs, they are "
        "listed in the same order in every column.</p><p><b>Own product</b>: same drug, and the brand or company "
        "matches the trial. <b>Same drug</b>: same active ingredients, possibly another company's product. "
        "<b>Other form</b>: same drug given another way, such as a patch instead of a nasal gel. "
        "<b>One component</b>: a product with only part of the tested combination, not an approval of it. "
        "<b>Approval linked to this trial</b>: confirmed only where the FDA label cites the trial; entries marked "
        "possible are based on dates only and may be for another disease.</p><div class=scroll><table><tr>"
        + "".join(f"<th>{h}" for h in head)
        + "</tr>"
        + "\n".join(body)
        + "</table></div>"
    )
    (out / "review.html").write_text(page, encoding="utf-8")
    sheet = [{k: flat(v) if isinstance(v, list) else v for k, v in r.items()} for r in rows]
    write_csv(out / "review.csv", REVIEW_FIELDS, sheet)


def approved_sample(trials: dict, data: dict, seed: int, size: int) -> dict[str, str]:
    """Trials whose own first-listed drug is approved in at least one region, taking the treatment types in turn."""
    pools = {}
    for n in sorted(trials):
        rows = drug_rows(trials[n], data)
        if any(rows[0][f"match_{c}"] == "own product" for c in REGULATORS.values()):
            pools.setdefault(rows[0]["treatment_type"], []).append(n)
    for kind, pool in sorted(pools.items(), key=lambda x: -len(x[1])):
        print(f"{kind}: {len(pool)} trials of approved drugs", file=sys.stderr)
    rng, picked = random.Random(seed), {}
    unclear = (treatments.BIOLOGICAL, treatments.NOT_IDENTIFIED)
    kinds = sorted((k for k in pools if "+" not in k and k not in unclear), key=lambda k: -len(pools[k]))
    while len(picked) < min(size, sum(len(pools[k]) for k in kinds)):
        for kind in kinds:
            free = [n for n in pools[kind] if n not in picked]
            if free and len(picked) < size:
                picked[rng.choice(free)] = f"approved, {kind}"
    return picked


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def unzip_json(body: bytes) -> list[dict]:
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        return json.loads(z.read(z.namelist()[0]))["results"]


def national_moieties(names: DrugNames, assessments: list[dict]) -> dict[frozenset, str]:
    out = {}
    for text, url in reg.ema_national_substances(assessments).items():
        uniis, _ = names.resolve({"name": text.replace(";", " / ")})
        out.setdefault(names.moieties(uniis), url)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ids", help="comma-separated NCT ids instead of the random sample")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--per-stratum", type=int, default=2)
    ap.add_argument("--start-year", type=int, default=2016)
    ap.add_argument("--min-participants", type=int, default=300)
    ap.add_argument("--approved", action="store_true", help="sample only drugs approved in the US, EU or Canada")
    ap.add_argument("--notes", type=Path, help="reviewed review.csv whose verdicts and notes to carry over")
    ap.add_argument("--out", type=Path, default=Path("registry_links"))
    args = ap.parse_args()
    cache = args.out / "cache"
    cache.mkdir(parents=True, exist_ok=True)

    raw = {name: cached(cache, name, functools.partial(http_get, url)) for name, url in SOURCES.items()}
    drugsfda = unzip_json(raw["drugsfda.zip"])
    listings = [r for n in NDC_FILES for r in unzip_json(raw[n])]
    in_drugsfda = {r["application_number"] for r in drugsfda}
    labels = {}
    for lab in json.loads(cached(cache, "fda_labels.json", fda_labels)):
        for n in lab["cites"]:
            labels.setdefault(n, []).append(lab)
    products = {
        "FDA": reg.fda_products(drugsfda) + reg.fda_listed_biologics(listings, in_drugsfda),
        "EMA": reg.ema_products(json.loads(raw["ema.json"])["data"]),
        "Health Canada": reg.noc_products(
            *(json.loads(raw[n]) for n in ("noc.json", "noc_ingredients.json", "noc_brands.json"))
        ),
    }
    substances = cached(
        cache, "substance_records.json", lambda: json.dumps(read_substances(http_get(SUBSTANCES))).encode()
    )
    thesaurus = treatments.read_thesaurus(cached(cache, "ncit.zip", functools.partial(http_get, THESAURUS)))
    names = DrugNames(json.loads(substances), [p for ps in products.values() for p in ps], thesaurus)
    data = {
        "hc": reg.index_health_canada(json.loads(cached(cache, "hc_portal.json", lambda: health_canada_csv(cache)))),
        "labels": labels,
        "products": products,
        "names": names,
        "new_uses": reg.noc_new_uses(json.loads(raw["noc.json"]), json.loads(raw["noc_brands.json"])),
        "ema_national": national_moieties(names, json.loads(raw["ema_psusa.json"])["data"]),
    }
    pool = json.loads(
        cached(cache, f"completed_phase3_trials_{args.start_year}.json", lambda: completed_phase3(args.start_year))
    )
    trials = {ps["identificationModule"]["nctId"]: ps for ps in pool}
    if args.ids:
        picked = dict.fromkeys(args.ids.split(","), "requested")
        unknown = [n for n in picked if n not in trials]
        if unknown:
            sys.exit(f"Not completed Phase 3 trials started in {args.start_year} or later: {', '.join(unknown)}")
    else:
        large = {n: ps for n, ps in trials.items() if reg.is_large_company_phase3(ps, args.min_participants)}
        print(f"{len(large)} of {len(trials)} trials are large, company-sponsored and Phase 3 only", file=sys.stderr)
        if args.approved:
            picked = approved_sample(large, data, args.seed, args.per_stratum * len(STRATA))
        else:
            picked = stratified_sample(large, data, args.seed, args.per_stratum)

    notes = {}
    if args.notes:
        with open(args.notes, newline="", encoding="utf-8-sig") as f:
            notes = {r["nct_id"]: {k: r[k] for k in REVIEWER_FIELDS if r.get(k)} for r in csv.DictReader(f)}
    links, drugs, papers, review = [], [], [], []
    for n, stratum in picked.items():
        ps = trials[n]
        trial = {
            "nct_id": n,
            "trial_title": ps["identificationModule"].get("briefTitle"),
            "trial_sponsor": ps["sponsorCollaboratorsModule"]["leadSponsor"]["name"],
            "phase": ", ".join(p.replace("PHASE", "Phase ") for p in ps["designModule"].get("phases", [])),
            "participants": ps["designModule"].get("enrollmentInfo", {}).get("count"),
            "trial_start": ps["statusModule"].get("startDateStruct", {}).get("date"),
            "trial_completed": ps["statusModule"].get("completionDateStruct", {}).get("date"),
            "sampled_for": stratum,
        }
        mine = [{"row": f"L{len(links) + i}"} | trial | r for i, r in enumerate(link_trial(ps, data), 1)]
        found = drug_rows(ps, data)
        add_trial_uses(ps, found, data)
        tested = [{"row": f"D{len(drugs) + i}"} | trial | r for i, r in enumerate(found, 1)]
        paper = {"row": f"P{len(papers) + 1}"} | trial | paper_row(ps)
        review.append({"row": len(review) + 1} | review_row(trial, mine, tested, paper) | notes.get(n, {}))
        links, drugs, papers = links + mine, drugs + tested, papers + [paper]
    write_review(args.out, review)
    write_csv(args.out / "papers.csv", PAPER_FIELDS, papers)
    write_csv(args.out / "links.csv", LINK_FIELDS, links)
    write_csv(args.out / "drugs.csv", DRUG_FIELDS, drugs)
    counts = f"{len(links)} trial links, {len(drugs)} drugs and {sum('pmid' in p for p in papers)} results papers"
    print(f"{counts} for {len(picked)} trials → {args.out}/review.html")


if __name__ == "__main__":
    main()

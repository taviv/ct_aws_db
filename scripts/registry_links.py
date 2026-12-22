#!/usr/bin/env python3
"""
Pilot: link completed Phase 3 trials to FDA, Health Canada and EU records and write sheets for hand validation:
links.csv (registry records of the trial), drugs.csv (each tested drug's generic name, company codes and brands),
papers.csv (the PubMed paper reporting the trial's results) and links.html (all three).

  python scripts/registry_links.py                    # seeded random sample of 10 trials started 2016+
  python scripts/registry_links.py --ids NCT03504397,NCT04246047

The sample is stratified so that every kind of link gets tested: 2 trials each with a EudraCT number, an EU CT
number, a Health Canada portal record and an FDA label citation, plus 2 drug trials with none of these. It is not
an estimate of coverage. Uses public sources only (no AWS); downloads are cached in <out>/cache.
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
SUBSTANCES = f"{OPENFDA_FILES}/substance/other-substance-0001-of-0001.json.zip"
STRATA = ("EudraCT number", "EU CT number", "Health Canada record", "FDA label citation", "no registry id")
TRIAL = ["row", "nct_id", "trial_title", "trial_sponsor", "trial_start", "trial_completed", "sampled_for"]
VERDICT = ["your_verdict", "your_notes"]
LINK_FIELDS = TRIAL + ["source", "method", "record_id", "record_title", "record_detail", "record_date", "check", "url"]
REGULATORS = {"FDA": "us", "EMA": "eu", "Health Canada": "ca"}
PAPER_FIELDS = TRIAL + [
    "pmid", "paper_title", "journal", "published", "conclusion", "check", "other_result_pmids", "other_pmids",
    "results_on_ctgov", "url", "doi",
]  # fmt: skip
DRUG_FIELDS = (
    TRIAL
    + ["name_in_trial", "other_names_in_trial", "generic_name", "unii", "company_codes", "found_by"]
    + [f"{field}_{c}" for c in REGULATORS.values() for field in ("brand", "match", "approved", "record", "url")]
)


PHASE3_FIELDS = (
    "IdentificationModule", "StatusModule", "SponsorCollaboratorsModule", "ArmsInterventionsModule",
    "ReferencesModule", "HasResults",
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

    protocols = [ident.get("orgStudyIdInfo", {}).get("id")] + [s.get("id") for s in ident.get("secondaryIdInfos", [])]
    for r, method in reg.health_canada_links({"nct_id": nct_id, "protocols": protocols}, *data["hc"]):
        same = reg.normalize_protocol(r["Protocol number"]) in {reg.normalize_protocol(p) for p in protocols}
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
    names, nct_id = data["names"], ps["identificationModule"]["nctId"]
    sponsor = ps["sponsorCollaboratorsModule"]["leadSponsor"]["name"]
    groups = {}
    for x in reg.tested_drugs(ps.get("armsInterventionsModule", {})):
        uniis, how = names.resolve(x)
        g = groups.setdefault(names.moieties(uniis) or x["name"], {"uniis": uniis, "how": how, "in_trial": []})
        g["in_trial"].append(x)
    label_brands = {key(lab["brand"].split(" ")[0]) for lab in data["labels"].get(nct_id, [])}
    rows = []
    for g in groups.values():
        uniis = g["uniis"]
        others = list(dict.fromkeys(o for x in g["in_trial"] for o in x.get("otherNames") or []))
        spelled = {key(n) for n in [x["name"] for x in g["in_trial"]] + others} | label_brands
        row = {
            "name_in_trial": "; ".join(x["name"] for x in g["in_trial"]),
            "other_names_in_trial": "; ".join(others),
            "generic_name": " + ".join(names.by_unii[u]["name"].lower() for u in uniis),
            "unii": " + ".join(uniis),
            "company_codes": ", ".join(names.company_codes(uniis)[:6]) if len(uniis) == 1 else "",
            "found_by": g["how"],
        }
        for regulator, c in REGULATORS.items():
            hits = names.matches(uniis, data["products"][regulator], sponsor, spelled) if uniis else []
            if not hits:
                national = data["ema_national"].get(names.moieties(uniis)) if regulator == "EMA" and uniis else None
                row[f"match_{c}"] = "national approvals only" if national else "none found" if uniis else "not searched"
                row[f"url_{c}"] = national
                continue
            p, match = hits[0]
            brands = list(
                dict.fromkeys(
                    (h["name"] or "").upper() for h, m in hits if (m, h["moieties"]) == (match, p["moieties"])
                )
            )
            more = f" (+{len(brands) - 3} more)" if len(brands) > 3 else ""
            covers = " + ".join(names.by_unii[u]["name"].lower() for u in p["substances"])
            status = p.get("status") if p.get("status") in INACTIVE else ""
            row |= {
                f"brand_{c}": ", ".join(brands[:3]) + more,
                f"match_{c}": f"{match}: {covers} only" if match == "one component" else match,
                f"approved_{c}": p["approved"] + (f" ({p['date_is']})" if p.get("date_is") else ""),
                f"record_{c}": p["id"] + (f" ({status.lower()})" if status else ""),
                f"url_{c}": p["url"],
            }
        rows.append(row)
    return rows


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
        print(f"{stratum}: {len(pool)} of {len(trials)} completed Phase 3 trials", file=sys.stderr)
        free = [n for n in pool if n not in picked]
        picked |= dict.fromkeys(rng.sample(free, min(per_stratum, len(free))), stratum)
    return picked


def write_html(path: Path, links: list[dict], drugs: list[dict], papers: list[dict]) -> None:
    e = lambda v: html.escape(str(v or ""))  # noqa: E731

    def anchor(url, text):
        return f"<a href='{e(url)}' target=_blank rel=noopener>{e(text)}</a>" if url else e(text)

    def table(head, body):
        head = "".join(f"<th>{h}" for h in head)
        rows = "".join("<tr>" + "".join(f"<td>{c}" for c in r) + "</tr>" for r in body)
        return f"<div class=scroll><table><tr>{head}</tr>{rows}</table></div>"

    parts = [
        "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        "<title>Registry link validation</title><style>"
        "body{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1c2733;background:#fff}"
        "h2{font-size:16px;margin:36px 0 2px}p{margin:2px 0 8px;color:#4a5866;max-width:900px}"
        ".scroll{overflow-x:auto;margin-bottom:12px}table{border-collapse:collapse;width:100%;min-width:900px}"
        "th,td{border-bottom:1px solid #d9e0e6;padding:6px 8px;text-align:left;vertical-align:top}"
        "th{font-weight:600}a{color:#0b5cad}small{color:#4a5866}"
        "</style><h1>Registry links to validate</h1>"
        "<p>Rows starting with D are the drugs tested, one per drug. Rows starting with L are registry records of the "
        "trial itself. Rows starting with P are its main "
        "results paper in PubMed.</p><p><b>Own product</b>: same drug, and the brand or company matches the trial. "
        "<b>Same drug</b>: same active ingredients, possibly another company's product. <b>One component</b>: a "
        "product with only part of the tested combination. None of these shows that the trial supported the "
        "approval.</p>"
    ]
    for nct_id in dict.fromkeys(r["nct_id"] for r in drugs + links):
        mine, tested = ([r for r in rows if r["nct_id"] == nct_id] for rows in (links, drugs))
        t = (mine + tested)[0]
        parts.append(
            f"<h2>{anchor(f'https://clinicaltrials.gov/study/{nct_id}', nct_id)} {e(t['trial_title'])}</h2>"
            f"<p>{e(t['trial_sponsor'])}. Started {e(t['trial_start'])}, completed {e(t['trial_completed'])}.</p>"
        )
        paper = next(r for r in papers if r["nct_id"] == nct_id)
        cells = [paper["row"], "none found", "", e(paper["check"])]
        if paper.get("pmid"):
            facts = f"{paper['journal']} {paper['published']}. {paper['paper_title']}"
            cells[1] = f"{anchor(paper['url'], 'PMID ' + paper['pmid'])}<br><small>{e(facts)}</small>"
            cells[2] = e(paper["conclusion"])
        if paper["results_on_ctgov"]:
            cells[3] += "<br>" + anchor(paper["results_on_ctgov"], "Results on ClinicalTrials.gov")
        parts.append(table(["Row", "Results paper", "Authors' conclusion", "Automatic check"], [cells]))
        body = []
        for r in tested:
            cells = [
                r["row"],
                e(r["name_in_trial"]) + (f"<br><small>{e(r['other_names_in_trial'])}</small>"),
                f"{e(r['generic_name']) or 'not identified'}<br><small>{e(r['unii'])}</small>",
                e(r["company_codes"]),
            ]
            for c in REGULATORS.values():
                facts = " ".join(filter(None, (r.get(f"record_{c}"), r.get(f"approved_{c}"))))
                brand = r.get(f"brand_{c}")
                cells.append(
                    f"{anchor(r.get(f'url_{c}'), brand)}<br>{e(r[f'match_{c}'])}<br><small>{e(facts)}</small>"
                    if brand
                    else anchor(r.get(f"url_{c}"), r[f"match_{c}"])
                )
            body.append(cells)
        if body:
            parts.append(table(["Row", "Name in trial", "Generic name", "Company codes", "US", "EU", "Canada"], body))
        body = [
            [
                r["row"],
                e(r["source"]),
                r["method"],
                anchor(r.get("url"), r["record_id"]),
                "<br>".join(e(r[k]) for k in ("record_title", "record_detail") if r.get(k)),
                e(r.get("record_date")),
                e(r["check"]),
            ]
            for r in mine
        ]
        if body:
            parts.append(table(["Row", "Source", "Method", "Record", "What it says", "Date", "Automatic check"], body))
    path.write_text("\n".join(parts), encoding="utf-8")


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fields + VERDICT)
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
    substances = cached(cache, "substances.json", lambda: json.dumps(read_substances(http_get(SUBSTANCES))).encode())
    names = DrugNames(json.loads(substances), [p for ps in products.values() for p in ps])
    data = {
        "hc": reg.index_health_canada(json.loads(cached(cache, "hc_portal.json", lambda: health_canada_csv(cache)))),
        "labels": labels,
        "products": products,
        "names": names,
        "ema_national": national_moieties(names, json.loads(raw["ema_psusa.json"])["data"]),
    }
    pool = json.loads(
        cached(cache, f"completed_phase3_{args.start_year}.json", lambda: completed_phase3(args.start_year))
    )
    trials = {ps["identificationModule"]["nctId"]: ps for ps in pool}
    if args.ids:
        picked = dict.fromkeys(args.ids.split(","), "requested")
        unknown = [n for n in picked if n not in trials]
        if unknown:
            sys.exit(f"Not completed Phase 3 trials started in {args.start_year} or later: {', '.join(unknown)}")
    else:
        picked = stratified_sample(trials, data, args.seed, args.per_stratum)

    links, drugs, papers = [], [], []
    for n, stratum in picked.items():
        ps = trials[n]
        trial = {
            "nct_id": n,
            "trial_title": ps["identificationModule"].get("briefTitle"),
            "trial_sponsor": ps["sponsorCollaboratorsModule"]["leadSponsor"]["name"],
            "trial_start": ps["statusModule"].get("startDateStruct", {}).get("date"),
            "trial_completed": ps["statusModule"].get("completionDateStruct", {}).get("date"),
            "sampled_for": stratum,
        }
        links += [{"row": f"L{len(links) + i}"} | trial | r for i, r in enumerate(link_trial(ps, data), 1)]
        drugs += [{"row": f"D{len(drugs) + i}"} | trial | r for i, r in enumerate(drug_rows(ps, data), 1)]
        papers.append({"row": f"P{len(papers) + 1}"} | trial | paper_row(ps))
    write_csv(args.out / "papers.csv", PAPER_FIELDS, papers)
    write_csv(args.out / "links.csv", LINK_FIELDS, links)
    write_csv(args.out / "drugs.csv", DRUG_FIELDS, drugs)
    write_html(args.out / "links.html", links, drugs, papers)
    counts = f"{len(links)} trial links, {len(drugs)} drugs and {sum('pmid' in p for p in papers)} results papers"
    print(f"{counts} for {len(picked)} trials → {args.out}/links.html")


if __name__ == "__main__":
    main()

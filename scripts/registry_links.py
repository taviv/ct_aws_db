#!/usr/bin/env python3
"""
Pilot: link completed Phase 3 trials to FDA, Health Canada and EU records and write a sheet for hand validation.

  python scripts/registry_links.py                    # seeded random sample of 10 trials started 2016+
  python scripts/registry_links.py --ids NCT03504397,NCT04246047

The sample is stratified so that every kind of link gets tested: 2 trials each with a EudraCT number, an EU CT
number, a Health Canada portal record and an FDA label citation, plus 2 drug trials with none of these. It is not
an estimate of coverage. Uses public sources only (no AWS); downloads are cached in <out>/cache.
"""

import argparse
import csv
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

from ct_pipeline import registries as reg  # noqa: E402
from ct_pipeline.fetch import API_BASE_URL  # noqa: E402
from ct_pipeline.reference import http_get  # noqa: E402

HC_PORTAL = "https://recherche-essais-cliniques.canada.ca"
NOC_API = "https://health-products.canada.ca/api/notice-of-compliance"
CTIS = "https://euclinicaltrials.eu"
OPENFDA_LABELS = "https://api.fda.gov/drug/label.json?search=clinical_studies:NCT*&limit=100"
SOURCES = {
    "drugsfda.zip": "https://download.open.fda.gov/drug/drugsfda/drug-drugsfda-0001-of-0001.json.zip",
    "ema.json": "https://www.ema.europa.eu/en/documents/report/medicines-output-medicines_json-report_en.json",
    "noc.json": f"{NOC_API}/noticeofcompliancemain/?lang=en&type=json",
    "noc_ingredients.json": f"{NOC_API}/medicinalingredient/?lang=en&type=json",
    "noc_brands.json": f"{NOC_API}/drugproduct/?lang=en&type=json",
}
STRATA = ("EudraCT number", "EU CT number", "Health Canada record", "FDA label citation", "no registry id")
FIELDS = [
    "row", "nct_id", "trial_title", "trial_sponsor", "trial_start", "sampled_for", "source", "method", "tested_drug",
    "record_id", "record_title", "record_detail", "record_date", "check", "url", "your_verdict", "your_notes",
]  # fmt: skip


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
        params["fields"] = "IdentificationModule,StatusModule,SponsorCollaboratorsModule,ArmsInterventionsModule"
        page = json.loads(http_get(f"{API_BASE_URL}?{urllib.parse.urlencode(params)}"))
        studies += [s["protocolSection"] for s in page["studies"]]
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
                "url": f"{HC_PORTAL}/en/search?search_api_fulltext="
                + urllib.parse.quote(r["Control number"] or nct_id),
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

    start = ps["statusModule"].get("startDateStruct", {}).get("date", "")
    sponsor = ps["sponsorCollaboratorsModule"]["leadSponsor"]["name"]
    for drug in reg.tested_drugs(ps.get("armsInterventionsModule", {})):
        names, size = reg.drug_names(drug), reg.combination_size(drug)
        row = {"method": "name", "tested_drug": drug["name"]}
        missing = []
        for regulator, products in data["products"].items():
            hits = reg.match_products(names, products, sponsor)
            if not hits:
                missing.append(regulator)
                continue
            p = hits[0]
            notes = [f"approved {'after' if p['approved'][: len(start)] > start else 'before'} trial start"]
            if len(p["ingredients"]) < size:
                notes.append(f"covers only {len(p['ingredients'])} of the {size} drugs in this combination")
            if reg.same_company(p["holder"], sponsor):
                notes.append("held by the trial sponsor")
            if others := len({h["id"] for h in hits} - {p["id"]}):
                notes.append(f"other approvals of the same drug: {others}")
            if p.get("status", "Authorised") != "Authorised":
                notes.append(f"status {p['status']}")
            rows.append(
                row
                | {
                    "source": f"{regulator}: approval",
                    "record_id": p["id"],
                    "record_title": p["name"],
                    "record_detail": f"{' + '.join(sorted(p['ingredients']))}; {p['holder'] or ''}".strip("; "),
                    "record_date": p["approved"],
                    "check": "; ".join(notes),
                    "url": p["url"],
                }
            )
        if missing:
            check = "no approved product with this name"
            if "FDA" in missing and drug["type"] == "BIOLOGICAL":
                check += "; Drugs@FDA leaves out vaccines, blood products and cell and gene therapies"
            rows.append(row | {"source": f"No approval found: {', '.join(missing)}", "check": check})
    return rows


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


def write_html(path: Path, rows: list[dict]) -> None:
    e = lambda v: html.escape(str(v or ""))  # noqa: E731
    parts = [
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        "<title>Registry link validation</title><style>"
        "body{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1c2733;background:#fff}"
        "h2{font-size:16px;margin:32px 0 2px}p{margin:2px 0 8px;color:#4a5866}"
        ".scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;min-width:900px}"
        "th,td{border-bottom:1px solid #d9e0e6;padding:6px 8px;text-align:left;vertical-align:top}"
        "th{font-weight:600}.name td:nth-child(3){color:#9a4a00;font-weight:600}a{color:#0b5cad}"
        "</style><h1>Registry links to validate</h1><p>Method: <b>id</b> = the records share a trial number; "
        "<b>protocol</b> = same sponsor protocol number; <b>name</b> = the drug name matches an approved product, "
        "which does not show that this trial supported the approval.</p>"
    ]
    for nct_id in dict.fromkeys(r["nct_id"] for r in rows):
        mine = [r for r in rows if r["nct_id"] == nct_id]
        t = mine[0]
        parts.append(
            f"<h2><a href='https://clinicaltrials.gov/study/{nct_id}' target=_blank rel=noopener>{nct_id}</a> "
            f"{e(t['trial_title'])}</h2><p>{e(t['trial_sponsor'])}, started {e(t['trial_start'])}. "
            f"Sampled for: {e(t['sampled_for'])}.</p><div class=scroll><table><tr><th>Row<th>Source<th>Method"
            "<th>Record<th>What the record says<th>Date<th>Automatic check</tr>"
        )
        for r in mine:
            record = e(r.get("record_id")) or "none"
            if r.get("url"):
                record = f"<a href='{e(r['url'])}' target=_blank rel=noopener>{record}</a>"
            says = "<br>".join(e(r[k]) for k in ("record_title", "record_detail") if r.get(k))
            if r.get("tested_drug"):
                says = f"Trial drug: {e(r['tested_drug'])}<br>{says}"
            parts.append(
                f"<tr class={r['method']}><td>{r['row']}<td>{e(r['source'])}<td>{r['method']}<td>{record}"
                f"<td>{says}<td>{e(r.get('record_date'))}<td>{e(r['check'])}</tr>"
            )
        parts.append("</table></div>")
    path.write_text("\n".join(parts), encoding="utf-8")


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

    raw = {name: cached(cache, name, lambda url=url: http_get(url)) for name, url in SOURCES.items()}
    with zipfile.ZipFile(io.BytesIO(raw["drugsfda.zip"])) as z:
        drugsfda = json.loads(z.read(z.namelist()[0]))["results"]
    labels = {}
    for lab in json.loads(cached(cache, "fda_labels.json", fda_labels)):
        for n in lab["cites"]:
            labels.setdefault(n, []).append(lab)
    data = {
        "hc": reg.index_health_canada(json.loads(cached(cache, "hc_portal.json", lambda: health_canada_csv(cache)))),
        "labels": labels,
        "products": {
            "FDA": reg.fda_products(drugsfda),
            "EMA": reg.ema_products(json.loads(raw["ema.json"])["data"]),
            "Health Canada": reg.noc_products(
                *(json.loads(raw[n]) for n in ("noc.json", "noc_ingredients.json", "noc_brands.json"))
            ),
        },
    }
    pool = json.loads(cached(cache, f"phase3_{args.start_year}.json", lambda: completed_phase3(args.start_year)))
    trials = {ps["identificationModule"]["nctId"]: ps for ps in pool}
    if args.ids:
        picked = dict.fromkeys(args.ids.split(","), "requested")
        unknown = [n for n in picked if n not in trials]
        if unknown:
            sys.exit(f"Not completed Phase 3 trials started in {args.start_year} or later: {', '.join(unknown)}")
    else:
        picked = stratified_sample(trials, data, args.seed, args.per_stratum)

    rows = []
    for n, stratum in picked.items():
        ps = trials[n]
        trial = {
            "nct_id": n,
            "trial_title": ps["identificationModule"].get("briefTitle"),
            "trial_sponsor": ps["sponsorCollaboratorsModule"]["leadSponsor"]["name"],
            "trial_start": ps["statusModule"].get("startDateStruct", {}).get("date"),
            "sampled_for": stratum,
        }
        for r in link_trial(ps, data):
            rows.append({"row": len(rows) + 1} | trial | r)
    with open(args.out / "links.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(rows)
    write_html(args.out / "links.html", rows)
    print(f"{len(rows)} links for {len(picked)} trials → {args.out}/links.csv, {args.out}/links.html")


if __name__ == "__main__":
    main()

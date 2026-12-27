#!/usr/bin/env python3
"""
Verify and navigate trial-to-registry and trial-to-approval links with a bounded Bedrock tool-use agent.

  python scripts/registry_verify.py --dry-run                       # Stage 1 dossier + label fetch only (no AWS)
  python scripts/registry_verify.py --model us.amazon.nova-lite-v1:0
  python scripts/registry_verify.py --model us.anthropic.claude-haiku-4-5-20251001-v1:0 --ids NCT04689828

By default runs against the 10-trial hand-reviewed gold benchmark (`GOLD_10`) and scores the agent's
classifications on regulatory approval, EU linkage, and Canadian linkage.
"""

import argparse
import csv
import functools
import html
import json
import random
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ct_pipeline import publications as pub  # noqa: E402
from ct_pipeline import registries as reg  # noqa: E402
from ct_pipeline import registry_agent as agent  # noqa: E402
from ct_pipeline import treatments  # noqa: E402
from ct_pipeline.drug_names import DrugNames, read_substances  # noqa: E402
from ct_pipeline.fetch import API_BASE_URL  # noqa: E402
from ct_pipeline.reference import http_get  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry_links as rl  # noqa: E402

GOLD_10 = [
    {
        "nct_id": "NCT03616964",
        "drug": "Baricitinib",
        "approval": "Unverified",
        "eu": "Verified",
        "canada": "Unverified",
    },
    {
        "nct_id": "NCT04930094",
        "drug": "Secukinumab",
        "approval": "Unverified",
        "eu": "Verified",
        "canada": "Unverified",
    },
    {
        "nct_id": "NCT02787551",
        "drug": "Insulin glargine/lixisenatide",
        "approval": "Possible",
        "eu": "Unverified",
        "canada": "Possible",
    },
    {"nct_id": "NCT04635423", "drug": "Gardasil 9", "approval": "Unverified", "eu": "Verified", "canada": "Unverified"},
    {"nct_id": "NCT06347016", "drug": "Plozasiran", "approval": "Possible", "eu": "Verified", "canada": "Unverified"},
    {
        "nct_id": "NCT04384484",
        "drug": "Loncastuximab tesirine",
        "approval": "Unverified",
        "eu": "Unverified",
        "canada": "Possible",
    },
    {"nct_id": "NCT02718326", "drug": "Aflibercept", "approval": "Possible", "eu": "Verified", "canada": "Unverified"},
    {"nct_id": "NCT03888066", "drug": "Patiromer", "approval": "Possible", "eu": "Possible", "canada": "Possible"},
    {
        "nct_id": "NCT03391466",
        "drug": "Axicabtagene ciloleucel",
        "approval": "Verified",
        "eu": "Unverified",
        "canada": "Possible",
    },
    {
        "nct_id": "NCT04689828",
        "drug": "Lu-177 vipivotide tetraxetan",
        "approval": "Verified",
        "eu": "Unverified",
        "canada": "Possible",
    },
]


def fetch_study(cache: Path, nct_id: str) -> dict:
    folder = cache / "studies"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{nct_id}.json"
    if not path.exists():
        body = http_get(f"{API_BASE_URL}/{nct_id}")
        path.write_bytes(body)
        time.sleep(0.2)
    raw = json.loads(path.read_bytes())
    return raw["protocolSection"] | {"hasResults": raw.get("hasResults", False)}


def fetch_fda_label_by_app(cache: Path, app_number: str) -> dict | None:
    folder = cache / "fda_labels"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{app_number}.json"
    if path.exists():
        data = json.loads(path.read_bytes())
        return data or None
    url = f"https://api.fda.gov/drug/label.json?search=openfda.application_number:{urllib.parse.quote(app_number)}&limit=1"
    try:
        body = http_get(url)
        results = json.loads(body).get("results") or []
        doc = results[0] if results else None
    except Exception:  # noqa: BLE001
        doc = None
    path.write_text(json.dumps(doc or {}), encoding="utf-8")
    time.sleep(0.3)
    return doc


def search_ctis_api(query: str) -> list[dict]:
    payload = json.dumps({"pagination": {"page": 1, "size": 5}, "searchCriteria": {"containAll": query}}).encode(
        "utf-8"
    )
    req = urllib.request.Request(
        f"{rl.CTIS}/ctis-public-api/search",
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "ct-pipeline/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read()).get("data") or []
    except Exception:  # noqa: BLE001
        return []


def search_pubmed_api(query: str) -> list[dict]:
    try:
        search = json.loads(rl.pubmed("esearch", term=query, retmode="json", retmax=5))
        pmids = search.get("esearchresult", {}).get("idlist") or []
        if not pmids:
            return []
        return pub.parse_articles(rl.pubmed("efetch", id=",".join(pmids), retmode="xml"))
    except Exception:  # noqa: BLE001
        return []


def load_reference_data(cache: Path) -> tuple[dict, list[dict]]:
    raw = {name: rl.cached(cache, name, functools.partial(http_get, url)) for name, url in rl.SOURCES.items()}
    drugsfda = rl.unzip_json(raw["drugsfda.zip"])
    listings = [r for n in rl.NDC_FILES for r in rl.unzip_json(raw[n])]
    in_drugsfda = {r["application_number"] for r in drugsfda}
    labels: dict[str, list[dict]] = {}
    if (cache / "fda_labels.json").exists():
        for lab in json.loads((cache / "fda_labels.json").read_bytes()):
            for n in lab["cites"]:
                labels.setdefault(n, []).append(lab)
    products = {
        "FDA": reg.fda_products(drugsfda) + reg.fda_listed_biologics(listings, in_drugsfda),
        "EMA": reg.ema_products(json.loads(raw["ema.json"])["data"]),
        "Health Canada": reg.noc_products(
            *(json.loads(raw[n]) for n in ("noc.json", "noc_ingredients.json", "noc_brands.json"))
        ),
    }
    substances = rl.cached(
        cache, "substance_records.json", lambda: json.dumps(read_substances(http_get(rl.SUBSTANCES))).encode()
    )
    thesaurus = treatments.read_thesaurus(rl.cached(cache, "ncit.zip", functools.partial(http_get, rl.THESAURUS)))
    names = DrugNames(json.loads(substances), [p for ps in products.values() for p in ps], thesaurus)
    hc_rows = json.loads(rl.cached(cache, "hc_portal.json", lambda: rl.health_canada_csv(cache)))
    data = {
        "hc": reg.index_health_canada(hc_rows),
        "labels": labels,
        "products": products,
        "names": names,
        "new_uses": reg.noc_new_uses(json.loads(raw["noc.json"]), json.loads(raw["noc_brands.json"])),
        "ema_national": rl.national_moieties(names, json.loads(raw["ema_psusa.json"])["data"]),
    }
    return data, hc_rows


def write_html_report(out: Path, results: dict[str, dict], score: dict | None) -> None:
    e = lambda v: html.escape(str(v or ""))  # noqa: E731
    rows_html = []
    for nct, entry in results.items():
        r = entry["result"]
        eu, ca, pap, app = r["eu_registry"], r["canada_registry"], r["results_paper"], r["regulatory_approval"]
        trace = ", ".join(f"{t['tool']}({json.dumps(t['input'])})" for t in entry.get("trace") or []) or "0 tool calls"
        notes = "; ".join(r.get("guardrail_notes") or [])
        rows_html.append(
            "<tr>"
            f"<td><a href='https://clinicaltrials.gov/study/{e(nct)}' target=_blank>{e(nct)}</a></td>"
            f"<td><b>{e(app['status'])}</b><small>{e(app['us_record_id'])} {e(app['reason'])}</small>"
            + (f"<small>Quote: {e(app['evidence_quote'][:220])}</small>" if app["evidence_quote"] else "")
            + (f"<small>Flags: {e(', '.join(app['flags']))}</small>" if app["flags"] else "")
            + "</td>"
            f"<td><b>{e(eu['status'])}</b><small>{e(eu['record_id'])} — {e(eu['reason'])}</small></td>"
            f"<td><b>{e(ca['status'])}</b><small>{e(ca['record_id'])} — {e(ca['reason'])}</small></td>"
            f"<td><b>{e(pap['status'])}</b><small>PMID {e(pap['pmid'])} | endpoint={e(pap['met_primary_endpoint'])} "
            f"| shared={pap['shared_paper']}</small></td>"
            f"<td><small>{e(trace)}</small>" + (f"<small>Guardrails: {e(notes)}</small>" if notes else "") + "</td>"
            "</tr>"
        )
    summary = ""
    if score:
        t = score["totals"]
        summary = (
            f"<p>Gold benchmark agreement: "
            f"<b>Approval {t['approval'][0]}/{t['approval'][1]}</b> | "
            f"<b>EU {t['eu'][0]}/{t['eu'][1]}</b> | "
            f"<b>Canada {t['canada'][0]}/{t['canada'][1]}</b></p>"
        )
    page = (
        "<!doctype html><html lang=en><meta charset=utf-8><title>Registry Verification Report</title><style>"
        "body{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1c2733}"
        "table{border-collapse:collapse;width:100%}"
        "th,td{border-bottom:1px solid #d9e0e6;padding:8px;vertical-align:top;text-align:left}"
        "small{display:block;color:#4a5866;margin-top:3px}a{color:#0b5cad}"
        "</style><h1>Bedrock Registry Verification Report</h1>"
        + summary
        + "<table><tr><th>NCT</th><th>Trial → Approval</th><th>EU Registry</th><th>Canada Registry</th>"
        "<th>Results Paper</th><th>Agent Trace & Guardrails</th></tr>" + "\n".join(rows_html) + "</table>"
    )
    (out / "verify_report.html").write_text(page, encoding="utf-8")


def sample_unseen_trials(cache: Path, data: dict, size: int, seed: int, start_year: int = 2016) -> list[str]:
    """Deterministic sample of `size` unseen large company-run completed Phase 3 trials (excluding GOLD_10),
    balanced half approved-drug trials and half general stratified trials."""
    exclude = {g["nct_id"] for g in GOLD_10}
    pool = json.loads(
        rl.cached(cache, f"completed_phase3_trials_{start_year}.json", lambda: rl.completed_phase3(start_year))
    )
    large = {
        ps["identificationModule"]["nctId"]: ps
        for ps in pool
        if ps["identificationModule"]["nctId"] not in exclude and reg.is_large_company_phase3(ps, 300)
    }
    rng = random.Random(seed)
    n_approved = size // 2
    approved = list(rl.approved_sample(large, data, seed, n_approved))
    remaining = {n: ps for n, ps in large.items() if n not in set(approved)}
    general = rng.sample(sorted(remaining), min(size - len(approved), len(remaining)))
    return approved + general


def write_review_csv(out: Path, results: dict[str, dict]) -> None:
    fields = [
        "nct_id",
        "approval_status",
        "us_record_id",
        "approval_reason",
        "approval_quote",
        "approval_flags",
        "eu_status",
        "eu_record_id",
        "ca_status",
        "ca_record_id",
        "paper_pmid",
        "met_primary_endpoint",
        "shared_paper",
        "tool_calls",
        "guardrail_notes",
        "your_verdict",
        "your_notes",
    ]
    rows = []
    for nct, entry in results.items():
        r = entry["result"]
        app, eu, ca, pap = r["regulatory_approval"], r["eu_registry"], r["canada_registry"], r["results_paper"]
        rows.append(
            {
                "nct_id": nct,
                "approval_status": app["status"],
                "us_record_id": app["us_record_id"],
                "approval_reason": app["reason"],
                "approval_quote": app["evidence_quote"],
                "approval_flags": ", ".join(app["flags"]),
                "eu_status": eu["status"],
                "eu_record_id": eu["record_id"],
                "ca_status": ca["status"],
                "ca_record_id": ca["record_id"],
                "paper_pmid": pap["pmid"],
                "met_primary_endpoint": pap["met_primary_endpoint"],
                "shared_paper": pap["shared_paper"],
                "tool_calls": len(entry.get("trace") or []),
                "guardrail_notes": "; ".join(r.get("guardrail_notes") or []),
            }
        )
    with open(out / "verify_review.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fields)
        w.writeheader()
        w.writerows(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", help="Bedrock model or inference-profile ID (e.g. us.amazon.nova-lite-v1:0)")
    ap.add_argument("--ids", help="Comma-separated NCT IDs (defaults to the 10-trial gold benchmark)")
    ap.add_argument("--sample", type=int, default=0, help="Sample N unseen large Phase 3 trials (excluding GOLD_10)")
    ap.add_argument("--seed", type=int, default=42, help="Random seed for --sample")
    ap.add_argument("--out", type=Path, default=Path("registry_links"))
    ap.add_argument("--dry-run", action="store_true", help="Build dossiers & fetch full FDA labels only (no Bedrock)")
    ap.add_argument("--refresh", action="store_true", help="Ignore cached Bedrock results")
    ap.add_argument("--max-steps", type=int, default=agent.MAX_TOOL_STEPS)
    args = ap.parse_args()

    if not args.dry_run and not args.model:
        ap.error("Pass --model <bedrock id> or --dry-run")

    cache = args.out / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    data, hc_rows = load_reference_data(cache)
    if args.ids:
        nct_ids = [n.strip() for n in args.ids.split(",") if n.strip()]
    elif args.sample > 0:
        nct_ids = sample_unseen_trials(cache, data, args.sample, args.seed)
    else:
        nct_ids = [g["nct_id"] for g in GOLD_10]

    executor = agent.ToolExecutor(
        hc_rows=hc_rows,
        noc_uses=data["new_uses"],
        fetch_fda_label=functools.partial(fetch_fda_label_by_app, cache),
        fetch_ctis_record=rl.ctis_record,
        search_ctis_api=search_ctis_api,
        search_pubmed_api=search_pubmed_api,
    )

    cache_path = args.out / "verify_cache.json"
    verify_cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    runner = agent.BedrockRegistryAgent(args.model, max_steps=args.max_steps) if not args.dry_run else None

    results: dict[str, dict] = {}
    total_chars = 0
    total_usage: dict[str, int] = {}
    total_cost = 0.0

    for nct_id in nct_ids:
        ps = fetch_study(cache, nct_id)
        links = rl.link_trial(ps, data)
        drugs = rl.drug_rows(ps, data)
        paper = rl.paper_row(ps)

        # Deterministic upgrade: fetch full openFDA label for every matched 'own product' FDA NDA/BLA
        fda_labels_by_app = {}
        for d in drugs:
            rec = (d.get("record_us") or "").split(" ")[0]
            if rec and d.get("match_us") == "own product":
                doc = fetch_fda_label_by_app(cache, rec)
                if doc:
                    fda_labels_by_app[rec] = doc

        dossier, allowed_ids, corpus = agent.build_dossier(
            ps, links, drugs, paper, fda_labels_by_app=fda_labels_by_app, noc_uses_by_brand=data["new_uses"]
        )
        total_chars += len(dossier)

        if args.dry_run:
            acr = ps["identificationModule"].get("acronym") or "-"
            label_hits = [
                f"{app}(nct={nct_id in ' '.join(doc.get('clinical_studies') or [])}, "
                f"acr={acr != '-' and acr.lower() in ' '.join(doc.get('clinical_studies') or []).lower()})"
                for app, doc in fda_labels_by_app.items()
            ]
            print(
                f"{nct_id} ({acr}): dossier={len(dossier)} chars | links={len(links)} | "
                f"pmid={paper.get('pmid') or '-'} | fda_labels={', '.join(label_hits) or 'none'}"
            )
            continue

        h = agent.input_hash(dossier, args.model)
        if not args.refresh and verify_cache.get(nct_id, {}).get("h") == h:
            entry = verify_cache[nct_id]
        else:
            print(f"verifying {nct_id} with {args.model}...", file=sys.stderr)
            entry = runner.verify(dossier, allowed_ids, corpus, executor)
            verify_cache[nct_id] = entry
            cache_path.write_text(json.dumps(verify_cache, indent=2), encoding="utf-8")

        results[nct_id] = entry
        for k, v in (entry.get("usage") or {}).items():
            total_usage[k] = total_usage.get(k, 0) + v
        if entry.get("cost_usd"):
            total_cost += entry["cost_usd"]

    if args.dry_run:
        est_in = total_chars // 4 + len(nct_ids) * 900
        est_out = len(nct_ids) * 350
        print(f"\nDry run complete for {len(nct_ids)} trials (~{est_in} input tokens, ~{est_out} output tokens).")
        for model in ("us.amazon.nova-lite-v1:0", "us.anthropic.claude-haiku-4-5-20251001-v1:0"):
            c = agent.estimate_cost_usd(model, {"inputTokens": est_in, "outputTokens": est_out})
            print(f"  Estimated 1-pass cost on {model}: ${c:.4f} (per 1,000 trials: ${(c / len(nct_ids)) * 1000:.2f})")
        return

    (args.out / "verify_results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    score = agent.score_against_gold(results, GOLD_10) if (not args.ids and not args.sample) else None
    write_html_report(args.out, results, score)
    write_review_csv(args.out, results)

    if score:
        print("\n=== Scorecard vs 10-trial Gold Table ===")
        print(f"{'NCT':12} {'Approval (got/exp)':26} {'EU (got/exp)':24} {'Canada (got/exp)':24} Tools")
        for r in score["rows"]:
            a = f"{r['approval_got']}/{r['approval_expected']}" + ("" if r["approval_ok"] else " *")
            e = f"{r['eu_got']}/{r['eu_expected']}" + ("" if r["eu_ok"] else " *")
            c = f"{r['canada_got']}/{r['canada_expected']}" + ("" if r["canada_ok"] else " *")
            print(f"{r['nct_id']:12} {a:26} {e:24} {c:24} {r['tool_calls']}")
        t = score["totals"]
        print(
            f"\nAgreement: Approval {t['approval'][0]}/{t['approval'][1]} | "
            f"EU {t['eu'][0]}/{t['eu'][1]} | Canada {t['canada'][0]}/{t['canada'][1]}"
        )
    print(f"Tokens: {total_usage} | Est. cost: ${total_cost:.4f} → {args.out}/verify_report.html")


if __name__ == "__main__":
    main()

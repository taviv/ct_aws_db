"""
Links from ClinicalTrials.gov trials to FDA, Health Canada and EU records.

Trial links (`method`):
  id        both records carry the same trial identifier (NCT, EudraCT, EU CT number)
  protocol  same sponsor protocol number, no shared registry identifier
Approved products carry no trial identifier; they are linked through the drug, see drug_names.py.
"""

import html
import re

EU_NUMBER = re.compile(r"(?<!\d)(20\d\d-(\d{6})-\d\d)(-\d\d)?(?!\d)")
NCT = re.compile(r"NCT\d{8}")
CTIS_FIRST_SERIAL = 500000  # EU CT numbers use serials from 500000; EudraCT numbers stay below
DRUG_TYPES = {"DRUG", "BIOLOGICAL", "COMBINATION_PRODUCT"}
MIN_NAME = 4
DAILYMED_SEARCH = "https://dailymed.nlm.nih.gov/dailymed/search.cfm?query="
MIN_PROTOCOL = 5

_SALTS = (
    "hydrochloride|dihydrochloride|hcl|sodium|disodium|dimesylate|potassium|calcium|magnesium|mesylate|mesilate|maleate|tartrate|"
    "bitartrate|sulfate|sulphate|acetate|phosphate|citrate|fumarate|succinate|tosylate|besylate|besilate|"
    "hydrobromide|bromide|monohydrate|dihydrate|trihydrate|anhydrous|medoxomil|etexilate|alafenamide"
)
_FORMS = (
    "tablets?|injections?|injectable|capsules?|oral|iv|intravenous|subcutaneous|sc|infusion|solution|suspension|cream|"
    "ointment|gel|eye drops?|ophthalmic|topical|inhaler|powder|patch|film coated|extended release|er|xr|"
    "low dose|high dose|dose|once daily|twice daily|weekly|monotherapy|treatment|therapy|vaccine|alone|only|group|arm"
)
_NOISE = re.compile(rf"\b(?:{_SALTS}|{_FORMS})\b")
_DOSE = re.compile(
    r"\b\d[\d.,]*\s*(?:mg|mcg|µg|ug|g|ml|iu|units?|%)(?:\s*/\s*(?:kg|m2|m\^2|ml|l|h|hr|day|week|dose))?(?=\W|$)"
)
_SPLIT = re.compile(
    r"\s*(?:\+|/|,|;|&|\band\b|\bwith\b|\bplus\b|\bin combination with\b|(?<=[a-z]{6})-(?=[a-z]{6}))\s*"
)
_NOT_A_DRUG = re.compile(r"\b(placebo|sham|standard of care|usual care|vehicle|saline|soc|no treatment)\b")


def eu_numbers(identification: dict) -> dict[str, set[str]]:
    """{'eudract': {...}, 'ctis': {...}} from the org and secondary ids of a ClinicalTrials.gov record."""
    texts = [identification.get("orgStudyIdInfo", {}).get("id")]
    for s in identification.get("secondaryIdInfos", []):
        texts += [s.get("id"), s.get("domain")]
    out = {"eudract": set(), "ctis": set()}
    for text in texts:
        for m in EU_NUMBER.finditer(text or ""):
            if int(m[2]) >= CTIS_FIRST_SERIAL:
                out["ctis"].add(m[1])
            else:
                out["eudract"].add(m[1])
    return out


def normalize_protocol(text: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def health_canada_links(study_ids: dict, by_nct: dict, by_protocol: dict) -> list[tuple[dict, str]]:
    """(portal row, method) pairs: rows naming this NCT, else rows without any NCT sharing the protocol number."""
    rows = by_nct.get(study_ids["nct_id"], [])
    if rows:
        return [(r, "id") for r in rows]
    found = {}
    for p in study_ids["protocols"]:
        key = normalize_protocol(p)
        if len(key) >= MIN_PROTOCOL:
            for r in by_protocol.get(key, []):
                found[r["Control number"]] = r
    return [(r, "protocol") for r in found.values()]


def index_health_canada(rows: list[dict]) -> tuple[dict, dict]:
    by_nct, by_protocol = {}, {}
    for r in rows:
        ids = set(NCT.findall(r.get("Registry URL") or ""))
        for n in ids:
            by_nct.setdefault(n, []).append(r)
        if not ids:
            by_protocol.setdefault(normalize_protocol(r.get("Protocol number")), []).append(r)
    return by_nct, by_protocol


def normalize_drug(name: str | None) -> str:
    """Lower-cased name without strengths, salts, dosage forms, brackets or the FDA four-letter biologic suffix."""
    s = html.unescape(name or "").lower()
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|[®™]", " ", s)
    s = re.sub(r"(?<=[a-z]{5})-[a-z]{4}(?=\s*$)", "", s.strip())
    s = _NOISE.sub(" ", _DOSE.sub(" ", s))
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def is_control(name: str | None) -> bool:
    return bool(_NOT_A_DRUG.search((name or "").lower()))


def split_combination(name: str) -> list[str]:
    """The drugs listed in a name; brackets are dropped first."""
    return [p for p in _SPLIT.split(re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", name.lower())) if p.strip()]


def tested_drugs(arms_module: dict) -> list[dict]:
    """Drug interventions that set the experimental arms apart; background drugs given in every arm and
    comparator-only drugs are left out. When nothing sets them apart (e.g. dose-comparison trials), every
    drug in an experimental arm counts."""
    drugs = [
        x
        for x in arms_module.get("interventions", [])
        if x.get("type") in DRUG_TYPES and not _NOT_A_DRUG.search((x.get("name") or "").lower())
    ]
    arms = arms_module.get("armGroups", [])
    experimental = {a["label"] for a in arms if a.get("type") == "EXPERIMENTAL"}
    everyone = {a["label"] for a in arms}
    if not experimental:
        return drugs
    in_experimental = [x for x in drugs if experimental & set(x.get("armGroupLabels", []))]
    distinct = [x for x in in_experimental if set(x["armGroupLabels"]) != everyone]
    return distinct or in_experimental


def is_large_company_phase3(ps: dict, min_participants: int) -> bool:
    """A drug trial run by a company, registered as Phase 3 and not Phase 2/3, with enough participants."""
    design = ps["designModule"]
    return (
        design.get("phases") == ["PHASE3"]
        and ps["sponsorCollaboratorsModule"]["leadSponsor"].get("class") == "INDUSTRY"
        and design.get("enrollmentInfo", {}).get("count", 0) >= min_participants
        and bool(tested_drugs(ps.get("armsInterventionsModule", {})))
    )


def same_company(a: str | None, b: str | None) -> bool:
    """Whether two company names start with the same word."""
    x, y = (re.findall(r"[a-z0-9]+", (t or "").lower())[:1] for t in (a, b))
    return bool(x) and x == y


def _product(regulator, product_id, brand, ingredients, approved, holder, url) -> dict:
    return {
        "regulator": regulator,
        "id": product_id,
        "name": brand,
        "ingredient_names": [i.strip() for i in ingredients],
        "approved": approved,
        "holder": holder,
        "url": url,
    }


def fda_products(drugsfda: list[dict]) -> list[dict]:
    """New drug and biologic applications (no generics) with their original approval date."""
    out = []
    for r in drugsfda:
        number = r["application_number"]
        approvals = [
            s["submission_status_date"]
            for s in r.get("submissions", [])
            if s.get("submission_type") == "ORIG"
            and s.get("submission_status") == "AP"
            and s.get("submission_status_date")
        ]
        if number.startswith("ANDA") or not approvals:
            continue
        d = min(approvals)
        url = "https://www.accessdata.fda.gov/scripts/cder/daf/index.cfm?event=overview.process&ApplNo=" + re.sub(
            r"\D", "", number
        )
        seen = set()
        for p in r.get("products", []):
            ingredients = [i["name"] for i in p.get("active_ingredients", []) if i.get("name")]
            key = (p.get("brand_name"), tuple(ingredients))
            if key not in seen:
                seen.add(key)
                out.append(
                    _product(
                        "FDA",
                        number,
                        p.get("brand_name"),
                        ingredients,
                        f"{d[:4]}-{d[4:6]}-{d[6:8]}",
                        r.get("sponsor_name"),
                        url,
                    )
                    | {"status": p.get("marketing_status")}
                )
    return out


def fda_listed_biologics(listings: list[dict], known: set[str]) -> list[dict]:
    """Licensed biologics missing from Drugs@FDA (vaccines, blood products, cell and gene therapies), from the
    NDC listing. It has no approval date or ingredients, so `approved` is the first marketing date."""
    first = {}
    for r in listings:
        number, brand = r.get("application_number_or_citation") or "", r.get("proprietary_name")
        started = r.get("marketing_start_date") or ""
        if r.get("marketing_category") == "BLA" and number not in known and brand and len(started) == 8:
            first[number, brand] = min(started, first.get((number, brand), started))
    return [
        _product("FDA", number, brand, [], f"{d[:4]}-{d[4:6]}-{d[6:]}", None, DAILYMED_SEARCH + number)
        | {"date_is": "first marketed"}
        for (number, brand), d in sorted(first.items())
    ]


def ema_national_substances(assessments: list[dict]) -> dict[str, str]:
    """{active substance(s): procedure URL} assessed by EMA for medicines authorised country by country, i.e.
    assessments that name no centrally authorised medicine."""
    return {
        r["active_substance"].lower(): r["psusa_url"]
        for r in assessments
        if r.get("active_substance") and not r.get("related_medicines")
    }


def ema_products(medicines: list[dict]) -> list[dict]:
    """Centrally authorised human medicines; nationally authorised ones are not in the EMA file."""
    out = []
    for m in medicines:
        d = m.get("marketing_authorisation_date") or ""
        if m.get("category") != "Human" or not re.fullmatch(r"\d\d/\d\d/\d{4}", d):
            continue
        out.append(
            _product(
                "EMA",
                m["ema_product_number"],
                m["name_of_medicine"],
                (m.get("active_substance") or "").split(";"),
                f"{d[6:]}-{d[3:5]}-{d[:2]}",
                m.get("marketing_authorisation_developer_applicant_holder"),
                m.get("medicine_url"),
            )
            | {"status": m.get("medicine_status")}
        )
    return out


def noc_products(nocs: list[dict], ingredients: list[dict], brands: list[dict]) -> list[dict]:
    """Health Canada Notices of Compliance for original New Drug Submissions."""
    ingredient_names, brand_names = {}, {}
    for i in ingredients:
        by_product = ingredient_names.setdefault(i["noc_number"], {})
        by_product.setdefault(i["noc_pi_din_product_id"], set()).add(i["noc_pi_medic_ingr_name"])
    for b in brands:
        brand_names[b["noc_number"], b["noc_br_product_id"]] = b["noc_br_brandname"]
    out = []
    for n in nocs:
        number = n["noc_number"]
        if n["noc_on_submission_type"] != "New Drug Submission (NDS)":
            continue
        variants = {
            (brand_names.get((number, product)), tuple(sorted(names)))
            for product, names in ingredient_names.get(number, {}).items()
        }
        url = f"https://health-products.canada.ca/noc-ac/nocInfo?no={number}&lang=eng"
        for brand, names in sorted(variants, key=str):
            out.append(
                _product("Health Canada", str(number), brand, names, n["noc_date"], n["noc_manufacturer_name"], url)
            )
    return out


def title_similarity(a: str | None, b: str | None) -> float:
    """Share of words two titles have in common (0-1)."""
    x, y = (set(re.findall(r"[a-z0-9]+", (t or "").lower())) for t in (a, b))
    return len(x & y) / len(x | y) if x and y else 0.0


def label_excerpt(text: str, nct_id: str, before: int = 160, after: int = 60) -> str:
    i = text.find(nct_id)
    return "" if i < 0 else " ".join(text[max(0, i - before) : i + after].split())

"""
Links from ClinicalTrials.gov trials to FDA, Health Canada and EU records.

Two kinds of link, never mixed (`method`):
  id        both records carry the same trial identifier (NCT, EudraCT, EU CT number)
  protocol  same sponsor protocol number, no shared registry identifier
  name      the drug name matches an approved product; says nothing about this trial supporting the approval
"""

import html
import re

EU_NUMBER = re.compile(r"(?<!\d)(20\d\d-(\d{6})-\d\d)(-\d\d)?(?!\d)")
NCT = re.compile(r"NCT\d{8}")
CTIS_FIRST_SERIAL = 500000  # EU CT numbers use serials from 500000; EudraCT numbers stay below
DRUG_TYPES = {"DRUG", "BIOLOGICAL", "COMBINATION_PRODUCT"}
MIN_NAME = 4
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


def drug_names(intervention: dict) -> set[str]:
    """Every normalized name an intervention goes by, including the parts of a combination."""
    out = set()
    for raw in [intervention.get("name"), *intervention.get("otherNames", [])]:
        if not raw or _NOT_A_DRUG.search(raw.lower()):
            continue
        brackets = re.findall(r"\(([^)]*)\)", raw)
        for text in [raw, *brackets]:
            out.add(normalize_drug(text))
            out.update(normalize_drug(p) for p in _SPLIT.split(text.lower()))
    return {n for n in out if len(n) >= MIN_NAME}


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


def combination_size(intervention: dict) -> int:
    """How many drugs the intervention's name lists, in or outside brackets (1 for a single drug)."""
    name = (intervention.get("name") or "").lower()
    texts = [re.sub(r"\([^)]*\)", " ", name), *re.findall(r"\(([^)]*)\)", name)]
    return max(1, *(len({n for n in map(normalize_drug, _SPLIT.split(t)) if len(n) >= MIN_NAME}) for t in texts))


def same_company(a: str | None, b: str | None) -> bool:
    """Whether two company names start with the same word."""
    x, y = (re.findall(r"[a-z0-9]+", (t or "").lower())[:1] for t in (a, b))
    return bool(x) and x == y


def match_products(names: set[str], products: list[dict], sponsor: str | None = None) -> list[dict]:
    """Products whose brand is one of `names` or whose ingredients are all in `names`, keeping only the
    matches that cover the most ingredients (a combination beats each of its components). The trial sponsor's
    own products come first, then the earliest approval."""
    hits = []
    for p in products:
        ingredients = p["ingredients"]
        if (ingredients and ingredients <= names) or p["brand"] in names:
            hits.append(p)
    most = max((len(p["ingredients"]) for p in hits), default=0)
    return sorted(
        (p for p in hits if len(p["ingredients"]) == most),
        key=lambda p: (not same_company(p["holder"], sponsor), p["approved"]),
    )


def _product(regulator, product_id, brand, ingredients, approved, holder, url) -> dict:
    return {
        "regulator": regulator,
        "id": product_id,
        "name": brand,
        "brand": normalize_drug(brand),
        "ingredients": frozenset(n for n in map(normalize_drug, ingredients) if n),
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
                )
    return out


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

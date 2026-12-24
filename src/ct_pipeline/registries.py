"""
Links from ClinicalTrials.gov trials to FDA, Health Canada and EU records.

Trial links (`method`):
  id        both records carry the same trial identifier (NCT, EudraCT, EU CT number)
  protocol  same sponsor protocol number, no shared registry identifier
Approved products carry no trial identifier; they are linked through the drug, see drug_names.py.
"""

import html
import re
from datetime import date

EU_NUMBER = re.compile(r"(?<!\d)(20\d\d-(\d{6})-\d\d)(-\d\d)?(?!\d)")
NCT = re.compile(r"NCT\d{8}")
CTIS_FIRST_SERIAL = 500000  # EU CT numbers use serials from 500000; EudraCT numbers stay below
DRUG_TYPES = {"DRUG", "BIOLOGICAL", "COMBINATION_PRODUCT"}
MIN_NAME = 4
DAILYMED_SEARCH = "https://dailymed.nlm.nih.gov/dailymed/search.cfm?query="
MIN_PROTOCOL = 5
MIN_REVIEW_DAYS = 180  # an approval sooner after a trial's primary completion cannot rest on its results
LABEL_LAG_DAYS = 120
ON_MARKET = ("Prescription", "Over-the-counter")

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
_ROUTES = (
    (r"\b(intra)?nasal\b", "NASAL"),
    (r"\binhal", "INHALATION"),
    (r"\b(transdermal|patch)\b", "TRANSDERMAL"),
    (r"\b(ophthalmic|eye drops?)\b", "OPHTHALMIC"),
    (r"\b(topical|cream|ointment)\b", "TOPICAL"),
    (r"\b(oral|tablets?|capsules?)\b", "ORAL"),
)
_ANY_CONDITION = {"disease", "diseases", "infection", "infections", "syndrome", "disorder", "disorders"}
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


def protocol_variants(text: str | None) -> set[str]:
    """Normalized protocol code plus base code with trailing version/amendment suffix stripped."""
    raw = (text or "").strip().upper()
    norm = normalize_protocol(raw)
    if len(norm) < MIN_PROTOCOL:
        return set()
    out = {norm}
    stripped = re.sub(r"(?:[-_/\s]+(?:V\d+|AM\d+|A\d+|REV\d+|\d{1,2}))+$", "", raw)
    base = normalize_protocol(stripped)
    if len(base) >= MIN_PROTOCOL:
        out.add(base)
    return out


def health_canada_links(
    study_ids: dict, by_nct: dict, by_protocol: dict, sponsor: str | None = None
) -> list[tuple[dict, str]]:
    """(portal row, method) pairs: rows naming this NCT, else rows sharing a sponsor protocol code.
    Short or numeric-only protocol codes require a matching sponsor to avoid cross-company collisions."""
    rows = by_nct.get(study_ids["nct_id"], [])
    if rows:
        return [(r, "id") for r in rows]
    found = {}
    for p in study_ids["protocols"]:
        for key in protocol_variants(p):
            strict = key.isdigit() or len(key) < 7
            for r in by_protocol.get(key, []):
                if strict and sponsor and not same_company(r.get("Sponsor"), sponsor):
                    continue
                found[r["Control number"]] = r
    return [(r, "protocol") for r in found.values()]


def index_health_canada(rows: list[dict]) -> tuple[dict, dict]:
    by_nct, by_protocol = {}, {}
    for r in rows:
        ids = set(NCT.findall(r.get("Registry URL") or ""))
        for n in ids:
            by_nct.setdefault(n, []).append(r)
        if not ids:
            for key in protocol_variants(r.get("Protocol number")):
                by_protocol.setdefault(key, []).append(r)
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


def expand_abbreviation(name: str, titles: list[str]) -> list[str]:
    """Longer names for an abbreviation the trial title spells out: 'FF/VI via ELLIPTA' with 'Fluticasone
    Furoate/Vilanterol (FF/VI)' in the title. Longest first; the caller keeps the first that is a known drug."""
    out = []
    for title in filter(None, titles):
        for m in re.finditer(r"\(([A-Z][A-Za-z0-9/+-]{1,9})\)", title):
            if re.search(rf"(?<!\w){re.escape(m[1])}(?!\w)", name):
                words = title[: m.start()].split()[-8:]
                starts = (i for i, w in enumerate(words) if w[:1].lower() == m[1][0].lower())
                out += [" ".join(words[i:]) for i in starts]
    return out


def named_route(name: str | None) -> str | None:
    """The FDA route a trial's drug name spells out ('nasal gel'), if any."""
    return next((route for word, route in _ROUTES if re.search(word, (name or "").lower())), None)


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


def iso_date(digits: str) -> str:
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"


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
        uses = {
            iso_date(s["submission_status_date"])
            for s in r["submissions"]
            if s.get("submission_status") == "AP"
            and s.get("submission_status_date")
            and (s["submission_type"] == "ORIG" or "fficacy" in (s.get("submission_class_code_description") or ""))
        }
        url = "https://www.accessdata.fda.gov/scripts/cder/daf/index.cfm?event=overview.process&ApplNo=" + re.sub(
            r"\D", "", number
        )
        seen = set()
        # strengths differ in status; the product is on the market while any of them is
        for p in sorted(r.get("products", []), key=lambda p: p.get("marketing_status") not in ON_MARKET):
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
                        iso_date(d),
                        r.get("sponsor_name"),
                        url,
                    )
                    | {"status": p.get("marketing_status"), "route": p.get("route"), "use_dates": sorted(uses)}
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
        _product("FDA", number, brand, [], iso_date(d), None, DAILYMED_SEARCH + number) | {"date_is": "first marketed"}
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


def noc_new_uses(nocs: list[dict], brands: list[dict]) -> dict[str, list[tuple[str, str]]]:
    """{BRAND: [(date, Health Canada's wording), ...]} for supplements that added or widened an indication."""
    by_number = {}
    for b in brands:
        by_number.setdefault(b["noc_number"], set()).add((b["noc_br_brandname"] or "").upper())
    out = {}
    for n in nocs:
        reason = " ".join((n.get("noc_reason_supplement") or "").split())
        if re.search(r"\bindicat(ion|ed)\b", reason, re.I):
            for brand in by_number.get(n["noc_number"], ()):
                out.setdefault(brand, []).append((n["noc_date"], reason))
    return {brand: sorted(uses) for brand, uses in out.items()}


def _days_after(done: str, day: str) -> int:
    """Days from the trial's primary completion, given as a date or a month, to `day`."""
    return (date.fromisoformat(day) - date.fromisoformat(f"{done}-01"[:10] if len(done) == 7 else done)).days


def uses_for_trial(uses: list[tuple[str, str]], conditions: list[str], done: str) -> list[tuple[str, str]]:
    """New uses approved long enough after the trial that name its condition, or do not name any disease."""
    wanted = [set(re.findall(r"[a-z]{4,}", c.lower())) - _ANY_CONDITION for c in conditions]
    out = []
    for approved, text in uses:
        words = set(re.findall(r"[a-z]{4,}", text.lower()))
        unspecified = len(words) < 15 and not re.search(r"\b(for|treatment|patients)\b", text, re.I)
        if _days_after(done, approved) >= MIN_REVIEW_DAYS and (unspecified or any(w and w <= words for w in wanted)):
            out.append((approved, "use not stated" if unspecified else text))
    return out


def us_trial_use(products: list[dict], done: str, label_since: str | None) -> str:
    """The FDA approval behind the first label citing the trial; without a citation, approvals granted long
    enough after the trial, which FDA's file does not tie to a disease."""
    dates = sorted({d for p in products for d in p.get("use_dates") or [p["approved"]]})
    if label_since:
        before = [d for d in dates if d <= label_since]
        cited = f"FDA label cites this trial since {label_since}"
        if before and _days_after(before[-1], label_since) <= LABEL_LAG_DAYS:
            return f"{cited}; approval {before[-1]}"
        dates = before
    later = [d for d in dates if done and _days_after(done, d) >= MIN_REVIEW_DAYS]
    first = min(p["approved"] for p in products)
    if not later:
        return cited if label_since else ""
    guess = (
        f"possible: first approved {first}, after the trial"
        if later[0] == first
        else f"possible: new use or data approved {', '.join(later[:2])}; use not stated"
    )
    return f"{cited}; {guess}" if label_since else f"{guess} (no FDA label cites this trial)"


def canada_trial_use(products: list[dict], uses: list[tuple[str, str]], conditions: list[str], done: str) -> str:
    first = min(p["approved"] for p in products)
    if not done:
        return ""
    if _days_after(done, first) >= MIN_REVIEW_DAYS:
        return f"possible: first approved {first}, after the trial"
    found = uses_for_trial(uses, conditions, done)
    return "possible: " + "; ".join(f"{d}, {text}" for d, text in found[:2]) if found else ""


def title_similarity(a: str | None, b: str | None) -> float:
    """Share of words two titles have in common (0-1)."""
    x, y = (set(re.findall(r"[a-z0-9]+", (t or "").lower())) for t in (a, b))
    return len(x & y) / len(x | y) if x and y else 0.0


def label_excerpt(text: str, nct_id: str, before: int = 160, after: int = 60) -> str:
    i = text.find(nct_id)
    return "" if i < 0 else " ".join(text[max(0, i - before) : i + after].split())

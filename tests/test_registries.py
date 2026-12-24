import pytest

from ct_pipeline import registries as reg


def _drug(name, arms, other=(), kind="DRUG"):
    return {"type": kind, "name": name, "armGroupLabels": arms, "otherNames": list(other)}


def test_eu_numbers_split_by_serial_and_ignore_other_ids():
    ident = {
        "orgStudyIdInfo": {"id": "8951-CL-0301"},
        "secondaryIdInfos": [
            {"id": "2017-002567-17", "type": "EUDRACT_NUMBER"},
            {"id": "2024-511365-11-00", "type": "OTHER", "domain": "EU(CTIS)"},
            {"id": "CTR20190258", "type": "REGISTRY"},
        ],
    }
    assert reg.eu_numbers(ident) == {"eudract": {"2017-002567-17"}, "ctis": {"2024-511365-11"}}


def test_health_canada_prefers_nct_over_protocol_number():
    rows = [
        {
            "Control number": "1",
            "Protocol number": "ABC-123",
            "Registry URL": "https://clinicaltrials.gov/study/NCT00000001",
        },
        {"Control number": "2", "Protocol number": "abc 123", "Registry URL": ""},
        {
            "Control number": "3",
            "Protocol number": "ABC-123",
            "Registry URL": "https://clinicaltrials.gov/study/NCT00000009",
        },
    ]
    index = reg.index_health_canada(rows)

    def links(nct_id, *protocols):
        found = reg.health_canada_links({"nct_id": nct_id, "protocols": protocols}, *index)
        return [(r["Control number"], m) for r, m in found]

    assert links("NCT00000001", "ABC-123") == [("1", "id")]
    assert links("NCT00000002", "ABC-123", None) == [("2", "protocol")]
    assert links("NCT00000002", "123") == []


def test_normalize_drug():
    assert reg.normalize_drug("Zolbetuximab-clzb") == "zolbetuximab"
    assert reg.normalize_drug("RIVASTIGMINE HYDROGEN TARTRATE") == "rivastigmine hydrogen"
    assert reg.normalize_drug("Metformin hydrochloride 500 mg tablets") == "metformin"
    assert reg.normalize_drug("Interferon beta-1a") == "interferon beta 1a"


def test_tested_drugs_drop_background_and_comparator():
    arms = [{"label": "A", "type": "EXPERIMENTAL"}, {"label": "B", "type": "ACTIVE_COMPARATOR"}]
    module = {
        "armGroups": arms,
        "interventions": [
            _drug("zolbetuximab", ["A"]),
            _drug("oxaliplatin", ["A", "B"]),
            _drug("placebo", ["B"]),
            _drug("docetaxel", ["B"]),
            _drug("surgery", ["A"], kind="PROCEDURE"),
        ],
    }
    assert [d["name"] for d in reg.tested_drugs(module)] == ["zolbetuximab"]
    module["interventions"] = [_drug("oxaliplatin", ["A", "B"])]
    assert [d["name"] for d in reg.tested_drugs(module)] == ["oxaliplatin"]


def test_fda_products_skip_generics_and_unapproved():
    def app(number, status):
        return {
            "application_number": number,
            "submissions": [
                {"submission_type": "ORIG", "submission_status": status, "submission_status_date": "20241018"},
                {"submission_type": "SUPPL", "submission_status": "AP", "submission_status_date": "20200101"},
            ],
            "products": [{"brand_name": "VYLOY", "active_ingredients": [{"name": "ZOLBETUXIMAB-CLZB"}]}] * 2,
        }

    found = reg.fda_products([app("BLA761365", "AP"), app("ANDA1", "AP"), app("NDA2", "TA")])
    assert [(p["id"], p["approved"], p["ingredient_names"]) for p in found] == [
        ("BLA761365", "2024-10-18", ["ZOLBETUXIMAB-CLZB"])
    ]


def test_noc_products_keep_new_drug_submissions_and_separate_products():
    nocs = [
        {"noc_number": 1, "noc_date": "2020-01-01", "noc_manufacturer_name": "X", "noc_on_submission_type": t}
        for t in ("New Drug Submission (NDS)", "Supplement to a New Drug Submission (SNDS)")
    ]
    ingredients = [
        {"noc_number": 1, "noc_pi_din_product_id": 10, "noc_pi_medic_ingr_name": "DRUGONE"},
        {"noc_number": 1, "noc_pi_din_product_id": 11, "noc_pi_medic_ingr_name": "DRUGTWO"},
    ]
    brands = [{"noc_number": 1, "noc_br_product_id": 10, "noc_br_brandname": "BRANDY"}]
    found = reg.noc_products(nocs, ingredients, brands)
    assert sorted((p["name"] or "", *p["ingredient_names"]) for p in found) == [("", "DRUGTWO"), ("BRANDY", "DRUGONE")]


def test_fda_listed_biologics_fill_the_drugsfda_gap():
    def listing(number, brand, started, category="BLA"):
        return {
            "application_number_or_citation": number,
            "proprietary_name": brand,
            "marketing_start_date": started,
            "marketing_category": category,
        }

    rows = [
        listing("BLA125787", "Casgevy", "20240301"),
        listing("BLA125787", "Casgevy", "20231208"),
        listing("BLA761320", "Lytenava", "20260724"),
        listing("NDA215430", "Auvelity", "20220818", "NDA"),
    ]
    found = reg.fda_listed_biologics(rows, known={"BLA761320"})
    assert [(p["id"], p["approved"], p["date_is"]) for p in found] == [("BLA125787", "2023-12-08", "first marketed")]


def test_large_company_phase3_leaves_out_small_combined_phase_and_academic_trials():
    def study(phases=("PHASE3",), sponsor="INDUSTRY", count=300, kind="DRUG"):
        return {
            "designModule": {"phases": list(phases), "enrollmentInfo": {"count": count}},
            "sponsorCollaboratorsModule": {"leadSponsor": {"class": sponsor}},
            "armsInterventionsModule": {"interventions": [{"type": kind, "name": "Drugone"}]},
        }

    assert reg.is_large_company_phase3(study(), 300)
    for other in ({"phases": ("PHASE2", "PHASE3")}, {"sponsor": "OTHER"}, {"count": 42}, {"kind": "DEVICE"}):
        assert not reg.is_large_company_phase3(study(**other), 300)


def test_expand_abbreviation_uses_the_trial_title():
    title = "Study of Fluticasone Furoate/Vilanterol (FF/VI) Compared to FF in Asthma"
    assert "Fluticasone Furoate/Vilanterol" in reg.expand_abbreviation("FF/VI via ELLIPTA", [title, None])
    assert reg.expand_abbreviation("Placebo", [title]) == []


@pytest.mark.parametrize(
    ("dates", "since", "expected"),
    [
        (
            ["2019-08-16", "2021-12-14"],
            "2021-12-20",
            "FDA label cites this trial since 2021-12-20; approval 2021-12-14",
        ),
        (["2013-05-10"], "2024-06-27", "FDA label cites this trial since 2024-06-27"),
        (["2019-08-16", "2019-12-01"], None, ""),
        (["2020-12-17"], None, "possible: first approved 2020-12-17, after the trial (no FDA label cites this trial)"),
        (
            ["2010-01-01", "2020-12-17"],
            None,
            "possible: new use or data approved 2020-12-17; use not stated (no FDA label cites this trial)",
        ),
    ],
)
def test_us_trial_use(dates, since, expected):
    product = {"approved": dates[0], "use_dates": dates}
    assert reg.us_trial_use([product], "2019-09-26", since) == expected


def test_canada_trial_use_needs_the_trials_condition():
    nocs = [
        {"noc_number": 1, "noc_date": "2022-01-01", "noc_reason_supplement": "New indication: treatment of asthma"},
        {"noc_number": 2, "noc_date": "2022-02-01", "noc_reason_supplement": "New indication for patients with gout"},
        {"noc_number": 3, "noc_date": "2022-03-01", "noc_reason_supplement": "NEW INDICATION"},
        {"noc_number": 4, "noc_date": "2022-04-01", "noc_reason_supplement": "New manufacturing site"},
    ]
    uses = reg.noc_new_uses(nocs, [{"noc_number": i, "noc_br_brandname": "Brand"} for i in (1, 2, 3, 4)])["BRAND"]
    use = reg.canada_trial_use([{"approved": "2010-01-01"}], uses, ["Asthma"], "2020-01")
    assert use == "possible: 2022-01-01, New indication: treatment of asthma; 2022-03-01, use not stated"
    assert reg.canada_trial_use([{"approved": "2010-01-01"}], uses[:2], ["Migraine"], "2020-01") == ""


def test_health_canada_protocol_variants_and_short_code_sponsor_guard():
    rows = [
        {
            "Control number": "101",
            "Protocol number": "ADCT-402-311-01",
            "Registry URL": "",
            "Sponsor": "ADC THERAPEUTICS SA",
        },
        {
            "Control number": "102",
            "Protocol number": "16677",
            "Registry URL": "",
            "Sponsor": "Eli Lilly Canada Inc.",
        },
    ]
    by_nct, by_protocol = reg.index_health_canada(rows)
    # Protocol version/amendment suffix stripped
    hit = reg.health_canada_links(
        {"nct_id": "NCT04384484", "protocols": ["ADCT-402-311"]}, by_nct, by_protocol, sponsor="ADC Therapeutics"
    )
    assert [(r["Control number"], m) for r, m in hit] == [("101", "protocol")]

    # Short numeric protocol code requires matching sponsor
    same = reg.health_canada_links(
        {"nct_id": "NCT03616964", "protocols": ["16677"]}, by_nct, by_protocol, sponsor="Eli Lilly and Company"
    )
    other = reg.health_canada_links(
        {"nct_id": "NCT00000001", "protocols": ["16677"]}, by_nct, by_protocol, sponsor="Pfizer Inc."
    )
    assert [(r["Control number"], m) for r, m in same] == [("102", "protocol")]
    assert other == []

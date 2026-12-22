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


def _product(brand, ingredients, approved, number="1"):
    return reg._product("FDA", number, brand, ingredients, approved, "", "")


def test_combination_beats_its_components_and_earliest_approval_comes_first():
    products = [
        _product("Diovan", ["VALSARTAN"], "1996-12-23"),
        _product("Entresto", ["SACUBITRIL", "VALSARTAN"], "2015-07-07"),
        _product("Entresto Sprinkle", ["SACUBITRIL", "VALSARTAN"], "2024-04-12"),
        _product("Exforge", ["AMLODIPINE BESYLATE", "VALSARTAN"], "2007-06-20"),
    ]
    names = reg.drug_names({"name": "Sacubitril/valsartan (LCZ696)"})
    assert [p["name"] for p in reg.match_products(names, products)] == ["Entresto", "Entresto Sprinkle"]
    assert [p["name"] for p in reg.match_products({"valsartan"}, products)] == ["Diovan"]
    assert reg.match_products({"unknown drug"}, products) == []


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
    assert [(p["id"], p["approved"], p["ingredients"]) for p in found] == [
        ("BLA761365", "2024-10-18", frozenset({"zolbetuximab"}))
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
    assert sorted((p["brand"], *p["ingredients"]) for p in found) == [("", "drugtwo"), ("brandy", "drugone")]


def test_hyphenated_and_partial_combinations():
    axs05 = {"name": "AXS-05 (dextromethorphan-bupropion)"}
    assert {"dextromethorphan", "bupropion"} <= reg.drug_names(axs05)
    assert reg.combination_size(axs05) == 2
    assert reg.combination_size({"name": "Netarsudil 0.01%/latanoprost 0.005% ophthalmic solution"}) == 2
    assert reg.combination_size({"name": "Faricimab (RO6867461)"}) == 1


def test_sponsors_own_product_comes_first():
    avastin = reg._product("FDA", "1", "AVASTIN", ["BEVACIZUMAB"], "2004-02-26", "GENENTECH", "")
    lytenava = reg._product(
        "FDA", "2", "LYTENAVA", ["BEVACIZUMAB-VIKG"], "2026-07-24", "OUTLOOK THERAPEUTICS, INC.", ""
    )

    def first(sponsor):
        return reg.match_products({"bevacizumab"}, [avastin, lytenava], sponsor)[0]["name"]

    assert first("Outlook Therapeutics, Inc.") == "LYTENAVA"
    assert first("Cairo University") == "AVASTIN"

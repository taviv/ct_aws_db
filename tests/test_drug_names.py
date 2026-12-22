import io
import json
import zipfile

import pytest

from ct_pipeline import drug_names as dn
from ct_pipeline import registries as reg


def _record(unii, names, moiety=None):
    return {
        "unii": unii,
        "names": [{"name": n, "type": t, "display_name": t == "of"} for n, t in names],
        "relationships": [{"type": "ACTIVE MOIETY", "related_substance": {"unii": moiety or unii}}],
        "codes": [{"code_system": "INN", "code": "1"}],
    }


SUBSTANCES = [
    dn._substance(r)
    for r in (
        _record("DAB", [("Dabigatran", "of")]),
        _record("DABETEX", [("Dabigatran etexilate", "of"), ("BIBR-1048", "cd"), ("BIBR1048", "cd")], "DAB"),
        _record("DABMES", [("Dabigatran etexilate mesylate", "of")], "DAB"),
        _record("EXA", [("Exagamglogene autotemcel", "of"), ("CTX001", "cd")]),
        _record("BEV", [("Bevacizumab", "of")]),
        _record("RAN", [("Ranibizumab", "of")]),
        _record("DEX", [("Dexamethasone", "of")]),
        _record("BUP", [("Bupropion", "of")]),
        _record("DXM", [("Dextromethorphan", "of")]),
        _record("ONE", [("Drugone", "of"), ("AB-12", "cd")]),
        _record("TWO", [("Drugtwo", "of"), ("AB12", "cd")]),
    )
]


def _product(brand, ingredients, holder="", approved="2020-01-01"):
    return reg._product("FDA", brand, brand, ingredients, approved, holder, "")


PRODUCTS = [
    _product("PRADAXA", ["DABIGATRAN ETEXILATE MESYLATE"], "BOEHRINGER INGELHEIM"),
    _product("Casgevy", ["exagamglogene autotemcel"], "Vertex"),
    _product("Casgevy", [], None),
    _product("AVASTIN", ["BEVACIZUMAB"], "GENENTECH", "2004-02-26"),
    _product("LYTENAVA", ["BEVACIZUMAB-VIKG"], "OUTLOOK THERAPEUTICS, INC.", "2026-07-24"),
    _product("LUCENTIS", ["RANIBIZUMAB"], "GENENTECH"),
    _product("WELLBUTRIN", ["BUPROPION HYDROCHLORIDE"], "GSK"),
    _product("AUVELITY", ["DEXTROMETHORPHAN HYDROBROMIDE", "BUPROPION HYDROCHLORIDE"], "AXSOME"),
]
NAMES = dn.DrugNames(SUBSTANCES, PRODUCTS)


@pytest.mark.parametrize(
    ("name", "other_names", "expected"),
    [
        ("Dabigatran etexilate", [], ("DABETEX",)),
        ("BIBR 1048", [], ("DABETEX",)),
        ("Pradaxa®", [], ("DABMES",)),
        ("CTX001", [], ("EXA",)),
        ("Lucentis alone group", [], ("RAN",)),
        ("Lucentis dexamethasone group", [], ("RAN", "DEX")),
        ("AXS-05 (dextromethorphan-bupropion)", [], ("DXM", "BUP")),
        ("XYZ-999", ["Bevacizumab"], ("BEV",)),
        ("XYZ-999", ["Placebo for bevacizumab"], ()),
        ("Unknown drug", [], ()),
    ],
)
def test_every_kind_of_name_reaches_the_substance(name, other_names, expected):
    assert NAMES.resolve({"name": name, "otherNames": other_names})[0] == expected


def test_a_code_shared_by_two_drugs_is_not_guessed():
    assert NAMES.resolve({"name": "AB-12"}) == ((), "not found")


def _matches(uniis, sponsor="", trial_names=()):
    return [(p["name"], m) for p, m in NAMES.matches(uniis, PRODUCTS, sponsor, set(trial_names))]


def test_salts_and_prodrugs_match_through_the_active_moiety():
    assert _matches(("DABETEX",), "Boehringer Ingelheim") == [("PRADAXA", "own product")]


def test_own_product_comes_before_the_same_drug_from_another_company():
    assert _matches(("BEV",), "Outlook Therapeutics, Inc.") == [("LYTENAVA", "own product"), ("AVASTIN", "same drug")]
    assert _matches(("BEV",)) == [("AVASTIN", "same drug"), ("LYTENAVA", "same drug")]


def test_a_brand_written_in_the_trial_marks_the_own_product():
    generic = _product("RANIBIZUMAB", ["RANIBIZUMAB"], approved="2001-01-01")
    dn.DrugNames(SUBSTANCES, [generic])
    found = NAMES.matches(("RAN",), [generic, *PRODUCTS], "", {"lucentisalonegroup", "ranibizumab"})
    assert [(p["name"], m) for p, m in found] == [("LUCENTIS", "own product"), ("RANIBIZUMAB", "same drug")]


def test_discontinued_products_come_after_marketed_ones():
    old, new = _product("OLD", ["RANIBIZUMAB"], approved="1990-01-01"), _product("NEW", ["RANIBIZUMAB"])
    names = dn.DrugNames(SUBSTANCES, [old | {"status": "Discontinued"}, new])
    products = [old | {"status": "Discontinued", "moieties": new["moieties"], "substances": new["substances"]}, new]
    assert [p["name"] for p, _ in names.matches(("RAN",), products, "", set())] == ["NEW", "OLD"]


def test_moiety_chains_are_followed_to_the_end():
    records = [_record("SALT", [("Drug mesylate", "of")], "DRUG"), _record("DRUG", [("Drug", "of")], "ACID")]
    names = dn.DrugNames([dn._substance(r) for r in records], [])
    assert names.moieties(["SALT"]) == names.moieties(["DRUG"]) == {"ACID"}


def test_components_are_only_offered_when_the_combination_is_missing():
    assert _matches(("DXM", "BUP")) == [("AUVELITY", "same drug")]
    assert _matches(("BUP", "RAN")) == [("LUCENTIS", "one component"), ("WELLBUTRIN", "one component")]


def test_a_brand_without_ingredients_borrows_them_from_another_regulator():
    assert _matches(("EXA",)) == [("Casgevy", "same drug")] * 2


def test_company_codes_have_one_spelling():
    assert NAMES.company_codes(("DABETEX",)) == ["BIBR-1048"]


def test_read_substances_streams_the_export():
    records = [_record("DABETEX", [("Dabigatran etexilate", "of"), ("long systematic name", "sys")], "DAB"), {"x": 1}]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("export.json", json.dumps({"meta": {"a": 1}, "results": records}, indent=2))
    (found,) = dn.read_substances(buffer.getvalue())
    assert (found["unii"], found["moiety"], found["names"]) == ("DABETEX", "DAB", [["Dabigatran etexilate", "of"]])


def test_a_product_given_another_way_is_not_the_own_product():
    patch = _product("PATCH", ["RANIBIZUMAB"], "ACME") | {"route": "TRANSDERMAL"}
    names = dn.DrugNames(SUBSTANCES, [patch])
    assert names.matches(("RAN",), [patch], "Acme", set(), route="NASAL")[0][1] == "same drug, other form"
    assert names.matches(("RAN",), [patch], "Acme", set(), route="TRANSDERMAL")[0][1] == "own product"


def test_a_product_citing_the_trial_comes_first():
    cited = _product("SECOND", ["RANIBIZUMAB"], approved="2022-01-01") | {"id": "BLA2"}
    first = _product("FIRST", ["RANIBIZUMAB"]) | {"id": "BLA1"}
    names = dn.DrugNames(SUBSTANCES, [cited, first])
    found = names.matches(("RAN",), [first, cited], "", set(), cited={"BLA2"})
    assert [(p["name"], m) for p, m in found] == [("SECOND", "own product"), ("FIRST", "same drug")]


def test_hyaluronidase_does_not_make_a_different_drug():
    records = [_record("DARA", [("Daratumumab", "of")]), _record("HYA", [("Hyaluronidase (human recombinant)", "of")])]
    product = _product("FASPRO", ["DARATUMUMAB AND HYALURONIDASE (HUMAN RECOMBINANT)"])
    names = dn.DrugNames([dn._substance(r) for r in records], [product])
    assert names.matches(("DARA",), [product], "", set())[0][1] == "same drug"

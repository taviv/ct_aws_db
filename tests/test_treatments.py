import io
import zipfile

import pytest

from ct_pipeline import drug_names as dn
from ct_pipeline import registries as reg
from ct_pipeline import treatments as tr

ROWS = [
    ("C1", "", tr.DRUG_ROOT),
    ("C2", "C1", "Biological Agent"),
    ("C3", "C2", "Vaccine"),
    ("C4", "C2", "Monoclonal Antibody"),
    ("C5", "C4", "Anti-CD20 Monoclonal Antibody"),
    ("C6", "C5", "Rituximab|ABP 798|Shared code 1"),
    ("C7", "C3", "Pneumococcal 21-valent Conjugate Vaccine|CAPVAXIVE"),
    ("C8", "C1", "Otherdrug|Shared code 1"),
    ("C9", "", "Pneumonia"),
]


def _thesaurus():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("Thesaurus.txt", "".join(f"{c}\turl\t{p}\t{n}\tdef\t\t\t\t\n" for c, p, n in ROWS))
    return tr.read_thesaurus(buffer.getvalue())


def test_read_thesaurus_keeps_drugs_only():
    concepts = {c["names"][0]: c for c in _thesaurus()}
    assert "Pneumonia" not in concepts
    assert concepts["Rituximab"]["above"][0] == "Anti-CD20 Monoclonal Antibody"
    assert "Biological Agent" in concepts["Rituximab"]["above"]


@pytest.mark.parametrize(
    ("substance", "expected"),
    [
        ({"name": "Upadacitinib", "class": "chemical"}, "Small molecule"),
        ({"name": "Tanezumab", "class": "protein", "protein_type": "MONOCLONAL ANTIBODY"}, "Monoclonal antibody"),
        ({"name": "Trastuzumab deruxtecan", "class": "protein"}, "Antibody-drug conjugate"),
        ({"name": "Inclisiran", "class": "nucleicAcid"}, "RNA or DNA medicine"),
        ({"name": "Tisagenlecleucel", "class": "structurallyDiverse"}, "Cell therapy"),
        ({"name": "Exagamglogene autotemcel", "class": "structurallyDiverse"}, "Gene-modified cell therapy"),
        ({"name": "Semaglutide", "class": "protein"}, "Protein or peptide"),
        ({"name": "Collagenase", "class": "mixture", "fda_class": "Collagen-specific Enzyme"}, "Protein or peptide"),
        ({"name": "Rotavirus", "class": "structurallyDiverse", "fda_class": "Live Rotavirus Vaccine"}, "Vaccine"),
        ({"name": "Unknown", "class": "concept"}, tr.NOT_IDENTIFIED),
    ],
)
def test_treatment_type_without_a_thesaurus_entry(substance, expected):
    assert tr.treatment_type(substance, None) == expected


def test_type_from_trial_reads_the_trials_own_words():
    assert tr.type_from_trial({"name": "LRG-002", "description": "A probiotic capsule"}) == "Live bacteria (probiotic)"
    assert tr.type_from_trial({"name": "XYZ-1"}) == tr.NOT_IDENTIFIED


def test_thesaurus_adds_codes_and_vaccines_to_the_drug_names():
    def record(unii, name, kind):
        return {"unii": unii, "name": name, "names": [[name, "of"]], "moiety": unii, "known": True, "class": kind}

    names = dn.DrugNames(
        [record("RTX", "Rituximab", "protein"), record("OTH", "Otherdrug", "chemical")], [], _thesaurus()
    )
    assert names.resolve({"name": "ABP 798"}) == (("RTX",), "NCI Thesaurus")
    assert names.describe(("RTX",))[0] == "Monoclonal antibody"
    vaccine, _ = names.resolve({"name": "Capvaxive"})
    assert vaccine == ("NCIt C7",)
    assert names.describe(vaccine)[0] == "Vaccine"
    assert names.resolve({"name": "Shared code 1"})[0] == ()


def test_a_vaccine_brand_joins_records_that_list_its_antigens():
    def product(name, ingredients):
        return reg._product("EMA", name, name, ingredients, "2020-01-01", "", "")

    antigen = {"unii": "AG", "name": "Antigen mix", "names": [["Antigen mix", "of"]], "moiety": "AG", "known": True}
    products = [product("Capvaxive", []), product("Capvaxive (21-valent vaccine)", ["Antigen mix"])]
    names = dn.DrugNames([antigen], products, _thesaurus())
    assert {p["moieties"] for p in products} == {frozenset({"NCIt C7"})}
    assert names.moieties(["AG"]) == {"NCIt C7"}

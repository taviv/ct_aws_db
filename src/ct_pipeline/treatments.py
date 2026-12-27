"""
What kind of treatment a drug is (small molecule, monoclonal antibody, vaccine, ...) and what it acts on.

The kind comes from the drug's place in the NCI Thesaurus, then from its generic-name ending (-mab, -siran),
then from the FDA substance record. Drugs in neither source are classed from the trial's own wording.
"""

import io
import re
import zipfile

DRUG_ROOT = "Pharmacologic Substance"
NOT_IDENTIFIED = "not identified"
PROTEIN = "Protein or peptide"
BIOLOGICAL = "Biological material"
KINDS = [
    (label, re.compile(pattern, re.I))
    for label, pattern in (
        ("Vaccine", r"\bvaccine\b"),
        ("RNA or DNA medicine", r"\bantisense oligonucleotide|\bsiRNA\b|\w(?:siran|nersen|virsen|dirsen|rsen)\b"),
        ("Gene-modified cell therapy", r"genetically[- ]engineered cell|\w(?:temcel|cabtagene \w+)\b"),
        ("Cell therapy", r"\bcell therapy agent\b|\w(?:leucel|cel-t)\b"),
        ("Gene therapy", r"\bgene therapy agent\b|\w(?:parvovec|repvec|denovec)\b"),
        ("Radiopharmaceutical", r"\bradiopharmaceutical|\bradioimmunoconjugate|\blutetium\b"),
        (
            "Antibody-drug conjugate",
            r"\bantibody[- ]drug conjugate|\w(?:mab (?:\w*tansine|vedotin|\w*tecan|ozogamicin))\b",
        ),
        ("Bispecific antibody", r"\bbispecific\b.*\bantibody\b"),
        ("Fusion protein", r"\bfusion protein\b|\w{3}cept\b"),
        ("Monoclonal antibody", r"\bmonoclonal antibody\b|\w{3}mab\b"),
        ("Immune globulin", r"\bimmune globulin\b|\bimmunoglobulin\b.*\bhuman\b|\bhuman\b.*\bimmunoglobulin\b"),
        ("Live bacteria (probiotic)", r"\bprobiotic|\blactobacill|\bbifidobacteri"),
    )
]
SUBSTANCE_KINDS = {
    "chemical": "Small molecule",
    "nucleicAcid": "RNA or DNA medicine",
    "protein": PROTEIN,
    "polymer": "Other chemical (polymer or mineral)",
    "structurallyDiverse": BIOLOGICAL,
}
_BROAD = {
    DRUG_ROOT,
    "Biological Agent",
    "Antineoplastic Agent",
    "Antineoplastic Biological Agent",
    "Immunotherapeutic Agent",
    "Monoclonal Antibody",
    "Vaccine",
    "Therapeutic Hormone",
    "Bispecific Antibody",
    "Immunoconjugate",
    "Therapeutic Fc Fusion Protein",
}


def read_thesaurus(archive: bytes) -> list[dict]:
    """Drug concepts of the NCI Thesaurus flat file: preferred name first, then synonyms, codes and brands."""
    with zipfile.ZipFile(io.BytesIO(archive)) as z, z.open(z.namelist()[0]) as f:
        rows = [line.rstrip("\n").split("\t") for line in io.TextIOWrapper(f, "utf-8")]
    parents = {r[0]: r[2].split("|") for r in rows}
    names = {r[0]: r[3].split("|") for r in rows}
    out = []
    for code in names:
        above, level = [], [code]
        while level := [p for c in level for p in parents.get(c, []) if p in names and p not in above]:
            above += dict.fromkeys(level)
        above = [names[c][0] for c in above]
        if DRUG_ROOT in above:
            out.append({"code": code, "names": list(dict.fromkeys(names[code])), "above": above})
    return out


def kind_in(text: str) -> str | None:
    return next((label for label, pattern in KINDS if pattern.search(text)), None)


def treatment_type(substance: dict, concept: dict | None) -> str:
    named = kind_in(substance["name"])
    if named == "Gene therapy":  # the thesaurus files some of these under vaccines, for their virus carrier
        return named
    if concept:
        # one ancestor at a time: words from two different ancestors must not combine into a match
        found = {kind_in(text) for text in concept["above"]}
        for label, _ in KINDS:
            if label in found:
                return label
    if substance.get("protein_type") == "MONOCLONAL ANTIBODY":
        return named or "Monoclonal antibody"
    fda_class = substance.get("fda_class") or ""
    if kind := named or kind_in(fda_class) or (PROTEIN if re.search(r"\benzyme$", fda_class, re.I) else None):
        return kind
    return SUBSTANCE_KINDS.get(substance.get("class"), NOT_IDENTIFIED)


def type_from_trial(intervention: dict) -> str:
    """For drugs no reference source knows: the kind the trial itself names, or 'not identified'."""
    texts = [intervention.get("name"), *(intervention.get("otherNames") or []), intervention.get("description")]
    return next((kind for t in texts if t and (kind := kind_in(t))), NOT_IDENTIFIED)


def acts_on(substance: dict, concept: dict | None) -> str:
    """FDA pharmacologic class; failing that the molecular target, then the closest thesaurus class."""
    if substance.get("fda_class"):
        return substance["fda_class"]
    if substance.get("targets"):
        return "; ".join(substance["targets"][:2])
    above = concept["above"][:1] if concept else []
    return next((c.lower() if c.istitle() else c for c in above if c not in _BROAD), "")

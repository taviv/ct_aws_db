"""
Results papers of a trial, from PubMed.

PubMed records carry the NCT number, either as an indexed trial id or in the abstract, and ClinicalTrials.gov
lists papers too. Many of those are protocols, reviews or side studies, so candidates are ranked to put the
paper that first reports the trial's results at the top.
"""

import re
import xml.etree.ElementTree as ET

NCT = re.compile(r"NCT\s?\d{8}")
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
TRIAL_TYPES = {"Randomized Controlled Trial", "Clinical Trial, Phase III", "Equivalence Trial"}
NOT_RESULTS = {
    "Clinical Trial Protocol",
    "Review",
    "Systematic Review",
    "Meta-Analysis",
    "Network Meta-Analysis",
    "Comment",
    "Editorial",
    "Letter",
    "News",
    "Published Erratum",
}
_DESIGN_TITLE = re.compile(
    r"\b(protocol|rationale|study design|trial design|design of|design and|baseline characteristics)\b", re.I
)
_SIDE_TITLE = re.compile(
    r"\b(post[- ]?hoc|pooled|subgroup|sub-?study|integrated|mapping|exploratory|predictors?|indirect comparison|"
    r"(secondary|resistance|cost|economic) analys[ie]s|cost-effectiveness)\b",
    re.I,
)
_CONCLUSION = re.compile(r"conclu|interpret", re.I)


def listed_pmids(references_module: dict) -> dict[str, str]:
    """{PMID: type} for the papers a ClinicalTrials.gov record lists, without its background reading."""
    return {
        r["pmid"]: r.get("type", "")
        for r in references_module.get("references", [])
        if r.get("pmid") and r.get("type") != "BACKGROUND"
    }


def _text(node) -> str:
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def _published(article) -> str:
    """Earliest full date PubMed gives (electronic or print), as YYYY-MM-DD, YYYY-MM or YYYY."""
    dates = []
    for d in article.findall(".//Article/ArticleDate") + article.findall(".//JournalIssue/PubDate"):
        year = d.findtext("Year") or (d.findtext("MedlineDate") or "")[:4]
        month, day = d.findtext("Month") or "", d.findtext("Day") or ""
        month = month if month.isdigit() else str(MONTHS.get(month[:3].lower(), ""))
        if year:
            dates.append("-".join([year] + [p.zfill(2) for p in ((month, day) if month and day else (month,)) if p]))
    return min(dates, key=lambda d: (d[:4], d[4:] or "~"), default="")


def _conclusion(sections: list[tuple[str, str]]) -> str:
    """The labelled conclusion, else the last two sentences of the abstract."""
    labelled = [text for label, text in sections if _CONCLUSION.search(label)]
    if labelled:
        return " ".join(labelled)
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z(])", " ".join(text for _, text in sections))
    return " ".join(sentences[-2:])


def parse_articles(xml: bytes) -> list[dict]:
    out = []
    for a in ET.fromstring(xml).findall("PubmedArticle"):
        sections = [
            (f"{s.get('Label') or ''} {s.get('NlmCategory') or ''}", _text(s))
            for s in a.findall("./MedlineCitation/Article/Abstract/AbstractText")
        ]
        text = " ".join([_text(a.find(".//ArticleTitle"))] + [t for _, t in sections])
        doi = [i.text for i in a.findall("./PubmedData/ArticleIdList/ArticleId") if i.get("IdType") == "doi"]
        out.append(
            {
                "pmid": a.findtext("./MedlineCitation/PMID"),
                "title": _text(a.find(".//ArticleTitle")),
                "journal": a.findtext(".//Journal/ISOAbbreviation") or "",
                "published": _published(a),
                "doi": (doi or [""])[0],
                "types": {_text(t) for t in a.findall(".//PublicationType")},
                "conclusion": _conclusion(sections),
                "cites": {n.replace(" ", "") for n in NCT.findall(text)},
                "indexed": {
                    n
                    for n in map(_text, a.findall(".//DataBank/AccessionNumberList/AccessionNumber"))
                    if NCT.fullmatch(n)
                },
            }
        )
    return out


def is_side_study(article: dict) -> bool:
    return bool(_SIDE_TITLE.search(article["title"]))


def results_papers(nct_id: str, articles: list[dict], listed: dict[str, str], started: str = "") -> list[dict]:
    """Papers likely to report this trial's results, the main one first: not a side study, then tagged by PubMed as
    a phase 3 or randomized trial, then the earliest. Papers that never name the trial in the abstract are used
    only when none does, and papers older than the trial never."""

    def is_results(a):
        too_early = a["published"][:7] < started[: len(a["published"][:7])]
        return not (too_early or a["types"] & NOT_RESULTS or _DESIGN_TITLE.search(a["title"]))

    def names_trial(a):
        return nct_id in a["cites"] or listed.get(a["pmid"]) == "RESULT"

    candidates = [a for a in articles if is_results(a)]
    found = [a for a in candidates if names_trial(a)] or [a for a in candidates if a["types"] & TRIAL_TYPES]
    return sorted(found, key=lambda a: (is_side_study(a), not a["types"] & TRIAL_TYPES, a["published"]))

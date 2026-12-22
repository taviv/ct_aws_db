from ct_pipeline import publications as pub

NCT_ID = "NCT01234567"


def _article(pmid, year, title="Drug versus placebo", types=("Journal Article",), abstract=None, indexed=NCT_ID):
    sections = abstract or [("CONCLUSIONS", f"It worked. ({NCT_ID})")]
    text = "".join(f'<AbstractText Label="{label}">{t}</AbstractText>' for label, t in sections)
    kinds = "".join(f"<PublicationType>{t}</PublicationType>" for t in types)
    return f"""<PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>
        <Journal><JournalIssue><PubDate><Year>{year}</Year><Month>Mar</Month></PubDate></JournalIssue>
        <ISOAbbreviation>J Test</ISOAbbreviation></Journal><ArticleTitle>{title}</ArticleTitle>
        <Abstract>{text}</Abstract><PublicationTypeList>{kinds}</PublicationTypeList>
        <DataBankList><DataBank><AccessionNumberList><AccessionNumber>{indexed}</AccessionNumber>
        </AccessionNumberList></DataBank></DataBankList></Article></MedlineCitation>
        <PubmedData><ArticleIdList><ArticleId IdType="doi">10.1/{pmid}</ArticleId></ArticleIdList></PubmedData>
        </PubmedArticle>"""


def _parse(*articles):
    return pub.parse_articles(f"<PubmedArticleSet>{''.join(articles)}</PubmedArticleSet>".encode())


def _ranked(*articles, listed=None):
    return [a["pmid"] for a in pub.results_papers(NCT_ID, _parse(*articles), listed or {})]


RCT = ("Journal Article", "Randomized Controlled Trial")


def test_parse_articles():
    (a,) = _parse(_article("1", 2021))
    assert (a["pmid"], a["journal"], a["published"], a["doi"]) == ("1", "J Test", "2021-03", "10.1/1")
    assert a["conclusion"] == f"It worked. ({NCT_ID})"
    assert a["cites"] == a["indexed"] == {NCT_ID}


def test_unlabelled_abstract_uses_its_last_sentences():
    (a,) = _parse(_article("1", 2021, abstract=[("", "We did a trial. It had 10 people. It failed.")]))
    assert a["conclusion"] == "It had 10 people. It failed."


def test_main_trial_report_comes_before_early_reports_and_side_studies():
    early = _article("1", 2019, types=("Journal Article", "Clinical Trial"))
    main = _article("2", 2021, types=RCT)
    later = _article("3", 2022, types=RCT)
    assert _ranked(early, later, main) == ["2", "3", "1"]


def test_protocols_and_reviews_are_not_results():
    assert not _ranked(
        _article("1", 2019, types=("Clinical Trial Protocol",)),
        _article("2", 2019, title="Rationale and design of the trial"),
        _article("3", 2022, types=("Review",)),
    )


def test_papers_only_indexed_with_the_trial_are_a_fallback():
    silent = [("CONCLUSIONS", "It worked.")]
    indexed, named = _article("1", 2019, types=RCT, abstract=silent), _article("2", 2021)
    assert _ranked(indexed, named) == ["2"]
    assert _ranked(indexed) == ["1"]
    assert _ranked(_article("1", 2019, abstract=silent)) == []
    assert _ranked(_article("1", 2019, abstract=silent), listed={"1": "RESULT"}) == ["1"]


def test_background_reading_is_not_a_paper_of_the_trial():
    refs = [{"pmid": "1", "type": "BACKGROUND"}, {"pmid": "2", "type": "DERIVED"}, {"citation": "no id"}]
    assert pub.listed_pmids({"references": refs}) == {"2": "DERIVED"}


def test_side_studies_come_last_and_older_papers_are_dropped():
    post_hoc = _article("1", 2020, title="Viral load: post hoc analyses of a trial", types=RCT)
    main, before = _article("2", 2021), _article("3", 2015, types=RCT)
    found = pub.results_papers(NCT_ID, _parse(post_hoc, main, before), {}, started="2018-05-01")
    assert [a["pmid"] for a in found] == ["2", "1"]

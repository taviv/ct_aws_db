from ct_pipeline import registry_agent as agent


def _sample_ps():
    return {
        "identificationModule": {
            "nctId": "NCT04689828",
            "acronym": "PSMAfore",
            "briefTitle": "Study of 177Lu-PSMA-617 in Metastatic Castration-Resistant Prostate Cancer",
            "officialTitle": "A Phase 3 Study Comparing 177Lu-PSMA-617 vs ARPI in mCRPC (PSMAfore)",
            "orgStudyIdInfo": {"id": "CAAA617B12302"},
            "secondaryIdInfos": [{"id": "2023-507772-50-00"}],
        },
        "statusModule": {
            "startDateStruct": {"date": "2021-06-15"},
            "primaryCompletionDateStruct": {"date": "2023-06-21"},
            "completionDateStruct": {"date": "2025-03-01"},
        },
        "designModule": {"phases": ["PHASE3"], "enrollmentInfo": {"count": 468}},
        "sponsorCollaboratorsModule": {"leadSponsor": {"name": "Novartis Pharmaceuticals"}},
        "conditionsModule": {"conditions": ["Metastatic Castration-Resistant Prostate Cancer"]},
        "descriptionModule": {"briefSummary": "Phase 3 randomized study of Pluvicto in taxane-naive mCRPC."},
    }


def _sample_label():
    return {
        "openfda": {"brand_name": ["PLUVICTO"], "application_number": ["NDA215833"]},
        "effective_time": "20250401",
        "indications_and_usage": [
            "PLUVICTO is indicated for the treatment of adult patients with PSMA-positive mCRPC."
        ],
        "clinical_studies": [
            "14.1 PSMAfore (NCT04689828) was a randomized, multicenter, open-label Phase 3 trial in 468 patients "
            "with PSMA-positive mCRPC who had progressed on an ARPI."
        ],
    }


def test_extract_label_snippets_finds_acronym_and_nct():
    snippet = agent.extract_label_snippets(_sample_label(), ["NCT04689828", "PSMAfore"])
    assert "NDA215833" in snippet
    assert "PSMAfore (NCT04689828)" in snippet
    assert "Indications and Usage" in snippet


def test_build_dossier_populates_allowed_ids_and_corpus():
    ps = _sample_ps()
    links = [
        {
            "source": "Health Canada: trial portal",
            "method": "id",
            "record_id": "249517",
            "record_title": "PSMAfore study",
            "record_detail": "Completed; Novartis",
            "record_date": "2021-05-01",
            "check": "protocol number matches",
        },
        {
            "source": "EU: EudraCT register",
            "method": "id",
            "record_id": "2020-003969-19",
            "check": "not checked automatically",
        },
    ]
    drugs = [
        {
            "name_in_trial": "177Lu-PSMA-617",
            "generic_name": "lutetium lu 177 vipivotide tetraxetan",
            "treatment_type": "Radiopharmaceutical",
            "company_codes": "AAA617",
            "match_us": "own product",
            "brand_us": "PLUVICTO",
            "record_us": "NDA215833",
            "approved_us": "2022-03-23",
            "match_eu": "own product",
            "brand_eu": "PLUVICTO",
            "record_eu": "EMEA/H/C/005483",
            "approved_eu": "2022-12-09",
            "match_ca": "none found",
        }
    ]
    paper = {
        "pmid": "39288781",
        "journal": "Lancet",
        "published": "2024-09-15",
        "paper_title": "PSMAfore results",
        "conclusion": "Significantly prolonged rPFS.",
    }
    dossier, allowed_ids, corpus = agent.build_dossier(
        ps, links, drugs, paper, fda_labels_by_app={"NDA215833": _sample_label()}
    )
    assert {"NCT04689828", "249517", "NDA215833", "EMEA/H/C/005483", "39288781"} <= allowed_ids
    assert "PSMAfore (NCT04689828)" in corpus
    # Unchecked EudraCT placeholder must not enter the evidence corpus
    assert "not checked automatically" not in corpus
    assert "TRIAL: NCT04689828 (PSMAfore)" in dossier


def test_validate_verification_guardrails():
    corpus = "FDA Label NDA215833: 14.1 PSMAfore (NCT04689828) was a randomized Phase 3 trial in 468 patients."
    allowed = {"NCT04689828", "NDA215833", "249517"}

    # 1. Valid verified claim passes untouched
    good = {
        "eu_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": "none"},
        "canada_registry": {"status": "Possible", "record_id": "249517", "evidence_quote": "", "reason": "matches"},
        "results_paper": {
            "status": "Unverified",
            "pmid": "",
            "met_primary_endpoint": "none",
            "shared_paper": False,
            "evidence_quote": "",
            "reason": "none",
        },
        "regulatory_approval": {
            "status": "Verified",
            "us_record_id": "NDA215833",
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": "PSMAfore (NCT04689828) was a randomized Phase 3 trial",
            "reason": "Cited in PLUVICTO FDA label",
            "flags": [],
        },
    }
    res = agent.validate_verification(good, allowed, corpus)
    assert res["regulatory_approval"]["status"] == "Verified"
    assert res["regulatory_approval"]["quote_found"] is True
    assert res["guardrail_notes"] == []

    # 2. Hallucinated ID and fabricated quote are caught and downgraded
    bad = {
        "eu_registry": {
            "status": "Verified",
            "record_id": "2099-999999-99",
            "evidence_quote": "invented EU text",
            "reason": "guessed",
        },
        "canada_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "results_paper": {
            "status": "Verified",
            "pmid": "99999999",
            "met_primary_endpoint": "no",
            "shared_paper": False,
            "evidence_quote": "",
            "reason": "",
        },
        "regulatory_approval": {
            "status": "Verified",
            "us_record_id": "NDA215833",
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": "completely fabricated FDA approval quote",
            "reason": "hallucinated",
            "flags": [],
        },
    }
    res2 = agent.validate_verification(bad, allowed, corpus)
    assert res2["eu_registry"]["record_id"] == ""
    assert res2["eu_registry"]["status"] == "Unverified"
    assert res2["results_paper"]["pmid"] == ""
    assert res2["results_paper"]["status"] == "Unverified"
    # Fabricated quote downgrades Verified -> Possible; negative endpoint then downgrades to Unverified
    assert res2["regulatory_approval"]["status"] == "Unverified"
    assert "negative_trial" in res2["regulatory_approval"]["flags"]
    assert any("quote_not_found" in n for n in res2["guardrail_notes"])


def test_tool_executor_and_agent_navigation_loop():
    hc_rows = [
        {
            "Control number": "249517",
            "Protocol number": "CAAA617B12302",
            "Official protocol title": "PSMAfore Phase 3 study of 177Lu-PSMA-617 in mCRPC",
            "Sponsor": "Novartis Pharmaceuticals Canada Inc.",
            "Treatment": "177Lu-PSMA-617",
            "Approved": "2021-05-01",
            "Registry URL": "",
        }
    ]
    executor = agent.ToolExecutor(
        hc_rows=hc_rows,
        noc_uses={"PLUVICTO": [("2025-05-01", "New indication for taxane-naive mCRPC")]},
        fetch_fda_label=lambda app: _sample_label() if app == "NDA215833" else None,
        fetch_ctis_record=lambda num: None,
        search_ctis_api=lambda q: [],
        search_pubmed_api=lambda q: [],
    )

    class FakeBedrock:
        def __init__(self):
            self.calls = 0

        def converse(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return {
                    "usage": {"inputTokens": 1000, "outputTokens": 100},
                    "output": {
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "toolUse": {
                                        "toolUseId": "t1",
                                        "name": "search_fda_label",
                                        "input": {"application_number": "NDA215833", "query": "PSMAfore"},
                                    }
                                },
                                {
                                    "toolUse": {
                                        "toolUseId": "t2",
                                        "name": "search_health_canada",
                                        "input": {"query": "CAAA617B12302", "sponsor": "Novartis"},
                                    }
                                },
                            ],
                        }
                    },
                }
            return {
                "usage": {"inputTokens": 1600, "outputTokens": 200},
                "output": {
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "toolUse": {
                                    "toolUseId": "t3",
                                    "name": agent.FINAL_TOOL,
                                    "input": {
                                        "eu_registry": {
                                            "status": "Unverified",
                                            "record_id": "",
                                            "evidence_quote": "",
                                            "reason": "no CTIS match",
                                        },
                                        "canada_registry": {
                                            "status": "Verified",
                                            "record_id": "249517",
                                            "evidence_quote": "Control=249517 | Protocol=CAAA617B12302",
                                            "reason": "Protocol and sponsor match",
                                        },
                                        "results_paper": {
                                            "status": "Unverified",
                                            "pmid": "",
                                            "met_primary_endpoint": "none",
                                            "shared_paper": False,
                                            "evidence_quote": "",
                                            "reason": "not checked",
                                        },
                                        "regulatory_approval": {
                                            "status": "Verified",
                                            "us_record_id": "NDA215833",
                                            "eu_record_id": "",
                                            "ca_record_id": "",
                                            "evidence_quote": "PSMAfore (NCT04689828) was a randomized, multicenter",
                                            "reason": "PLUVICTO label explicitly cites PSMAfore",
                                            "flags": [],
                                        },
                                    },
                                }
                            }
                        ],
                    }
                },
            }

    runner = agent.BedrockRegistryAgent("us.amazon.nova-lite-v1:0", client=FakeBedrock())
    out = runner.verify("TRIAL: NCT04689828 (PSMAfore)", {"NCT04689828"}, "", executor)
    assert len(out["trace"]) == 2
    assert out["result"]["regulatory_approval"]["status"] == "Verified"
    assert out["result"]["canada_registry"]["status"] == "Verified"
    assert out["result"]["canada_registry"]["record_id"] == "249517"
    assert out["usage"] == {"inputTokens": 2600, "outputTokens": 300}
    assert out["cost_usd"] is not None and out["cost_usd"] > 0


def test_score_against_gold():
    results = {
        "NCT04689828": {
            "trace": [],
            "result": {
                "regulatory_approval": {"status": "Verified"},
                "eu_registry": {"status": "Unverified"},
                "canada_registry": {"status": "Possible"},
                "guardrail_notes": [],
            },
        }
    }
    gold = [
        {"nct_id": "NCT04689828", "drug": "Pluvicto", "approval": "Verified", "eu": "Unverified", "canada": "Possible"}
    ]
    score = agent.score_against_gold(results, gold)
    assert score["totals"] == {"approval": [1, 1], "eu": [1, 1], "canada": [1, 1]}


def test_search_hc_handles_single_token_control_number_and_nct():
    hc_rows = [
        {
            "Control number": "251231",
            "Protocol number": "ADCT-402-311",
            "Official protocol title": "LOTIS 5 Phase 3 study",
            "Sponsor": "ADC THERAPEUTICS SA",
            "Treatment": "Loncastuximab tesirine",
            "Approved": "2021-06-01",
            "Registry URL": "https://clinicaltrials.gov/study/NCT04384484",
        }
    ]
    executor = agent.ToolExecutor(
        hc_rows=hc_rows,
        noc_uses={},
        fetch_fda_label=lambda app: None,
        fetch_ctis_record=lambda num: None,
        search_ctis_api=lambda q: [],
        search_pubmed_api=lambda q: [],
    )
    text_by_cid, ids_by_cid, _ = executor.run("search_health_canada", {"query": "251231"})
    assert "251231" in ids_by_cid
    assert "ADCT-402-311" in text_by_cid

    text_by_nct, ids_by_nct, _ = executor.run("search_health_canada", {"query": "NCT04384484"})
    assert "251231" in ids_by_nct
    assert "LOTIS 5" in text_by_nct


def test_validate_verification_sets_shared_paper_deterministically():
    corpus = "PMID 42981569 Check: NCT number in the abstract; also reports NCT06347003"
    raw = {
        "eu_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "canada_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "results_paper": {
            "status": "Verified",
            "pmid": "42981569",
            "met_primary_endpoint": "yes",
            "shared_paper": False,
            "evidence_quote": "",
            "reason": "",
        },
        "regulatory_approval": {
            "status": "Possible",
            "us_record_id": "",
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": "",
            "reason": "indication aligns",
            "flags": [],
        },
    }
    res = agent.validate_verification(raw, {"42981569"}, corpus)
    assert res["results_paper"]["shared_paper"] is True
    assert "shared_paper" in res["regulatory_approval"]["flags"]


def test_validate_verification_downgrades_possible_when_no_paper():
    raw = {
        "eu_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "canada_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "results_paper": {
            "status": "Unverified",
            "pmid": "",
            "met_primary_endpoint": "none",
            "shared_paper": False,
            "evidence_quote": "",
            "reason": "no paper",
        },
        "regulatory_approval": {
            "status": "Possible",
            "us_record_id": "",
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": "",
            "reason": "guessed",
            "flags": [],
        },
    }
    res = agent.validate_verification(raw, set(), "")
    assert res["regulatory_approval"]["status"] == "Unverified"
    assert "missing_evidence" in res["regulatory_approval"]["flags"]


def test_validate_verification_clamps_unchecked_eudract_to_probable():
    raw = {
        "eu_registry": {
            "status": "Verified",
            "record_id": "2018-005030-38",
            "evidence_quote": "Protocol number matches",
            "reason": "claimed verified",
        },
        "canada_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "results_paper": {
            "status": "Unverified",
            "pmid": "",
            "met_primary_endpoint": "none",
            "shared_paper": False,
            "evidence_quote": "",
            "reason": "",
        },
        "regulatory_approval": {
            "status": "Unverified",
            "us_record_id": "",
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": "",
            "reason": "",
            "flags": [],
        },
    }
    # Evidence corpus has "Protocol number matches" (e.g. from HC), NOT the EudraCT ID itself
    res = agent.validate_verification(raw, {"2018-005030-38"}, "Health Canada: Protocol number matches")
    assert res["eu_registry"]["status"] == "Possible"
    assert any("unchecked_eudract" in n for n in res["guardrail_notes"])


def test_validate_verification_rejects_generic_indication_quote():
    corpus = (
        "FDA Label BLA125387 (EYLEA, effective 20240101)\n"
        "Indications and Usage: EYLEA is indicated for the treatment of Diabetic Macular Edema (DME).\n"
        "Clinical Studies (no query match; opening excerpt): VIVID and VISTA were randomized trials."
    )
    raw = {
        "eu_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "canada_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "results_paper": {
            "status": "Verified",
            "pmid": "35412227",
            "met_primary_endpoint": "yes",
            "shared_paper": False,
            "evidence_quote": "",
            "reason": "",
        },
        "regulatory_approval": {
            "status": "Verified",
            "us_record_id": "BLA125387",
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": "EYLEA is indicated for the treatment of Diabetic Macular Edema (DME).",
            "reason": "generic indication",
            "flags": [],
        },
    }
    res = agent.validate_verification(raw, {"NCT02818998", "BLA125387", "35412227"}, corpus)
    assert res["regulatory_approval"]["status"] == "Possible"
    assert any("generic_indication_quote" in n for n in res["guardrail_notes"])


def test_validate_verification_anchors_direct_fda_label_nct_citation():
    corpus = (
        "FDA Label BLA761121 (POLIVY, effective 20240101)\n"
        "Clinical Studies excerpts:\n"
        "[match 'NCT03274492']: ...The efficacy of POLIVY was evaluated in POLARIX (NCT03274492), a randomized trial..."
    )
    raw = {
        "eu_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "canada_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
        "results_paper": {
            "status": "Verified",
            "pmid": "34904799",
            "met_primary_endpoint": "yes",
            "shared_paper": False,
            "evidence_quote": "",
            "reason": "",
        },
        "regulatory_approval": {
            "status": "Verified",
            "us_record_id": "BLA761121",
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": "The model paraphrased instead of copying verbatim",
            "reason": "explicitly cites trial",
            "flags": [],
        },
    }
    res = agent.validate_verification(raw, {"NCT03274492", "BLA761121", "34904799"}, corpus)
    assert res["regulatory_approval"]["status"] == "Verified"
    assert "NCT03274492" in res["regulatory_approval"]["evidence_quote"]
    assert res["regulatory_approval"]["quote_found"] is True


def test_validate_verification_clamps_empty_registry_id_and_empty_product_possible():
    raw = {
        "eu_registry": {"status": "Possible", "record_id": "", "evidence_quote": "", "reason": "none"},
        "canada_registry": {"status": "Possible", "record_id": "", "evidence_quote": "", "reason": "none"},
        "results_paper": {
            "status": "Verified",
            "pmid": "37224196",
            "met_primary_endpoint": "yes",
            "shared_paper": False,
            "evidence_quote": "",
            "reason": "",
        },
        "regulatory_approval": {
            "status": "Possible",
            "us_record_id": "",
            "eu_record_id": "",
            "ca_record_id": "",
            "evidence_quote": "",
            "reason": "no matched product",
            "flags": [],
        },
    }
    res = agent.validate_verification(raw, {"37224196"}, "")
    assert res["eu_registry"]["status"] == "Unverified"
    assert res["canada_registry"]["status"] == "Unverified"
    assert res["regulatory_approval"]["status"] == "Unverified"


def test_validate_verification_negative_trial_downgrades_verified_and_direct_hit_sets_app():
    corpus = "FDA Label BLA761121 (POLIVY):\n  [match 'NCT03274492']: POLARIX (NCT03274492) was a randomized trial."
    raw_neg = {
        "results_paper": {
            "status": "Verified",
            "pmid": "11111111",
            "met_primary_endpoint": "no",
            "shared_paper": False,
        },
        "regulatory_approval": {
            "status": "Verified",
            "us_record_id": "BLA761121",
            "evidence_quote": "POLARIX (NCT03274492) was a randomized trial.",
            "flags": ["negative_trial"],
        },
    }
    res_neg = agent.validate_verification(raw_neg, {"NCT03274492", "BLA761121", "11111111"}, corpus)
    assert res_neg["regulatory_approval"]["status"] == "Unverified"

    raw_wrong_app = {
        "results_paper": {"status": "Verified", "pmid": "11111111", "met_primary_endpoint": "yes"},
        "regulatory_approval": {
            "status": "Possible",
            "us_record_id": "NDA000001",
            "evidence_quote": "",
            "flags": [],
        },
    }
    res_hit = agent.validate_verification(raw_wrong_app, {"NCT03274492", "BLA761121", "NDA000001", "11111111"}, corpus)
    assert res_hit["regulatory_approval"]["status"] == "Verified"
    assert res_hit["regulatory_approval"]["us_record_id"] == "BLA761121"


import json

import pytest

from ct_pipeline import query_api
from ct_pipeline.build import build_snapshot
from ct_pipeline.queries import ALL_QUERIES, build_query
from ct_pipeline.transform import transform_page

from .conftest import make_study, ndjson


@pytest.fixture
def snapshot(settings, store, site_store):
    studies = [
        make_study("NCT1", phases=["PHASE1"], start="2019-01-01", completion="2020-01-01", countries=("France",)),
        make_study(
            "NCT2", phases=["PHASE1"], start="2019-01-01", completion="2019-07-01", countries=("France", "Germany")
        ),
        make_study(
            "NCT3", phases=["PHASE3"], start="2018-01-01", completion="2021-01-01", countries=("United States",)
        ),
        make_study("NCT4", phases=["PHASE3"], status="RECRUITING", completion="2027-01-01"),
    ]
    store.put_bytes("raw/R1/page_0001.ndjson", ndjson(studies))
    transform_page(settings, store, "R1", "raw/R1/page_0001.ndjson")
    build_snapshot(settings, store, site_store, "R1", "full", "2024-01-01T00:00:00+00:00")
    query_api._state.update(run_id=None, con=None, checked_at=0.0)
    yield
    query_api._state.update(run_id=None, con=None, checked_at=0.0)


def call(settings, store, **params):
    resp = query_api.handle({"queryStringParameters": params}, settings, store)
    return resp["statusCode"], json.loads(resp["body"]), resp["headers"]


def test_every_query_builds_with_all_filters():
    filters = {"phase": "PHASE1", "year": 2020, "country": "France", "healthy_volunteers": True}
    for name in ALL_QUERIES:
        sql, params = build_query(name, filters)
        assert sql.count("?") == len(params), name


def test_filter_values_are_bound_not_interpolated():
    sql, params = build_query("duration_summary", {"country": "x'; DROP TABLE studies; --"})
    assert "DROP" not in sql and params[-1].startswith("x'")


def test_duration_summary_by_phase(snapshot, settings, store):
    status, body, headers = call(settings, store, name="duration_summary")
    assert status == 200 and body["total_studies"] == 3
    assert headers["Cache-Control"].startswith("public")

    _, body, _ = call(settings, store, name="duration_summary", phase="PHASE3")
    assert body["total_studies"] == 1 and body["max_duration_days"] == 1096


def test_duration_filters(snapshot, settings, store):
    _, body, _ = call(settings, store, name="duration_studies", multicountry="true")
    assert [r[0] for r in body["rows"]] == ["NCT2"]
    _, body, _ = call(settings, store, name="duration_studies", country="France", phase="PHASE1", year="2020")
    assert [r[0] for r in body["rows"]] == ["NCT1"]
    _, body, _ = call(settings, store, name="duration_by_phase")
    assert {r[0]: r[1] for r in body["rows"]} == {"PHASE1": 2, "PHASE3": 1}


def test_post_body_is_accepted(snapshot, settings, store):
    event = {
        "requestContext": {"http": {"method": "POST"}},
        "body": json.dumps({"query": "duration_summary", "filters": {"phase": "PHASE1"}}),
    }
    body = json.loads(query_api.handle(event, settings, store)["body"])
    assert body["total_studies"] == 2


def test_bad_requests(snapshot, settings, store):
    status, body, headers = call(settings, store, name="drop_tables")
    assert status == 400 and "available" in body and headers["Cache-Control"] == "no-store"
    status, _, _ = call(settings, store, name="duration_summary", year="abc")
    assert status == 400


def test_no_snapshot_returns_500_without_details(settings, store):
    query_api._state.update(run_id=None, con=None, checked_at=0.0)
    status, body, _ = call(settings, store, name="duration_summary")
    assert status == 500 and body == {"error": "Query failed"}


def test_top_conditions_merges_spelling_variants(settings, store, site_store):
    names = {
        "NCT1": ["COVID-19", "Covid19"],
        "NCT2": ["Covid-19"],
        "NCT3": ["Diabetes Mellitus, Type 2"],
        "NCT4": ["Type 2 Diabetes"],
        "NCT5": ["type 2 diabetes melitus", "Type 1 Diabetes"],
        "NCT6": ["Diabetes Mellitus, Type 2"],
    }
    studies = []
    for nct_id, conditions in names.items():
        s = make_study(nct_id)
        s["protocolSection"]["conditionsModule"] = {"conditions": conditions}
        studies.append(s)
    store.put_bytes("raw/R1/page_0001.ndjson", ndjson(studies))
    transform_page(settings, store, "R1", "raw/R1/page_0001.ndjson")
    build_snapshot(settings, store, site_store, "R1", "full", "2024-01-01T00:00:00+00:00")
    query_api._state.update(run_id=None, con=None, checked_at=0.0)
    status, body, _ = call(settings, store, name="top_conditions")
    assert status == 200
    assert body["rows"] == [["Diabetes Mellitus, Type 2", 4], ["COVID-19", 2], ["Type 1 Diabetes", 1]]


def test_icd10_panel_queries():
    import duckdb

    from ct_pipeline.queries import run_query

    con = duckdb.connect()
    con.execute("CREATE TABLE studies AS FROM (VALUES ('NCT1', 'PHASE1'), ('NCT2', 'PHASE2')) t(nct_id, phase_group)")
    assert run_query(con, "icd10_chapters")["rows"] == []  # snapshot without study_condition_codes
    con.execute("DROP VIEW study_condition_codes")
    con.execute("""CREATE TABLE study_condition_codes AS FROM (VALUES
        ('NCT1', 'ICD10CM', 'C34.1', 'Malignant neoplasm of upper lobe', 2, 'C34'),
        ('NCT2', 'ICD10CM', 'C34', 'Malignant neoplasm of bronchus and lung', 2, 'C34'),
        ('NCT2', 'ICD10CM', 'E11', 'Type 2 diabetes mellitus', 4, 'E11'),
        ('NCT1', 'ICD10CM', 'C79.9', 'Secondary malignant neoplasm of unspecified site', 2, 'C79'),
        ('NCT2', 'ICD10CM', 'C85.9', 'Non-Hodgkin lymphoma, unspecified', 2, 'C85'),
        ('NCT2', 'ICD10CM', 'C85.1', 'Unspecified B-cell lymphoma', 2, 'C85'),
        ('NCT1', 'ICD10CM', 'Z00', 'Encounter for general examination', 21, 'Z00'),
        ('NCT2', 'ICD10CM', 'Z23', 'Encounter for immunization', 21, 'Z23'),
        ('NCT2', 'UMLS', 'x', 'x', NULL, NULL)
    ) t(nct_id, code_system, code, label, icd10_chapter, icd10_category)""")
    assert run_query(con, "icd10_chapters")["rows"] == [
        ["Neoplasms (C00-D49)", 2],
        ["Endocrine and metabolic (E00-E89)", 1],
    ]
    assert run_query(con, "top_icd10_categories", {"phase": "PHASE2"})["rows"] == [
        ["C34 Malignant neoplasm of bronchus and lung", 1],
        ["C85 Unspecified B-cell lymphoma", 1],
        ["E11 Type 2 diabetes mellitus", 1],
    ]
    assert "C79" not in [r[0][:3] for r in run_query(con, "top_icd10_categories")["rows"]]
    assert run_query(con, "healthy_population") == {"studies": 2, "vaccine": 1}


def test_llm_tab_queries():
    import duckdb

    from ct_pipeline.queries import run_query

    con = duckdb.connect()
    con.execute("""CREATE TABLE studies AS FROM (VALUES
        ('NCT1', 'PHASE3'), ('NCT2', 'PHASE3'), ('NCT3', 'PHASE3'), ('NCT4', 'PHASE3'), ('NCT5', 'PHASE1')
    ) t(nct_id, phase_group)""")
    con.execute("""CREATE TABLE study_conditions AS FROM (VALUES
        ('NCT1', 'Hypertension'), ('NCT2', 'Solid Tumors'), ('NCT3', 'Advanced Cancer'), ('NCT4', 'Nausea'),
        ('NCT4', 'Cancer')
    ) t(nct_id, condition_name)""")
    con.execute("""CREATE TABLE study_condition_codes AS FROM (VALUES
        ('NCT1', 'ICD10CM', 'I10', 'Essential hypertension', 'mesh', 'exact', NULL, 'I10'),
        ('NCT2', 'ICD10CM', 'C80.1', 'Malignant neoplasm, unspecified', 'mesh', 'broad', NULL, 'C80'),
        ('NCT2', 'ICD10CM', 'C25', 'Malignant neoplasm of pancreas', 'llm', 'exact', 'pancreatic cancer', 'C25'),
        ('NCT2', 'ICD10CM', 'C18', 'Malignant neoplasm of colon', 'llm', 'exact', 'colon cancer', 'C18'),
        ('NCT3', 'ICD10CM', 'C80', 'Malignant neoplasm without specification', 'llm', 'broad', 'cancer', 'C80'),
        ('NCT4', 'ICD10CM', 'R11', 'Nausea and vomiting', 'llm', 'exact', 'chronic nausea', 'R11'),
        ('NCT5', 'ICD10CM', 'C34', 'Malignant neoplasm of bronchus and lung', 'llm', 'exact', 'NSCLC', 'C34')
    ) t(nct_id, code_system, code, label, via, match_type, evidence, icd10_category)""")
    assert run_query(con, "llm_coverage", {"phase": "PHASE3"}) == {
        "total_studies": 4,
        "exact_before": 1,
        "exact_after": 3,
        "broad_to_exact": 1,
        "uncoded_to_exact": 1,
        "llm_broad_only": 1,
    }
    assert run_query(con, "llm_top_categories", {"phase": "PHASE3"})["rows"] == [
        ["C18 Malignant neoplasm of colon", 1],
        ["C25 Malignant neoplasm of pancreas", 1],
        ["R11 Nausea and vomiting", 1],
    ]
    rows = {r[0]: r[1:] for r in run_query(con, "llm_examples", {"phase": "PHASE3"})["rows"]}
    assert rows == {
        "NCT2": [
            "Solid Tumors",
            "C80.1",
            "C18 Malignant neoplasm of colon; C25 Malignant neoplasm of pancreas",
            "colon cancer",
        ],
        "NCT4": ["Cancer; Nausea", None, "R11 Nausea and vomiting", "chronic nausea"],
    }


def test_top_conditions_merges_healthy_volunteer_names(settings, store, site_store):
    names = {
        "NCT1": ["Healthy"],
        "NCT2": ["Healthy Volunteers"],
        "NCT3": ["healthy adult subjects (HS)", "Healthy"],
        "NCT4": ["Healthy Aging"],
    }
    studies = []
    for nct_id, conditions in names.items():
        s = make_study(nct_id)
        s["protocolSection"]["conditionsModule"] = {"conditions": conditions}
        studies.append(s)
    store.put_bytes("raw/R1/page_0001.ndjson", ndjson(studies))
    transform_page(settings, store, "R1", "raw/R1/page_0001.ndjson")
    build_snapshot(settings, store, site_store, "R1", "full", "2024-01-01T00:00:00+00:00")
    query_api._state.update(run_id=None, con=None, checked_at=0.0)
    status, body, _ = call(settings, store, name="top_conditions")
    assert status == 200
    assert body["rows"] == [["Healthy volunteers", 3], ["Healthy Aging", 1]]


def test_regulatory_queries_empty_snapshot(snapshot, settings, store):
    status, body, _ = call(settings, store, name="regulatory_summary")
    assert status == 200
    assert body["linked_trials"] == 0
    assert body["total_phase3_snapshot"] == 2
    status, body, _ = call(settings, store, name="regulatory_trials")
    assert status == 200 and body["rows"] == []


def test_regulatory_queries_and_filters(settings, store, site_store):
    from ct_pipeline.registry_pipeline import REGISTRY_CACHE_KEY

    studies = [
        make_study("NCT100", phases=["PHASE3"], start="2020-01-01", completion="2023-06-01"),
        make_study("NCT200", phases=["PHASE2", "PHASE3"], start="2019-01-01", completion="2022-05-01"),
        make_study("NCT300", phases=["PHASE3"], status="RECRUITING", start="2024-01-01", completion="2027-01-01"),
    ]
    studies[0]["protocolSection"]["identificationModule"]["acronym"] = "ALPHA-3"
    studies[0]["protocolSection"]["sponsorCollaboratorsModule"]["leadSponsor"] = {
        "name": "Novartis",
        "class": "INDUSTRY",
    }
    studies[1]["protocolSection"]["sponsorCollaboratorsModule"]["leadSponsor"] = {
        "name": "Academic Center",
        "class": "OTHER",
    }
    store.put_bytes("raw/R1/page_0001.ndjson", ndjson(studies))
    transform_page(settings, store, "R1", "raw/R1/page_0001.ndjson")

    store.put_json(
        REGISTRY_CACHE_KEY,
        {
            "NCT100": {
                "at": "2026-12-24T00:00:00+00:00",
                "model": "us.amazon.nova-lite-v1:0",
                "prompt": "v4",
                "verified_by": "bedrock",
                "links": [
                    {"source": "EU: CTIS", "record_id": "2023-501234-10-00", "method": "nct"},
                    {"source": "Health Canada: trial portal", "record_id": "249517", "method": "protocol"},
                ],
                "drugs": [
                    {
                        "name_in_trial": "DrugAlpha",
                        "generic_name": "alphamab",
                        "company_codes": "NVS-100",
                        "treatment_type": "monoclonal antibody",
                        "acts_on": "PD-1",
                        "match_us": "own product",
                        "brand_us": "ALPHAREX",
                        "record_us": "BLA 761234",
                        "approved_us": "2024-03-15",
                        "match_eu": "own product",
                        "brand_eu": "ALPHAREX",
                        "record_eu": "EMEA/H/C/005123",
                        "approved_eu": "2024-07-01",
                        "match_ca": "own product",
                        "brand_ca": "ALPHAREX",
                        "record_ca": "NOC-12345",
                        "approved_ca": "2024-09-10",
                    }
                ],
                "result": {
                    "eu_registry": {
                        "status": "Verified",
                        "record_id": "2023-501234-10-00",
                        "evidence_quote": "NCT100 ALPHA-3",
                        "reason": "Direct CTIS match",
                    },
                    "canada_registry": {
                        "status": "Verified",
                        "record_id": "249517",
                        "evidence_quote": "Protocol matches",
                        "reason": "HC portal match",
                    },
                    "regulatory_approval": {
                        "status": "Verified",
                        "us_record_id": "BLA 761234",
                        "eu_record_id": "EMEA/H/C/005123",
                        "ca_record_id": "",
                        "evidence_quote": "In ALPHA-3 (NCT100), median OS improved",
                        "reason": "FDA label cites NCT100 directly",
                        "flags": [],
                    },
                    "results_paper": {
                        "pmid": "38123456",
                        "status": "Verified",
                        "met_primary_endpoint": "yes",
                        "shared_paper": False,
                    },
                },
            },
            "NCT200": {
                "at": "2026-12-24T00:00:00+00:00",
                "model": "us.amazon.nova-lite-v1:0",
                "prompt": "v4",
                "verified_by": "bedrock",
                "links": [{"source": "EU: EudraCT register", "record_id": "2019-001122-33", "method": "secondary_id"}],
                "drugs": [
                    {
                        "name_in_trial": "DrugBeta",
                        "generic_name": "betanib",
                        "treatment_type": "small molecule",
                        "acts_on": "EGFR",
                        "match_us": "same drug",
                        "brand_us": "BETACURE",
                        "record_us": "NDA 210000",
                        "approved_us": "2018-01-01",
                    }
                ],
                "result": {
                    "eu_registry": {
                        "status": "Possible",
                        "record_id": "2019-001122-33",
                        "evidence_quote": "",
                        "reason": "EudraCT secondary ID",
                    },
                    "canada_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
                    "regulatory_approval": {
                        "status": "Unverified",
                        "us_record_id": "",
                        "eu_record_id": "",
                        "ca_record_id": "",
                        "evidence_quote": "",
                        "reason": "Trial did not meet primary endpoint",
                        "flags": ["negative_trial", "approval_predates_trial"],
                    },
                    "results_paper": {
                        "pmid": "37000001",
                        "status": "Verified",
                        "met_primary_endpoint": "no",
                        "shared_paper": False,
                    },
                },
            },
            "NCT300": {
                "at": "2026-12-24T00:00:00+00:00",
                "model": "",
                "prompt": "v4",
                "verified_by": "deterministic",
                "links": [],
                "drugs": [],
                "result": {
                    "eu_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
                    "canada_registry": {"status": "Unverified", "record_id": "", "evidence_quote": "", "reason": ""},
                    "regulatory_approval": {
                        "status": "Unverified",
                        "us_record_id": "",
                        "eu_record_id": "",
                        "ca_record_id": "",
                        "evidence_quote": "",
                        "reason": "Ongoing study",
                        "flags": ["missing_evidence"],
                    },
                    "results_paper": {
                        "pmid": "",
                        "status": "Unverified",
                        "met_primary_endpoint": "none",
                        "shared_paper": False,
                    },
                },
            },
        },
    )

    build_snapshot(settings, store, site_store, "R1", "full", "2026-12-24T00:00:00+00:00")
    query_api._state.update(run_id=None, con=None, checked_at=0.0)

    status, summary, _ = call(settings, store, name="regulatory_summary")
    assert status == 200
    assert summary["linked_trials"] == 3
    assert summary["bedrock_verified"] == 2
    assert summary["deterministic_only"] == 1
    assert summary["eu_verified"] == 1 and summary["eu_possible"] == 1
    assert summary["ca_verified"] == 1
    assert summary["app_verified"] == 1 and summary["app_unverified"] == 2
    # Drug-level approvals (2 trials) remain distinct from trial-specific approvals (1 trial).
    assert summary["drug_any"] == 2 and summary["drug_us"] == 2
    assert summary["paper_linked"] == 2 and summary["endpoint_yes"] == 1 and summary["endpoint_no"] == 1

    # Overlap chart keeps trial_approval vs drug_level separate.
    _, overlap, _ = call(settings, store, name="regulatory_overlap")
    assert ["trial_approval", "US + EU", 1] in overlap["rows"]
    assert ["drug_level", "US + EU + CA", 1] in overlap["rows"]
    assert ["drug_level", "US only", 1] in overlap["rows"]

    # Flags breakdown.
    _, flags, _ = call(settings, store, name="regulatory_flags")
    assert dict(flags["rows"]) == {
        "approval_predates_trial": 1,
        "missing_evidence": 1,
        "negative_trial": 1,
    }

    # Filter & search + pagination.
    _, trials, _ = call(settings, store, name="regulatory_trials", search="ALPHAREX")
    assert [r[0] for r in trials["rows"]] == ["NCT100"]

    _, trials_ca, _ = call(settings, store, name="regulatory_trials", regulator="ca")
    assert [r[0] for r in trials_ca["rows"]] == ["NCT100"]

    _, trials_det, _ = call(settings, store, name="regulatory_trials", verified_by="deterministic")
    assert [r[0] for r in trials_det["rows"]] == ["NCT300"]

    _, page2, _ = call(settings, store, name="regulatory_trials", limit="1", offset="1")
    assert len(page2["rows"]) == 1 and page2["rows"][0][0] == "NCT200"

    # Detail drilldown queries.
    _, ev, _ = call(settings, store, name="regulatory_trial_evidence", nct_id="NCT100")
    assert ev["approval_status"] == "Verified" and "ALPHA-3" in ev["approval_quote"]
    _, drugs, _ = call(settings, store, name="regulatory_trial_drugs", nct_id="NCT100")
    assert len(drugs["rows"]) == 1 and drugs["rows"][0][1] == "alphamab"

    # Country filter & cohort-matched denominator.
    _, sum_us, _ = call(settings, store, name="regulatory_summary", country="United States")
    assert sum_us["total_phase3_snapshot"] == 3
    assert sum_us["linked_trials"] == 3
    _, sum_2023, _ = call(settings, store, name="regulatory_summary", year="2023", country="United States")
    assert sum_2023["total_phase3_snapshot"] == 1
    assert sum_2023["linked_trials"] == 1
    _, sum_us_v, _ = call(
        settings, store, name="regulatory_summary", country="United States", approval_status="Verified"
    )
    assert sum_us_v["total_phase3_snapshot"] == 3
    assert sum_us_v["linked_trials"] == 1

    # SQL injection safety on search param.
    sql, params = build_query("regulatory_trials", {"search": "x'; DROP TABLE studies; --"})
    assert "DROP" not in sql and params[-1].startswith("x'")


def test_approval_catalog_queries_empty_and_populated(settings, store, site_store, tmp_path):
    import io
    import zipfile

    from ct_pipeline import registry_pipeline as rp

    studies = [
        make_study("NCT100", phases=["PHASE3"], status="COMPLETED", completion="2024-06-01"),
        make_study("NCT200", phases=["PHASE3"], status="COMPLETED", completion="2025-02-01"),
    ]
    store.put_bytes("raw/R0/page_0001.ndjson", ndjson(studies))
    transform_page(settings, store, "R0", "raw/R0/page_0001.ndjson")
    build_snapshot(settings, store, site_store, "R0", "full", "2026-12-24T00:00:00+00:00")
    query_api._state.update(run_id=None, con=None, checked_at=0.0)

    # Empty snapshot fallback returns 200 with zero catalog rows.
    status, empty_sum, _ = call(settings, store, name="approvals_summary")
    assert status == 200
    assert empty_sum["total_catalog"] == 0 and empty_sum["total_approvals"] == 0

    # Populate registry cache + bulk approval catalog in store.
    store.put_json(
        rp.REGISTRY_CACHE_KEY,
        {
            "NCT100": {
                "verified_by": "bedrock",
                "links": [],
                "drugs": [
                    {
                        "name_in_trial": "DrugA",
                        "generic_name": "alphamab",
                        "match_us": "own product",
                        "brand_us": "ALPHAREX",
                        "record_us": "BLA761900",
                        "approved_us": "2025-03-01",
                    }
                ],
                "result": {
                    "eu_registry": {"status": "Unverified", "record_id": ""},
                    "canada_registry": {"status": "Unverified", "record_id": ""},
                    "regulatory_approval": {
                        "status": "Verified",
                        "us_record_id": "BLA761900",
                        "evidence_quote": "FDA label cites NCT100.",
                        "reason": "Verified",
                        "flags": [],
                    },
                    "results_paper": {"pmid": "39000001", "status": "Verified", "met_primary_endpoint": "yes"},
                },
            },
            "NCT200": {
                "verified_by": "deterministic",
                "links": [],
                "drugs": [
                    {
                        "name_in_trial": "DrugB",
                        "generic_name": "betanib",
                        "match_us": "same drug",
                        "brand_us": "BETACURE",
                        "record_us": "NDA210555",
                        "approved_us": "2025-08-10",
                    }
                ],
                "result": {
                    "eu_registry": {"status": "Unverified", "record_id": ""},
                    "canada_registry": {"status": "Unverified", "record_id": ""},
                    "regulatory_approval": {"status": "Unverified", "us_record_id": "", "flags": []},
                    "results_paper": {"pmid": "", "status": "Unverified", "met_primary_endpoint": "none"},
                },
            },
        },
    )
    drugsfda = [
        {
            "application_number": "BLA761900",
            "sponsor_name": "ALPHA BIO",
            "submissions": [
                {
                    "submission_type": "ORIG",
                    "submission_status": "AP",
                    "submission_status_date": "20250301",
                    "submission_class_code": "TYPE 1",
                }
            ],
            "products": [
                {
                    "brand_name": "ALPHAREX",
                    "marketing_status": "Prescription",
                    "active_ingredients": [{"name": "ALPHAMAB"}],
                }
            ],
        },
        {
            "application_number": "NDA210555",
            "sponsor_name": "BETA PHARMA",
            "submissions": [
                {
                    "submission_type": "ORIG",
                    "submission_status": "AP",
                    "submission_status_date": "20250810",
                    "submission_class_code": "TYPE 3",
                }
            ],
            "products": [
                {
                    "brand_name": "BETACURE",
                    "marketing_status": "Prescription",
                    "active_ingredients": [{"name": "BETANIB"}],
                }
            ],
        },
        {
            "application_number": "NDA219999",
            "sponsor_name": "UNLINKED CO",
            "submissions": [
                {
                    "submission_type": "ORIG",
                    "submission_status": "AP",
                    "submission_status_date": "20251101",
                    "submission_class_code": "TYPE 1",
                }
            ],
            "products": [
                {
                    "brand_name": "GAMMAX",
                    "marketing_status": "Prescription",
                    "active_ingredients": [{"name": "GAMMA"}],
                }
            ],
        },
    ]
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("drugsfda.json", json.dumps({"results": drugsfda}))
    zpath = tmp_path / "drugsfda.zip"
    zpath.write_bytes(zbuf.getvalue())
    store.upload(zpath, f"{rp.REGISTRY_SOURCES_PREFIX}drugsfda.zip")

    store.put_bytes("raw/R1/page_0001.ndjson", ndjson(studies))
    transform_page(settings, store, "R1", "raw/R1/page_0001.ndjson")
    build_snapshot(settings, store, site_store, "R1", "full", "2026-12-25T00:00:00+00:00")
    query_api._state.update(run_id=None, con=None, checked_at=0.0)

    status, summary, _ = call(settings, store, name="approvals_summary", agency="FDA", year="2025")
    assert status == 200
    assert summary["total_catalog"] == 3
    assert summary["total_approvals"] == 3
    assert summary["verified"] == 1
    assert summary["drug_only"] == 1
    assert summary["unlinked"] == 1
    assert summary["novel_total"] == 2 and summary["novel_verified"] == 1

    _, novel_list, _ = call(settings, store, name="approvals_list", novel_only="true")
    assert {r[2] for r in novel_list["rows"]} == {"BLA761900", "NDA219999"}

    _, by_class, _ = call(settings, store, name="approvals_by_class")
    assert len(by_class["rows"]) == 3

    _, supporting, _ = call(settings, store, name="approval_supporting_trials", region="US", record_id="BLA761900")
    assert len(supporting["rows"]) == 1
    assert supporting["rows"][0][0] == "NCT100"
    assert supporting["rows"][0][7] == "Trial-Specific Verified"

    _, supporting_drug, _ = call(settings, store, name="approval_supporting_trials", region="US", record_id="NDA210555")
    assert len(supporting_drug["rows"]) == 1
    assert supporting_drug["rows"][0][0] == "NCT200"
    assert supporting_drug["rows"][0][7] == "Drug-Level Match"

    # Now add deterministic OpenFDA label citations (approval_trial_links) linking NDA219999
    # to both an in-snapshot Phase 3 trial (NCT100, shared with BLA761900) and an outside-snapshot trial (NCT99999999).
    store.put_bytes(
        f"{rp.REGISTRY_SOURCES_PREFIX}fda_labels_nct.json",
        json.dumps(
            [
                {
                    "application": "NDA219999",
                    "effective": "20251101",
                    "cites": {
                        "NCT00000100": "Trial 1 (NCT00000100) evaluated GAMMAX.",
                        "NCT99999999": "Trial 2 (NCT99999999) accelerated Phase 2 cohort.",
                    },
                }
            ]
        ).encode(),
    )
    store.put_bytes("raw/R2/page_0001.ndjson", ndjson(studies))
    transform_page(settings, store, "R2", "raw/R2/page_0001.ndjson")
    build_snapshot(settings, store, site_store, "R2", "full", "2026-12-26T00:00:00+00:00")
    query_api._state.update(run_id=None, con=None, checked_at=0.0)

    _, summary2, _ = call(settings, store, name="approvals_summary", agency="FDA", year="2025")
    assert summary2["verified"] == 2  # BLA761900 + NDA219999
    assert summary2["unlinked"] == 0
    assert summary2["novel_verified"] == 2

    _, sup_label, _ = call(settings, store, name="approval_supporting_trials", region="US", record_id="NDA219999")
    assert {r[0] for r in sup_label["rows"]} == {"NCT00000100", "NCT99999999"}
    assert all(r[7] == "Label-Cited Verified" for r in sup_label["rows"])


def test_icd10_chapter_panels_for_regulatory_and_approvals(tmp_path):
    """ICD-10 chapter breakdown and filtering work on both Trials -> Approvals and Approvals -> Trials."""
    import duckdb

    from ct_pipeline.queries import run_query

    con = duckdb.connect()
    con.execute("""
        CREATE TABLE studies (
            nct_id VARCHAR, brief_title VARCHAR, acronym VARCHAR, phase_group VARCHAR,
            overall_status VARCHAR, start_date DATE, completion_date DATE, lead_sponsor_name VARCHAR,
            lead_sponsor_class VARCHAR, enrollment_count INTEGER
        );
        INSERT INTO studies VALUES
            ('NCT00000001', 'Onc Trial', 'ONC1', 'PHASE3', 'COMPLETED',
             DATE '2022-01-01', DATE '2025-05-01', 'PharmaA', 'INDUSTRY', 400),
            ('NCT00000002', 'Cardio Trial', 'CV1', 'PHASE3', 'COMPLETED',
             DATE '2022-01-01', DATE '2025-06-01', 'PharmaB', 'INDUSTRY', 500),
            ('NCT00000003', 'Onc Trial 2', 'ONC2', 'PHASE3', 'COMPLETED',
             DATE '2022-01-01', DATE '2025-07-01', 'PharmaC', 'INDUSTRY', 300);

        CREATE TABLE study_locations (nct_id VARCHAR, country VARCHAR);
        INSERT INTO study_locations VALUES ('NCT00000001', 'United States'), ('NCT00000002', 'United States');

        CREATE TABLE study_condition_codes (
            nct_id VARCHAR, code_system VARCHAR, code VARCHAR, label VARCHAR,
            icd10_chapter INTEGER, icd10_category VARCHAR, via VARCHAR, match_type VARCHAR, evidence VARCHAR
        );
        INSERT INTO study_condition_codes VALUES
            ('NCT00000001', 'ICD10CM', 'C34', 'Lung cancer', 2, 'C34', 'llm', 'exact', ''),
            ('NCT00000002', 'ICD10CM', 'I10', 'Hypertension', 9, 'I10', 'llm', 'exact', ''),
            ('NCT00000003', 'ICD10CM', 'C50', 'Breast cancer', 2, 'C50', 'llm', 'exact', '');

        CREATE TABLE study_registry_links (
            nct_id VARCHAR, region VARCHAR, source VARCHAR, record_id VARCHAR, status VARCHAR,
            match_method VARCHAR, evidence_quote VARCHAR, reason VARCHAR, verified_by VARCHAR,
            model VARCHAR, prompt_version VARCHAR, verified_at VARCHAR
        );
        CREATE TABLE study_approval_links (
            nct_id VARCHAR, status VARCHAR, us_record_id VARCHAR, eu_record_id VARCHAR, ca_record_id VARCHAR,
            evidence_quote VARCHAR, reason VARCHAR, flags VARCHAR, paper_pmid VARCHAR, paper_status VARCHAR,
            met_primary_endpoint VARCHAR, shared_paper BOOLEAN, verified_by VARCHAR, model VARCHAR,
            prompt_version VARCHAR, verified_at VARCHAR
        );
        INSERT INTO study_approval_links VALUES
            ('NCT00000001', 'Verified', 'NDA200001', 'EMEA/H/C/000001', '', 'quote', '', '', '',
             'Unverified', 'yes', FALSE, 'bedrock', 'm', 'v4', ''),
            ('NCT00000002', 'Unverified', '', '', '', '', '', '', '',
             'Unverified', 'none', FALSE, 'deterministic', '', 'v4', ''),
            ('NCT00000003', 'Verified', '', '', '123456', 'quote', '', '', '',
             'Unverified', 'yes', FALSE, 'bedrock', 'm', 'v4', '');

        CREATE TABLE study_drug_products (
            nct_id VARCHAR, name_in_trial VARCHAR, generic_name VARCHAR, company_codes VARCHAR,
            treatment_type VARCHAR, acts_on VARCHAR, match_us VARCHAR, brand_us VARCHAR,
            record_us VARCHAR, approved_us VARCHAR, match_eu VARCHAR, brand_eu VARCHAR,
            record_eu VARCHAR, approved_eu VARCHAR, match_ca VARCHAR, brand_ca VARCHAR,
            record_ca VARCHAR, approved_ca VARCHAR
        );
        INSERT INTO study_drug_products VALUES
            ('NCT00000001', 'DrugA', 'druga', '', 'small molecule', '',
             'own product', 'DRUGA', 'NDA200001', '2025-08-01',
             'own product', 'DRUGA', 'EMEA/H/C/000001', '2025-09-01',
             'none found', '', '', ''),
            ('NCT00000002', 'DrugB', 'drugb', '', 'small molecule', '',
             'same drug', 'DRUGB', 'NDA200002', '2025-08-01',
             'none found', '', '', '',
             'none found', '', '', ''),
            ('NCT00000003', 'DrugC', 'drugc', '', 'monoclonal antibody', '',
             'none found', '', '', '',
             'none found', '', '', '',
             'own product', 'DRUGC', '123456', '2025-10-01');

        CREATE TABLE regulatory_approvals (
            agency VARCHAR, region VARCHAR, record_id VARCHAR, application_type VARCHAR,
            submission_class VARCHAR, is_novel BOOLEAN, brand_name VARCHAR, active_ingredients VARCHAR,
            sponsor VARCHAR, approval_date VARCHAR, approval_year INTEGER, marketing_status VARCHAR, url VARCHAR
        );
        INSERT INTO regulatory_approvals VALUES
            ('FDA', 'US', 'NDA200001', 'NDA', 'TYPE 1', TRUE,
             'DRUGA', 'DRUGA', 'PharmaA', '2025-08-01', 2025, 'Rx', ''),
            ('EMA', 'EU', 'EMEA/H/C/000001', 'EPAR', 'New', TRUE,
             'DRUGA', 'DRUGA', 'PharmaA', '2025-09-01', 2025, 'Auth', ''),
            ('FDA', 'US', 'NDA200002', 'NDA', 'TYPE 3', FALSE,
             'DRUGB', 'DRUGB', 'PharmaB', '2025-08-01', 2025, 'Rx', ''),
            ('Health Canada', 'CA', '123456', 'NDS', 'NDS', TRUE,
             'DRUGC', 'DRUGC', 'PharmaC', '2025-10-01', 2025, 'Auth', '');
    """)

    # 1. Trials -> Approvals: per-authority counts by ICD-10 chapter + chapter filter.
    reg_ch = run_query(con, "regulatory_by_chapter")
    by_num = {r[0]: dict(zip(reg_ch["columns"], r, strict=True)) for r in reg_ch["rows"]}
    assert set(by_num) == {2, 9}
    assert by_num[2]["total"] == 2
    assert by_num[2]["fda_verified"] == 1
    assert by_num[2]["ema_verified"] == 1
    assert by_num[2]["ca_verified"] == 1
    assert by_num[2]["fda_ver_pos"] == 1
    assert by_num[2]["ema_ver_pos"] == 1
    assert by_num[2]["ca_ver_pos"] == 1
    assert by_num[9]["total"] == 1
    assert by_num[9]["fda_verified"] == 0
    assert by_num[9]["fda_drug"] == 1

    reg_onc = run_query(con, "regulatory_summary", {"icd10_chapter": 2})
    assert reg_onc["linked_trials"] == 2

    reg_opts = run_query(con, "regulatory_filter_options")
    assert any(r[0] == "icd10_chapter" and r[1].startswith("2|") for r in reg_opts["rows"])

    # 2. Approvals -> Trials: per-authority counts & Verified counts by ICD-10 chapter + chapter filter.
    app_ch = run_query(con, "approvals_by_chapter")
    app_by_num = {r[0]: dict(zip(app_ch["columns"], r, strict=True)) for r in app_ch["rows"]}
    assert set(app_by_num) == {2, 9}
    assert app_by_num[2]["total"] == 3  # FDA + EMA + Health Canada
    assert app_by_num[2]["fda_total"] == 1 and app_by_num[2]["fda_verified"] == 1
    assert app_by_num[2]["ema_total"] == 1 and app_by_num[2]["ema_verified"] == 1
    assert app_by_num[2]["ca_total"] == 1 and app_by_num[2]["ca_verified"] == 1
    assert app_by_num[9]["total"] == 1
    assert app_by_num[9]["fda_total"] == 1 and app_by_num[9]["fda_verified"] == 0
    assert app_by_num[9]["drug_only"] == 1

    app_onc = run_query(con, "approvals_summary", {"icd10_chapter": 2})
    assert app_onc["total_approvals"] == 3
    assert app_onc["verified"] == 3

    app_opts = run_query(con, "approvals_filter_options")
    assert any(r[0] == "icd10_chapter" and r[1].startswith("2|") for r in app_opts["rows"])

    # 3. API request parsing passes icd10_chapter as int.
    name, filters = query_api.parse_request(
        {"queryStringParameters": {"name": "approvals_by_chapter", "icd10_chapter": "2"}}
    )
    assert name == "approvals_by_chapter" and filters == {"icd10_chapter": 2}


def test_query_api_structured_telemetry(caplog):
    event = {
        "headers": {
            "X-Forwarded-For": "203.0.113.42, 10.0.0.1",
            "Referer": "https://trials.dagan-tech.com/dashboard_regulatory.html?utm_source=medium",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/131.0",
        }
    }
    with caplog.at_level("INFO", logger=query_api.logger.name):
        query_api._log_query(
            event, "regulatory_by_chapter", {"sponsor_class": "INDUSTRY"}, 200, 14.37, {"rows": [1, 2]}
        )

    record = json.loads(caplog.records[-1].message)
    assert record["event_type"] == "api_query"
    assert record["query"] == "regulatory_by_chapter"
    assert record["filters"] == {"sponsor_class": "INDUSTRY"}
    assert record["status"] == 200
    assert record["duration_ms"] == 14.4
    assert record["rows"] == 2
    assert record["referer_host"] == "trials.dagan-tech.com"
    assert record["ua_family"] == "browser"
    assert len(record["visitor_hash"]) == 12
    assert "203.0.113.42" not in caplog.records[-1].message

    # Malformed Referer URL must not raise or discard query responses.
    bad_ref = {"headers": {"Referer": "http://[::1", "X-Forwarded-For": "203.0.113.42"}}
    meta = query_api._client_meta(bad_ref)
    assert meta["referer_host"] == ""
    assert len(meta["visitor_hash"]) == 12

import json

from ct_pipeline import build, transform
from ct_pipeline import registry_agent as agent
from ct_pipeline import registry_pipeline as rp
from ct_pipeline.config import CURRENT_KEY, STAGING_PREFIX, Settings
from ct_pipeline.db import connect
from ct_pipeline.drug_names import DrugNames
from ct_pipeline.storage import LocalStore


def _make_snapshot(tmp_path):
    """Build a minimal local DuckDB/Parquet snapshot with 1 completed Phase 3, 1 recruiting Phase 3, 1 Phase 1."""
    raw_studies = [
        {
            "hasResults": True,
            "protocolSection": {
                "identificationModule": {
                    "nctId": "NCT04689828",
                    "briefTitle": "PSMAfore Phase 3 Study",
                    "officialTitle": "PSMAfore: A Phase 3 Study of AAA617 in mCRPC",
                    "acronym": "PSMAfore",
                    "orgStudyIdInfo": {"id": "CAAA617B12302"},
                },
                "statusModule": {
                    "overallStatus": "COMPLETED",
                    "startDateStruct": {"date": "2021-06-01"},
                    "primaryCompletionDateStruct": {"date": "2023-06-01"},
                    "completionDateStruct": {"date": "2024-06-01"},
                },
                "designModule": {
                    "studyType": "INTERVENTIONAL",
                    "phases": ["PHASE3"],
                    "enrollmentInfo": {"count": 468},
                },
                "sponsorCollaboratorsModule": {
                    "leadSponsor": {"name": "Novartis Pharmaceuticals", "class": "INDUSTRY"},
                },
                "conditionsModule": {"conditions": ["Metastatic Castration-resistant Prostate Cancer"]},
                "armsInterventionsModule": {
                    "interventions": [
                        {"type": "DRUG", "name": "AAA617", "description": "Lutetium-177 vipivotide tetraxetan"}
                    ]
                },
                "descriptionModule": {"briefSummary": "Phase 3 randomized study in mCRPC."},
            },
        },
        {
            "hasResults": False,
            "protocolSection": {
                "identificationModule": {
                    "nctId": "NCT09999999",
                    "briefTitle": "Ongoing Recruiting Phase 2/3 Study",
                    "orgStudyIdInfo": {"id": "REC-001"},
                },
                "statusModule": {
                    "overallStatus": "RECRUITING",
                    "startDateStruct": {"date": "2025-01-01"},
                },
                "designModule": {
                    "studyType": "INTERVENTIONAL",
                    "phases": ["PHASE2", "PHASE3"],
                    "enrollmentInfo": {"count": 400},
                },
                "sponsorCollaboratorsModule": {
                    "leadSponsor": {"name": "Acme Bio", "class": "INDUSTRY"},
                },
                "conditionsModule": {"conditions": ["Asthma"]},
                "armsInterventionsModule": {"interventions": [{"type": "DRUG", "name": "ACME-123"}]},
                "descriptionModule": {"briefSummary": "Recruiting trial."},
            },
        },
        {
            "hasResults": False,
            "protocolSection": {
                "identificationModule": {"nctId": "NCT01111111", "briefTitle": "Phase 1 Study"},
                "statusModule": {"overallStatus": "COMPLETED"},
                "designModule": {"studyType": "INTERVENTIONAL", "phases": ["PHASE1"]},
                "sponsorCollaboratorsModule": {"leadSponsor": {"name": "Uni", "class": "OTHER"}},
            },
        },
    ]

    ndjson = tmp_path / "page_001.ndjson"
    ndjson.write_text("\n".join(json.dumps(s) for s in raw_studies), encoding="utf-8")

    data_dir = tmp_path / "data"
    store = LocalStore(data_dir)
    settings = Settings(
        data_uri=str(data_dir),
        site_uri="",
        query_term="",
        fields="",
        page_size=1000,
        start_year="",
        glue_database="",
        keep_snapshots=3,
        work_dir=str(tmp_path / "work"),
    )

    con = connect(tmp_path / "twork")
    try:
        transform.transform_file(con, ndjson, tmp_path / "staged", "page_001")
    finally:
        con.close()
    for table in transform.TABLES:
        store.upload(tmp_path / "staged" / f"{table}.parquet", f"{STAGING_PREFIX}run1/{table}/page_001.parquet")

    build.build_snapshot(settings, store, None, "run1", "full", "2026-12-24T00:00:00Z")
    return settings, store


def _fake_sources():
    hc_rows = [
        {
            "Control number": "249517",
            "Protocol number": "CAAA617B12302",
            "Official protocol title": "PSMAfore: A Phase 3 Study of AAA617 in mCRPC",
            "Sponsor": "Novartis Pharmaceuticals",
            "Treatment": "AAA617",
            "Trial status": "Ongoing",
            "Approved": "2021-04-01",
            "Registry URL": "https://clinicaltrials.gov/study/NCT04689828",
        }
    ]
    from ct_pipeline import registries as reg

    substances = [
        {
            "unii": "AAA617UNII",
            "name": "lutetium lu 177 vipivotide tetraxetan",
            "names": [["lutetium lu 177 vipivotide tetraxetan", "cn"], ["AAA617", "cd"]],
            "moiety": "AAA617UNII",
            "known": True,
            "class": "chemical",
            "protein_type": "",
            "fda_class": "",
            "targets": [],
        }
    ]
    names = DrugNames(substances, [])
    return {
        "hc_rows": hc_rows,
        "hc": reg.index_health_canada(hc_rows),
        "labels": {},
        "names": names,
        "products": {"FDA": [], "EMA": [], "Health Canada": []},
        "ema_national": {},
        "new_uses": {},
    }


def test_needs_bedrock_gating():
    comp = {"statusModule": {"overallStatus": "COMPLETED"}}
    recr = {"statusModule": {"overallStatus": "RECRUITING"}}
    assert rp.needs_bedrock(comp, [{"source": "Health Canada: trial portal"}], []) is True
    assert rp.needs_bedrock(comp, [], [{"match_us": "own product"}]) is True
    assert rp.needs_bedrock(comp, [], [{"match_us": "none found"}]) is False
    assert rp.needs_bedrock(recr, [{"source": "EU: CTIS"}], [{"match_us": "own product"}]) is False
    assert rp.needs_bedrock(recr, [], [], include_all=True) is True


def test_run_registry_pass_and_publish_parquet_tables(tmp_path):
    settings, store = _make_snapshot(tmp_path)
    sources = _fake_sources()
    bedrock_calls = []

    class FakeAgent:
        def __init__(self, model_id):
            self.model_id = model_id

        def verify(self, dossier, allowed, corpus, executor):
            bedrock_calls.append(self.model_id)
            return {
                "h": "abc123",
                "at": "2026-12-24T16:00:00+00:00",
                "model": self.model_id,
                "prompt": agent.PROMPT_VERSION,
                "result": {
                    "eu_registry": {
                        "status": "Verified",
                        "record_id": "2023-507772-50-00",
                        "evidence_quote": "CTIS names this NCT",
                        "reason": "matched",
                    },
                    "canada_registry": {
                        "status": "Verified",
                        "record_id": "249517",
                        "evidence_quote": "protocol number matches",
                        "reason": "matched",
                    },
                    "results_paper": {
                        "status": "Verified",
                        "pmid": "39288781",
                        "met_primary_endpoint": "yes",
                        "shared_paper": False,
                        "evidence_quote": "",
                        "reason": "Lancet",
                    },
                    "regulatory_approval": {
                        "status": "Verified",
                        "us_record_id": "NDA215833",
                        "eu_record_id": "",
                        "ca_record_id": "",
                        "evidence_quote": "PSMAfore (NCT04689828)",
                        "reason": "PLUVICTO label cites PSMAfore",
                        "flags": [],
                    },
                    "guardrail_notes": [],
                },
                "trace": [],
                "usage": {"inputTokens": 2000, "outputTokens": 300},
                "cost_usd": 0.0002,
            }

    info1 = rp.run_registry_pass(
        store=store,
        work=tmp_path / "rwork1",
        model_id="us.amazon.nova-lite-v1:0",
        sources=sources,
        agent_factory=FakeAgent,
        fetch_fda_label=lambda app: None,
        ctis_fetcher=lambda num: None,
        ctis_searcher=lambda q: [],
        pubmed_searcher=lambda q: [],
        secondary_id_fetcher=lambda ids: {"NCT04689828": [{"id": "2023-507772-50-00", "type": "CTIS"}]},
    )
    assert info1["studies"] == 2  # PHASE3 + PHASE2/PHASE3 (excludes PHASE1)
    assert info1["processed"] == 2
    assert info1["bedrock_calls"] == 1  # only completed trial with candidates
    assert info1["deterministic_only"] == 1  # recruiting trial skipped Bedrock
    assert info1["complete"] is True
    assert len(bedrock_calls) == 1

    # Second pass hits S3 cache with 0 Bedrock calls
    info2 = rp.run_registry_pass(
        store=store,
        work=tmp_path / "rwork2",
        model_id="us.amazon.nova-lite-v1:0",
        sources=sources,
        agent_factory=FakeAgent,
        secondary_id_fetcher=lambda ids: {},
    )
    assert info2["cached"] == 2
    assert info2["processed"] == 0
    assert len(bedrock_calls) == 1

    # Recode snapshot publishes all 3 Parquet tables into curated/CURRENT.json
    recoded = build.recode_snapshot(settings, store, None)
    for t in rp.REGISTRY_TABLES:
        assert t in recoded["row_counts"]
    current = store.get_json(CURRENT_KEY)
    for t in rp.REGISTRY_TABLES:
        assert t in current["tables"]

    con = connect(tmp_path / "qwork")
    try:
        reg_p = tmp_path / "data" / current["tables"]["study_registry_links"]
        app_p = tmp_path / "data" / current["tables"]["study_approval_links"]
        drug_p = tmp_path / "data" / current["tables"]["study_drug_products"]

        reg_rows = con.execute(
            f"SELECT nct_id, region, record_id, status, verified_by FROM read_parquet('{reg_p}')"
        ).fetchall()
        assert ("NCT04689828", "CA", "249517", "Verified", "bedrock") in reg_rows
        assert ("NCT09999999", "EU", "", "Unverified", "deterministic") in reg_rows

        app_rows = con.execute(
            f"SELECT nct_id, status, us_record_id, paper_pmid, verified_by FROM read_parquet('{app_p}')"
        ).fetchall()
        assert ("NCT04689828", "Verified", "NDA215833", "39288781", "bedrock") in app_rows
        assert ("NCT09999999", "Unverified", "", "", "deterministic") in app_rows

        drug_cnt = con.execute(f"SELECT count(*) FROM read_parquet('{drug_p}')").fetchone()[0]
        assert drug_cnt >= 2

        studies_p = tmp_path / "data" / current["tables"]["studies"]
        gn_rows = dict(con.execute(f"SELECT nct_id, generic_names FROM read_parquet('{studies_p}')").fetchall())
        assert gn_rows["NCT04689828"] == "lutetium lu 177 vipivotide tetraxetan"
        assert gn_rows["NCT09999999"] is None
        assert gn_rows["NCT01111111"] is None
    finally:
        con.close()

    # Re-recoding an already-enriched snapshot refreshes generic_names cleanly without duplicate columns
    build.recode_snapshot(settings, store, None)


def test_s3_cached_bytes_and_fda_label_cache(tmp_path):
    store = LocalStore(tmp_path / "store")
    calls = []

    def produce():
        calls.append(1)
        return b"hello-reg"

    # First call populates local + store; second call on fresh local dir reads from store via get_bytes
    assert rp._s3_cached_bytes(store, tmp_path / "l1", "sample.bin", produce) == b"hello-reg"
    assert rp._s3_cached_bytes(store, tmp_path / "l2", "sample.bin", produce) == b"hello-reg"
    assert len(calls) == 1

    # Pre-seeded FDA label in store is returned without hitting HTTP
    store.put_json(f"{rp.FDA_LABEL_PREFIX}NDA215833.json", {"openfda": {"application_number": ["NDA215833"]}})
    fetcher = rp.make_fda_label_fetcher(store, tmp_path / "lbl")
    doc = fetcher("NDA215833")
    assert doc == {"openfda": {"application_number": ["NDA215833"]}}


def test_paper_row_deterministic_indexed_nct():
    ps = {
        "identificationModule": {"nctId": "NCT01937247"},
        "statusModule": {"startDateStruct": {"date": "2013-09-01"}},
    }
    articles = [
        {
            "pmid": "25555555",
            "title": "Redesigned Operating Room Workflow",
            "journal": "Anesth Analg",
            "published": "2016-05-01",
            "conclusion": "Parallel processing reduced turnover time.",
            "cites": set(),
            "indexed": {"NCT01937247"},
            "types": {"Randomized Controlled Trial"},
        }
    ]
    row = rp.paper_row_deterministic(ps, pubmed_search=lambda q: articles)
    assert row["pmid"] == "25555555"
    assert "indexed by PubMed" in row["check"]


def test_cache_invalidation_and_publish_filters_excluded_studies(tmp_path):
    base = {
        "prompt": agent.PROMPT_VERSION,
        "verified_by": "deterministic",
        "model": "",
        "overall_status": "RECRUITING",
        "last_update": "2025-01-01",
    }
    ps_same = {"statusModule": {"overallStatus": "RECRUITING", "lastUpdatePostDateStruct": {"date": "2025-01-01"}}}
    ps_updated = {"statusModule": {"overallStatus": "COMPLETED", "lastUpdatePostDateStruct": {"date": "2026-06-01"}}}
    assert rp._cached_entry_valid(base, "m1", ps=ps_same, include_all=False) is True
    assert rp._cached_entry_valid(base, "m1", ps=ps_same, include_all=True) is False
    assert rp._cached_entry_valid(base, "m1", ps=ps_updated, include_all=False) is False

    # Excluded study in cache is not published to Parquet tables
    con = connect(tmp_path / "fwork")
    try:
        con.execute("CREATE TABLE studies (nct_id VARCHAR)")
        con.execute("INSERT INTO studies VALUES ('NCT04689828')")
        counts = rp.publish_registry_tables(
            con,
            {
                "NCT04689828": {"result": {}, "links": [], "drugs": []},
                "NCT99999999": {"result": {}, "links": [], "drugs": []},
            },
            tmp_path / "out",
        )
        assert counts["study_approval_links"] == 1
        assert counts["study_registry_links"] == 2
    finally:
        con.close()


def test_build_and_publish_regulatory_approvals(tmp_path):
    import io
    import zipfile

    drugsfda = [
        {
            "application_number": "NDA218709",
            "sponsor_name": "X4 PHARMACEUTICALS",
            "submissions": [
                {
                    "submission_type": "ORIG",
                    "submission_status": "AP",
                    "submission_status_date": "20250426",
                    "submission_class_code": "TYPE 1",
                }
            ],
            "products": [
                {
                    "brand_name": "XOLREMDI",
                    "marketing_status": "Prescription",
                    "active_ingredients": [{"name": "MAVORIXAFOR"}],
                }
            ],
        },
        {
            "application_number": "BLA761999",
            "sponsor_name": "BIO CORP",
            "submissions": [
                {
                    "submission_type": "ORIG",
                    "submission_status": "AP",
                    "submission_status_date": "20250601",
                    "submission_class_code": "UNKNOWN",
                }
            ],
            "products": [{"brand_name": "BIOSIM", "marketing_status": "Prescription", "active_ingredients": []}],
        },
        {
            "application_number": "ANDA099999",
            "sponsor_name": "GENERIC CO",
            "submissions": [
                {"submission_type": "ORIG", "submission_status": "AP", "submission_status_date": "20250101"}
            ],
            "products": [],
        },
    ]
    ema = [
        {
            "category": "Human",
            "ema_product_number": "EMEA/H/C/006496",
            "name_of_medicine": "Xolremdi",
            "active_substance": "mavorixafor",
            "marketing_authorisation_date": "15/07/2025",
            "marketing_authorisation_developer_applicant_holder": "X4 Pharma",
            "medicine_status": "Authorised",
            "medicine_url": "https://www.ema.europa.eu/en/medicines/human/EPAR/xolremdi",
            "generic": "No",
            "biosimilar": "No",
        },
        {
            "category": "Veterinary",
            "ema_product_number": "EMEA/V/C/000001",
            "name_of_medicine": "VetDrug",
            "marketing_authorisation_date": "01/01/2025",
        },
    ]
    noc_main = [
        {
            "noc_number": "38430",
            "noc_on_submission_type": "New Drug Submission (NDS)",
            "noc_date": "2025-09-01",
            "noc_manufacturer_name": "Boehringer",
        },
        {
            "noc_number": "99999",
            "noc_on_submission_type": "Supplemental New Drug Submission (SNDS)",
            "noc_date": "2025-09-02",
            "noc_manufacturer_name": "Other",
        },
    ]
    noc_ing = [{"noc_number": "38430", "noc_pi_medic_ingr_name": "NERANDOMILAST"}]
    noc_brands = [{"noc_number": "38430", "noc_br_brandname": "JASCAYD"}]

    rows = rp.build_regulatory_approvals_rows(drugsfda, ema, noc_main, noc_ing, noc_brands)
    assert len(rows) == 4  # 2 FDA (ANDA skipped) + 1 EMA (Vet skipped) + 1 HC (SNDS skipped)
    by_key = {(r[0], r[2]): r for r in rows}
    assert by_key[("FDA", "NDA218709")][5] is True  # is_novel (TYPE 1)
    assert by_key[("FDA", "NDA218709")][10] == 2025
    assert by_key[("FDA", "BLA761999")][5] is False
    assert by_key[("EMA", "EMEA/H/C/006496")][5] is True
    assert by_key[("Health Canada", "38430")][6] == "JASCAYD"

    # Publish via S3/LocalStore cached blobs
    store = LocalStore(tmp_path / "data")
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("drugsfda.json", json.dumps({"results": drugsfda}))
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "drugsfda.zip").write_bytes(zbuf.getvalue())
    (src_dir / "ema.json").write_text(json.dumps({"data": ema}))
    (src_dir / "noc.json").write_text(json.dumps(noc_main))
    (src_dir / "noc_ingredients.json").write_text(json.dumps(noc_ing))
    (src_dir / "noc_brands.json").write_text(json.dumps(noc_brands))
    for name in ("drugsfda.zip", "ema.json", "noc.json", "noc_ingredients.json", "noc_brands.json"):
        store.upload(src_dir / name, f"{rp.REGISTRY_SOURCES_PREFIX}{name}")

    con = connect(tmp_path / "work")
    try:
        n = rp.publish_regulatory_approvals(con, store, tmp_path / "work", tmp_path / "out", allow_download=False)
        assert n == 4
        assert (tmp_path / "out" / "regulatory_approvals" / "data.parquet").exists()
    finally:
        con.close()

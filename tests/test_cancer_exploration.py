import json
from datetime import date

import duckdb

from ct_pipeline import cancer_exploration


def test_classify_cancer_code():
    assert cancer_exploration.classify_cancer_code("C92") == "Hematologic (Blood)"
    assert cancer_exploration.classify_cancer_code("D46") == "Hematologic (Blood)"
    assert cancer_exploration.classify_cancer_code("C50") == "Breast"
    assert cancer_exploration.classify_cancer_code("C18") == "Colorectal"
    assert cancer_exploration.classify_cancer_code("C20") == "Colorectal"
    assert cancer_exploration.classify_cancer_code("C34") == "Lung & Thoracic"
    assert cancer_exploration.classify_cancer_code("C76", "C76.0") == "Head & Neck"
    assert cancer_exploration.classify_cancer_code("C80") == cancer_exploration.UNSPECIFIED_GROUP
    assert cancer_exploration.classify_cancer_code(None) == cancer_exploration.UNSPECIFIED_GROUP


def test_summarize_durations_and_evaluate_grouping():
    s = cancer_exploration.summarize_durations([100, 200, 300, 400, 500])
    assert s["n"] == 5
    assert s["mean"] == 300.0
    assert s["median"] == 300.0
    assert s["p25"] == 200.0
    assert s["p75"] == 400.0
    assert s["iqr"] == 200.0

    # Two tightly separated groups should have high eta^2 and positive CV R^2
    rows = [{"duration_days": 500 + i, "g": "A"} for i in range(10)] + [
        {"duration_days": 2000 + i, "g": "B"} for i in range(10)
    ]
    res = cancer_exploration.evaluate_grouping(rows, lambda r: r["g"])
    assert res["eta2"] > 0.99
    assert res["cv_r2"] > 0.99
    assert res["within_sd"] < res["overall_sd"]
    assert res["kruskal_wallis_h"] > 10.0


def test_write_report_end_to_end(tmp_path):
    con = duckdb.connect()
    try:
        con.execute(
            """
            CREATE TABLE studies (
                nct_id VARCHAR, overall_status VARCHAR, study_type VARCHAR, primary_purpose VARCHAR,
                phase_group VARCHAR, start_date DATE, start_date_type VARCHAR,
                completion_date DATE, completion_date_type VARCHAR, start_end INTEGER,
                enrollment_count INTEGER, lead_sponsor_class VARCHAR
            );
            CREATE TABLE study_condition_codes (
                nct_id VARCHAR, code_system VARCHAR, code VARCHAR, icd10_chapter INTEGER, icd10_category VARCHAR
            );
            CREATE TABLE study_locations (nct_id VARCHAR, country VARCHAR);
            CREATE TABLE study_outcomes (nct_id VARCHAR, outcome_type VARCHAR, time_frame VARCHAR);
            """
        )

        studies = [
            # Eligible completed cancer treatment trials
            (
                "NCT00000001",
                "COMPLETED",
                "INTERVENTIONAL",
                "TREATMENT",
                "PHASE3",
                date(2017, 1, 1),
                "ACTUAL",
                date(2022, 1, 1),
                "ACTUAL",
                1826,
                400,
                "INDUSTRY",
            ),
            (
                "NCT00000002",
                "COMPLETED",
                "INTERVENTIONAL",
                "TREATMENT",
                "PHASE3",
                date(2017, 1, 1),
                "ACTUAL",
                date(2021, 1, 1),
                "ACTUAL",
                1461,
                250,
                "INDUSTRY",
            ),
            (
                "NCT00000003",
                "COMPLETED",
                "INTERVENTIONAL",
                "TREATMENT",
                "PHASE3",
                date(2018, 1, 1),
                "ACTUAL",
                date(2021, 6, 1),
                "ACTUAL",
                1247,
                120,
                "OTHER",
            ),
            (
                "NCT00000004",
                "COMPLETED",
                "INTERVENTIONAL",
                "TREATMENT",
                "PHASE2",
                date(2018, 1, 1),
                "ACTUAL",
                date(2021, 1, 1),
                "ACTUAL",
                1096,
                80,
                "OTHER",
            ),
            (
                "NCT00000005",
                "COMPLETED",
                "INTERVENTIONAL",
                "TREATMENT",
                "PHASE2",
                date(2018, 1, 1),
                "ACTUAL",
                date(2022, 1, 1),
                "ACTUAL",
                1461,
                90,
                "INDUSTRY",
            ),
            # Multi-cancer trial (breast + colon)
            (
                "NCT00000006",
                "COMPLETED",
                "INTERVENTIONAL",
                "TREATMENT",
                "PHASE1",
                date(2019, 1, 1),
                "ACTUAL",
                date(2022, 1, 1),
                "ACTUAL",
                1096,
                45,
                "INDUSTRY",
            ),
            # Excluded: non-treatment purpose
            (
                "NCT00000007",
                "COMPLETED",
                "INTERVENTIONAL",
                "DIAGNOSTIC",
                "PHASE2",
                date(2018, 1, 1),
                "ACTUAL",
                date(2020, 1, 1),
                "ACTUAL",
                731,
                50,
                "OTHER",
            ),
            # Excluded: non-Chapter 2 (Chapter 10 respiratory)
            (
                "NCT00000008",
                "COMPLETED",
                "INTERVENTIONAL",
                "TREATMENT",
                "PHASE3",
                date(2018, 1, 1),
                "ACTUAL",
                date(2020, 1, 1),
                "ACTUAL",
                731,
                200,
                "INDUSTRY",
            ),
            # Excluded: ESTIMATED completion date
            (
                "NCT00000009",
                "COMPLETED",
                "INTERVENTIONAL",
                "TREATMENT",
                "PHASE3",
                date(2018, 1, 1),
                "ACTUAL",
                date(2020, 1, 1),
                "ESTIMATED",
                731,
                200,
                "INDUSTRY",
            ),
        ]
        con.executemany("INSERT INTO studies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", studies)

        codes = [
            ("NCT00000001", "ICD10CM", "C92.0", 2, "C92"),  # Hematologic
            ("NCT00000002", "ICD10CM", "C50.9", 2, "C50"),  # Breast
            ("NCT00000003", "ICD10CM", "C18.9", 2, "C18"),  # Colorectal
            ("NCT00000004", "ICD10CM", "C50.9", 2, "C50"),  # Breast
            ("NCT00000005", "ICD10CM", "C90.0", 2, "C90"),  # Hematologic
            ("NCT00000006", "ICD10CM", "C50.9", 2, "C50"),  # Multi-cancer
            ("NCT00000006", "ICD10CM", "C18.9", 2, "C18"),
            ("NCT00000007", "ICD10CM", "C50.9", 2, "C50"),
            ("NCT00000008", "ICD10CM", "J45.9", 10, "J45"),
            ("NCT00000009", "ICD10CM", "C34.9", 2, "C34"),
        ]
        con.executemany("INSERT INTO study_condition_codes VALUES (?, ?, ?, ?, ?)", codes)
        con.executemany(
            "INSERT INTO study_locations VALUES (?, ?)",
            [("NCT00000001", "United States"), ("NCT00000002", "United States"), ("NCT00000002", "Canada")],
        )
        con.executemany(
            "INSERT INTO study_outcomes VALUES (?, ?, ?)",
            [("NCT00000001", "primary", "Up to 3 years"), ("NCT00000002", "primary", "Up to 24 months")],
        )

        out_dir = tmp_path / "out"
        results = cancer_exploration.write_report(con, out_dir, run_id="test-run")
        assert results["cohorts"]["all_phases"]["overall"]["n"] == 6
        assert results["cohorts"]["phase3"]["overall"]["n"] == 3

        groups = {r["cancer_group"]: r["n"] for r in results["cohorts"]["all_phases"]["subcategories"]}
        assert groups == {
            "Hematologic (Blood)": 2,
            "Breast": 2,
            "Colorectal": 1,
            cancer_exploration.MULTI_CANCER_GROUP: 1,
        }

        assert (out_dir / "summary.json").exists()
        assert (out_dir / "cancer_subcategories.csv").exists()
        assert (out_dir / "report.md").exists()
        loaded = json.loads((out_dir / "summary.json").read_text())
        assert loaded["run_id"] == "test-run"
    finally:
        con.close()

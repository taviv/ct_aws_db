import json
from datetime import date

import duckdb

from ct_pipeline import secondary_outcomes_exploration as exp


def test_fit_ols_recovers_exact_linear_relationship():
    x_rows = [[1.0, float(i), float(i % 3)] for i in range(1, 31)]
    y = [10.0 + 2.5 * r[1] - 4.0 * r[2] for r in x_rows]
    beta, se = exp.fit_ols(x_rows, y, ridge=0.0)
    assert abs(beta[0] - 10.0) < 1e-6
    assert abs(beta[1] - 2.5) < 1e-6
    assert abs(beta[2] + 4.0) < 1e-6
    assert all(e < 1e-6 for e in se)


def test_write_report_end_to_end(tmp_path):
    con = duckdb.connect()
    try:
        con.execute(
            """
            CREATE TABLE studies (
                nct_id VARCHAR, overall_status VARCHAR, study_type VARCHAR, primary_purpose VARCHAR,
                phase_group VARCHAR, start_date DATE, start_date_type VARCHAR,
                primary_completion_date DATE, primary_completion_date_type VARCHAR,
                completion_date DATE, completion_date_type VARCHAR, start_end INTEGER,
                enrollment_count INTEGER, lead_sponsor_class VARCHAR
            );
            CREATE TABLE study_condition_codes (
                nct_id VARCHAR, code_system VARCHAR, icd10_chapter INTEGER
            );
            CREATE TABLE study_locations (nct_id VARCHAR, country VARCHAR);
            CREATE TABLE study_outcomes (nct_id VARCHAR, outcome_type VARCHAR, time_frame VARCHAR);
            """
        )

        # Build 24 synthetic completed Phase 3 treatment trials where secondary excess drives duration & tail
        studies = []
        outcomes = []
        locations = []
        codes = []
        for i in range(24):
            nct = f"NCT{i + 1:08d}"
            has_sec = i >= 6
            excess_days = 0 if i < 12 else (365 if i < 18 else 730)
            dur = 500 + (150 if has_sec else 0) + excess_days + (i % 5) * 15
            tail = excess_days // 2 + (20 if has_sec else 0)
            start = date(2018, 1, 1)
            prim_done = date.fromordinal(start.toordinal() + dur - tail)
            done = date.fromordinal(start.toordinal() + dur)
            studies.append(
                (
                    nct,
                    "COMPLETED",
                    "INTERVENTIONAL",
                    "TREATMENT",
                    "PHASE3",
                    start,
                    "ACTUAL",
                    prim_done,
                    "ACTUAL",
                    done,
                    "ACTUAL",
                    dur,
                    100 + i * 20,
                    "INDUSTRY" if i % 2 == 0 else "OTHER",
                )
            )
            outcomes.append((nct, "primary", "Up to 12 months"))
            if has_sec:
                sec_months = 12 + (excess_days // 30)
                outcomes.append((nct, "secondary", f"Up to {sec_months} months"))
            locations.append((nct, "United States"))
            codes.append((nct, "ICD10CM", 2 if i % 4 == 0 else 9))

        # Excluded non-Phase 3 study
        studies.append(
            (
                "NCT99999999",
                "COMPLETED",
                "INTERVENTIONAL",
                "TREATMENT",
                "PHASE2",
                date(2018, 1, 1),
                "ACTUAL",
                date(2020, 1, 1),
                "ACTUAL",
                date(2020, 6, 1),
                "ACTUAL",
                882,
                100,
                "INDUSTRY",
            )
        )

        con.executemany(
            "INSERT INTO studies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            studies,
        )
        con.executemany("INSERT INTO study_outcomes VALUES (?, ?, ?)", outcomes)
        con.executemany("INSERT INTO study_locations VALUES (?, ?)", locations)
        con.executemany("INSERT INTO study_condition_codes VALUES (?, ?, ?)", codes)

        out_dir = tmp_path / "out"
        results = exp.write_report(con, out_dir, run_id="test-sec")
        sec = results["cohorts"]["all_2016_plus"]
        assert sec["n"] == 24
        assert sec["n_complete_primary"] == 24

        cv = sec["cv_models"]
        assert (
            cv["covariates_plus_secondary"]["duration_days"]["cv_r2"]
            > cv["covariates_no_secondary"]["duration_days"]["cv_r2"]
        )
        assert (out_dir / "summary.json").exists()
        assert (out_dir / "secondary_breakdown.csv").exists()
        assert (out_dir / "report.md").exists()
        assert json.loads((out_dir / "summary.json").read_text())["run_id"] == "test-sec"
    finally:
        con.close()

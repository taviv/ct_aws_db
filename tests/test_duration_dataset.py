import csv
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import duckdb

from ct_pipeline import duration_dataset
from ct_pipeline.config import CURRENT_KEY
from ct_pipeline.storage import LocalStore


def _seed_db(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE studies (
            nct_id VARCHAR,
            overall_status VARCHAR,
            phase_group VARCHAR,
            start_date DATE,
            start_date_type VARCHAR,
            completion_date DATE,
            completion_date_type VARCHAR,
            start_end INTEGER,
            lead_sponsor_name VARCHAR,
            lead_sponsor_class VARCHAR,
            enrollment_count INTEGER,
            enrollment_type VARCHAR,
            study_type VARCHAR,
            primary_purpose VARCHAR,
            allocation VARCHAR,
            intervention_model VARCHAR,
            masking VARCHAR,
            has_dmc BOOLEAN
        )
        """
    )
    con.execute(
        """
        INSERT INTO studies VALUES
        ('NCT1', 'COMPLETED', 'PHASE3', '2020-01-01', 'ACTUAL', '2021-01-01', 'ACTUAL', 366,
         'Acme Pharma', 'INDUSTRY', 500, 'ACTUAL', 'INTERVENTIONAL', 'TREATMENT', 'RANDOMIZED', 'PARALLEL',
         'DOUBLE', TRUE),
        ('NCT2', 'COMPLETED', 'PHASE3', '2019-06-01', 'ACTUAL', '2021-06-01', 'ACTUAL', 731,
         'State Univ', 'OTHER', 200, 'ACTUAL', 'INTERVENTIONAL', 'PREVENTION',
         'NON_RANDOMIZED', 'SINGLE_GROUP', 'NONE', FALSE),
        ('NCT3', 'COMPLETED', 'PHASE3', '2018-01-01', NULL, '2019-01-01', NULL, 365,
         'NIH', 'NIH', 120, 'ACTUAL', 'OBSERVATIONAL', NULL, NULL, NULL, NULL, NULL),
        ('NCT4', 'COMPLETED', 'PHASE2/PHASE3', '2020-01-01', 'ACTUAL', '2022-01-01', 'ACTUAL', 731,
         'BioCo', 'INDUSTRY', 300, 'ACTUAL', 'INTERVENTIONAL', 'TREATMENT', 'RANDOMIZED', 'PARALLEL', 'DOUBLE', TRUE),
        ('NCT5', 'RECRUITING', 'PHASE3', '2022-01-01', 'ACTUAL', '2025-01-01', 'ESTIMATED', 1096,
         'Acme Pharma', 'INDUSTRY', 400, 'ESTIMATED', 'INTERVENTIONAL', 'TREATMENT',
         'RANDOMIZED', 'PARALLEL', 'DOUBLE', FALSE),
        ('NCT6', 'COMPLETED', 'PHASE2', '2020-01-01', 'ACTUAL', '2021-01-01', 'ACTUAL', 366,
         'Acme Pharma', 'INDUSTRY', 100, 'ACTUAL', 'INTERVENTIONAL', 'TREATMENT', 'RANDOMIZED', 'PARALLEL',
         'NONE', FALSE),
        ('NCT7', 'COMPLETED', 'PHASE3', '2020-01-01', 'ACTUAL', '2020-01-01', 'ACTUAL', 0,
         'Acme Pharma', 'INDUSTRY', 50, 'ACTUAL', 'INTERVENTIONAL', 'TREATMENT', 'RANDOMIZED', 'PARALLEL',
         'NONE', FALSE),
        ('NCT8', 'COMPLETED', 'PHASE3', '2020-01-01', 'ACTUAL', '2021-01-01', 'ESTIMATED', 366,
         'Est Sponsor', 'INDUSTRY', 250, 'ACTUAL', 'INTERVENTIONAL', 'TREATMENT', 'RANDOMIZED', 'PARALLEL',
         'DOUBLE', FALSE),
        ('NCT9', 'COMPLETED', 'PHASE3', '2020-01-01', 'ACTUAL', NULL, NULL, NULL,
         'No End', 'OTHER', 80, 'ACTUAL', 'INTERVENTIONAL', 'TREATMENT', 'RANDOMIZED', 'PARALLEL', 'NONE', NULL)
        """
    )
    con.execute("CREATE TABLE study_locations (nct_id VARCHAR, country VARCHAR)")
    con.execute(
        """
        INSERT INTO study_locations VALUES
        ('NCT1', 'United States'),
        ('NCT1', 'United States'),
        ('NCT1', 'Canada'),
        ('NCT2', 'Germany'),
        ('NCT4', 'United States')
        """
    )
    con.execute(
        """
        CREATE TABLE study_condition_codes (
            nct_id VARCHAR,
            code_system VARCHAR,
            code VARCHAR,
            icd10_chapter INTEGER,
            match_type VARCHAR
        )
        """
    )
    con.execute(
        """
        INSERT INTO study_condition_codes VALUES
        -- NCT1: broad ch 9 (x2) vs exact ch 2 (x1) -> exact wins for primary chapter; both appear in multi-hot
        ('NCT1', 'ICD10CM', 'I10', 9, 'broad'),
        ('NCT1', 'ICD10CM', 'I11', 9, 'broad'),
        ('NCT1', 'ICD10CM', 'C34', 2, 'exact'),
        ('NCT1', 'MONDO', 'MONDO:1', 1, 'exact'),
        -- NCT2: ch 10 has 3 repeated evidence rows for one code vs ch 4 with 2 distinct codes -> ch 4 wins
        ('NCT2', 'ICD10CM', 'J45', 10, 'exact'),
        ('NCT2', 'ICD10CM', 'J45', 10, 'exact'),
        ('NCT2', 'ICD10CM', 'J45', 10, 'exact'),
        ('NCT2', 'ICD10CM', 'E11', 4, 'exact'),
        ('NCT2', 'ICD10CM', 'E66', 4, 'exact'),
        -- NCT3: uncoded in ICD10CM (only non-ICD10CM row)
        ('NCT3', 'UMLS', 'C0001', NULL, 'exact'),
        -- NCT4: single chapter
        ('NCT4', 'ICD10CM', 'G20', 6, 'exact')
        """
    )
    con.execute("CREATE TABLE study_outcomes (nct_id VARCHAR, outcome_type VARCHAR, time_frame VARCHAR)")
    con.execute(
        """
        INSERT INTO study_outcomes VALUES
        ('NCT1', 'primary', 'Baseline up to Week 24'),
        ('NCT1', 'primary', 'Up to 2 years'),
        ('NCT1', 'secondary', 'Up to 5 years'),
        ('NCT2', 'primary', 'Month 6'),
        ('NCT2', 'primary', 'Through end of study'),
        ('NCT3', 'primary', 'At hospital discharge')
        """
    )
    con.execute("CREATE TABLE study_interventions (nct_id VARCHAR, intervention_type VARCHAR, name VARCHAR)")
    con.execute(
        """
        INSERT INTO study_interventions VALUES
        ('NCT1', 'DRUG', 'Drug A'),
        ('NCT1', 'BIOLOGICAL', 'Drug B'),
        ('NCT1', 'DRUG', 'Placebo'),
        ('NCT2', 'DRUG', 'Drug C')
        """
    )
    con.execute("CREATE TABLE study_text (nct_id VARCHAR, eligibility_criteria VARCHAR)")
    nct1_elig = (
        "Inclusion Criteria:\n"
        "* Age >= 18\n"
        "* Histologically confirmed NSCLC with EGFR mutation\n"
        "Exclusion Criteria:\n"
        "* Active CNS metastases\n"
        "* Prior therapy"
    )
    con.executemany(
        "INSERT INTO study_text VALUES (?, ?)",
        [
            ("NCT1", nct1_elig),
            ("NCT2", "Inclusion Criteria:\n1. Adult patients\n2. Informed consent"),
            ("NCT3", None),
        ],
    )


def test_filtering_and_feature_extraction():
    con = duckdb.connect()
    _seed_db(con)

    rows = duration_dataset.fetch_rows(con)
    assert [r["nct_id"] for r in rows] == ["NCT1", "NCT2", "NCT3", "NCT5", "NCT7", "NCT8", "NCT9"]
    assert list(rows[0].keys()) == duration_dataset.COLUMNS

    by_id = {r["nct_id"]: r for r in rows}
    nct1, nct2, nct3, nct5, nct7, nct9 = (by_id[k] for k in ("NCT1", "NCT2", "NCT3", "NCT5", "NCT7", "NCT9"))
    assert nct1["overall_status"] == "COMPLETED"
    assert nct1["duration_days"] == 366
    assert nct1["icd10_chapter"] == 2
    assert nct1["num_icd10_chapters"] == 2
    assert "icd10_ch_01" not in nct1 and "icd10_chapter_title" not in nct1 and "icd10_chapters" not in nct1
    assert nct1["num_locations"] == 3 and nct1["num_countries"] == 2
    assert nct1["has_no_locations"] == 0 and nct1["is_multicountry"] == 1
    assert nct1["subjects_per_location"] == 166.6667
    assert nct1["locations_per_country"] == 1.5
    assert nct1["us_location_share"] == 0.6667 and nct1["top_country_share"] == 0.6667
    assert nct1["has_us"] == 1 and nct1["has_canada"] == 1 and nct1["has_eu_uk"] == 0 and nct1["has_other_region"] == 0
    assert nct1["sponsor_name"] == "Acme Pharma" and nct1["sponsor_class"] == "INDUSTRY"
    assert nct1["num_subjects"] == 500 and nct1["study_type"] == "INTERVENTIONAL"
    assert nct1["num_primary_outcomes"] == 2 and nct1["primary_outcome_max_days"] == 730.5
    assert nct1["num_secondary_outcomes"] == 1 and nct1["has_secondary_outcomes"] == 1
    assert nct1["secondary_outcome_max_days"] == 1826.2
    assert nct1["secondary_excess_days"] == 1095.7
    assert nct1["all_outcome_max_days"] == 1826.2
    assert nct1["total_outcomes"] == 3 and nct1["total_criteria"] == 4 and nct1["num_interventions"] == 3
    assert nct1["has_dmc"] == 1 and nct1["requires_biomarker_or_biopsy"] == 1
    assert nct1["protocol_complexity_index"] == 1.0
    assert nct1["start_date"] == date(2020, 1, 1) and nct1["start_year"] == 2020
    assert nct1["start_date_type"] == "ACTUAL" and nct1["completion_date_type"] == "ACTUAL"
    assert "completion_date" not in nct1

    assert nct2["icd10_chapter"] == 4
    assert nct2["num_icd10_chapters"] == 2
    assert nct2["num_locations"] == 1 and nct2["num_countries"] == 1
    assert nct2["has_no_locations"] == 0 and nct2["is_multicountry"] == 0
    assert nct2["subjects_per_location"] == 200.0 and nct2["locations_per_country"] == 1.0
    assert nct2["us_location_share"] == 0.0 and nct2["top_country_share"] == 1.0
    assert nct2["has_eu_uk"] == 1 and nct2["has_us"] == 0
    assert nct2["num_primary_outcomes"] == 2 and nct2["primary_outcome_max_days"] == 182.6
    assert nct2["num_secondary_outcomes"] == 0 and nct2["has_secondary_outcomes"] == 0
    assert nct2["secondary_outcome_max_days"] is None
    assert nct2["secondary_excess_days"] == 0.0
    assert nct2["all_outcome_max_days"] == 182.6
    assert nct2["total_outcomes"] == 2 and nct2["total_criteria"] == 2 and nct2["num_interventions"] == 1
    assert nct2["has_dmc"] == 0 and nct2["requires_biomarker_or_biopsy"] == 0
    assert 0.0 < nct2["protocol_complexity_index"] < nct1["protocol_complexity_index"]

    # Uncoded study with zero locations and legacy NULL date types is retained
    assert nct3["icd10_chapter"] is None
    assert nct3["num_icd10_chapters"] == 0
    assert nct3["num_locations"] == 0 and nct3["num_countries"] == 0
    assert nct3["has_no_locations"] == 1 and nct3["is_multicountry"] == 0
    assert nct3["subjects_per_location"] is None and nct3["locations_per_country"] is None
    assert nct3["us_location_share"] is None and nct3["top_country_share"] is None
    assert all(nct3[col] == 0 for col in duration_dataset.REGION_COLUMNS)
    assert nct3["num_primary_outcomes"] == 1 and nct3["primary_outcome_max_days"] is None
    assert nct3["num_secondary_outcomes"] == 0 and nct3["has_secondary_outcomes"] == 0
    assert nct3["secondary_outcome_max_days"] is None
    assert nct3["secondary_excess_days"] is None
    assert nct3["all_outcome_max_days"] is None
    assert nct3["total_outcomes"] == 1 and nct3["total_criteria"] == 0 and nct3["num_interventions"] == 0
    assert nct3["has_dmc"] == 0 and nct3["requires_biomarker_or_biopsy"] == 0
    assert 0.0 <= nct3["protocol_complexity_index"] < nct2["protocol_complexity_index"]
    assert nct3["study_type"] == "OBSERVATIONAL"

    # Non-completed trial is retained with its overall_status and date types
    assert nct5["overall_status"] == "RECRUITING"
    assert nct5["duration_days"] == 1096
    assert nct5["completion_date_type"] == "ESTIMATED"

    # Zero or missing duration is preserved as NULL duration_days
    assert nct7["duration_days"] is None and nct9["duration_days"] is None


def test_options_coded_only_phases_statuses_and_actual_dates():
    con = duckdb.connect()
    _seed_db(con)

    coded = duration_dataset.fetch_rows(con, coded_only=True)
    assert [r["nct_id"] for r in coded] == ["NCT1", "NCT2"]

    with_p23 = duration_dataset.fetch_rows(con, phases="PHASE3,PHASE2/3")
    assert [r["nct_id"] for r in with_p23] == ["NCT1", "NCT2", "NCT3", "NCT4", "NCT5", "NCT7", "NCT8", "NCT9"]

    completed_actual = duration_dataset.fetch_rows(con, statuses="COMPLETED", actual_dates_only=True)
    assert [r["nct_id"] for r in completed_actual] == ["NCT1", "NCT2", "NCT3"]


def test_write_dataset_outputs_csv_parquet_and_summary(tmp_path):
    con = duckdb.connect()
    _seed_db(con)

    out_dir = tmp_path / "out"
    summary = duration_dataset.write_dataset(con, out_dir, run_id="run-123")

    assert summary["run_id"] == "run-123"
    assert summary["rows"] == 7
    assert summary["rows_with_duration"] == 5
    assert summary["coded_rows"] == 2
    assert summary["uncoded_rows"] == 5
    assert summary["multi_chapter_rows"] == 2
    assert summary["zero_location_rows"] == 5
    assert summary["duration_days"]["min"] == 365
    assert summary["duration_days"]["max"] == 1096
    assert summary["missing"]["duration_days"] == 2
    assert summary["missing"]["icd10_chapter"] == 5
    assert summary["missing"]["primary_outcome_max_days"] == 5
    assert summary["missing"]["secondary_outcome_max_days"] == 6
    assert summary["missing"]["secondary_excess_days"] == 5
    assert summary["missing"]["all_outcome_max_days"] == 5
    assert summary["by_overall_status"] == {"COMPLETED": 6, "RECRUITING": 1}
    assert summary["by_region"] == {
        "has_us": 1,
        "has_canada": 1,
        "has_eu_uk": 1,
        "has_china": 0,
        "has_japan": 0,
        "has_latam": 0,
        "has_apac_other": 0,
        "has_other_region": 0,
    }
    assert summary["by_study_type"] == {"INTERVENTIONAL": 6, "OBSERVATIONAL": 1}

    with (out_dir / "phase3_duration.csv").open() as f:
        csv_rows = list(csv.DictReader(f))
    assert len(csv_rows) == 7
    assert list(csv_rows[0].keys()) == duration_dataset.COLUMNS

    pq_count = con.execute(f"SELECT count(*) FROM read_parquet('{out_dir / 'phase3_duration.parquet'}')").fetchone()[0]
    assert pq_count == 7

    saved = json.loads((out_dir / "summary.json").read_text())
    assert saved == summary


def test_cli_against_local_snapshot(tmp_path):
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "dataset"
    store = LocalStore(data_dir)
    con = duckdb.connect()
    _seed_db(con)
    tables = {}
    for table in duration_dataset.TABLES:
        p = tmp_path / f"{table}.parquet"
        con.execute(f"COPY {table} TO '{p}' (FORMAT parquet)")
        key = f"curated/r1/{table}/data.parquet"
        store.upload(p, key)
        tables[table] = key
    store.put_json(CURRENT_KEY, {"run_id": "r1", "tables": tables})
    con.close()

    script = Path(__file__).resolve().parents[1] / "scripts" / "extract_phase3_duration_dataset.py"
    res = subprocess.run(
        [
            sys.executable,
            str(script),
            "--data",
            str(data_dir),
            "--out",
            str(out_dir),
            "--audit-outcomes",
            "--upload",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "7 PHASE3 trials" in res.stdout
    assert (out_dir / "phase3_duration.csv").exists()
    assert (out_dir / "phase3_duration.parquet").exists()
    assert (out_dir / "summary.json").exists()
    assert (out_dir / "outcome_audit.csv").exists()
    assert store.get_json(duration_dataset.PREFIX + "summary.json")["rows"] == 7

    with (out_dir / "outcome_audit.csv").open() as f:
        audit_rows = list(csv.DictReader(f))
    # NCT1: primary_outcome_max_days (730.5) > duration_days (366) -> suspicious
    # NCT2: normal parsed -> random
    # NCT3: 'At hospital discharge' -> unparsed
    assert {(r["bucket"], r["nct_id"]) for r in audit_rows} == {
        ("suspicious", "NCT1"),
        ("random", "NCT2"),
        ("unparsed", "NCT3"),
    }


def test_cli_handles_snapshot_without_condition_codes(tmp_path):
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "dataset"
    store = LocalStore(data_dir)
    con = duckdb.connect()
    _seed_db(con)
    tables = {}
    for table in ("studies", "study_interventions", "study_locations", "study_outcomes", "study_text"):
        p = tmp_path / f"{table}.parquet"
        con.execute(f"COPY {table} TO '{p}' (FORMAT parquet)")
        key = f"curated/r0/{table}/data.parquet"
        store.upload(p, key)
        tables[table] = key
    store.put_json(CURRENT_KEY, {"run_id": "r0", "tables": tables})
    con.close()

    script = Path(__file__).resolve().parents[1] / "scripts" / "extract_phase3_duration_dataset.py"
    res = subprocess.run(
        [sys.executable, str(script), "--data", str(data_dir), "--out", str(out_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "7 PHASE3 trials" in res.stdout
    assert json.loads((out_dir / "summary.json").read_text())["coded_rows"] == 0

    fail = subprocess.run(
        [sys.executable, str(script), "--data", str(data_dir), "--out", str(out_dir), "--coded-only"],
        capture_output=True,
        text=True,
    )
    assert fail.returncode != 0
    assert "study_condition_codes" in fail.stderr


def test_frame_days_parsing():
    assert duration_dataset.frame_days("Baseline up to Week 24") == 168.0
    assert duration_dataset.frame_days("12-month follow-up") == 365.3
    assert duration_dataset.frame_days("Up to 1 year 6 months") == 547.9
    assert duration_dataset.frame_days("Up to 1,200 days") == 1200.0
    assert duration_dataset.frame_days(".5 years") == 182.6
    assert duration_dataset.frame_days("Weeks 4, 8, and 12") == 84.0
    assert duration_dataset.frame_days("Week 4 and 6 months") == 182.6
    assert duration_dataset.frame_days("At Week 24.") == 168.0
    assert duration_dataset.frame_days("Week 4 - Week 24") == 168.0
    assert duration_dataset.frame_days("Week 1,Week 24") == 168.0
    assert duration_dataset.frame_days("48 hours") == 2.0
    assert duration_dataset.frame_days("24hrs, 1 week") == 7.0
    assert duration_dataset.frame_days("30 minutes after brushing") == 0.0
    assert duration_dataset.frame_days("120 minutes") == 0.1
    assert duration_dataset.frame_days("Two years") == 730.5
    assert duration_dataset.frame_days("One year and six months") == 547.9
    assert duration_dataset.frame_days("Baseline, two and three months") == 91.3
    assert duration_dataset.frame_days("Eight weeks") == 56.0
    assert duration_dataset.frame_days("up to seven days after delivery.") == 7.0
    assert duration_dataset.frame_days("6months after surgery") == 182.6
    assert duration_dataset.frame_days("9-12weeks") == 84.0
    assert duration_dataset.frame_days("At the 16th week after administration.") == 112.0
    assert duration_dataset.frame_days("conditioning (day +7 to day +14) through discharge (day +60)") == 60.0
    assert duration_dataset.frame_days("Cycle 2, cycle 4, cycle 6(each cycle is 21 days).") == 126.0
    assert (
        duration_dataset.frame_days("Cycle 1 Day 1, up to Day 42 of chemotherapy cycle 2 (Cycle length = 42 days)")
        == 84.0
    )
    assert duration_dataset.frame_days("At the end of Cycle 6 (each cycle is 21 days)") == 126.0
    assert duration_dataset.frame_days("3 cycles (3 months / one month for each cycle)") == 91.3
    assert duration_dataset.frame_days("6 cycles of 21-day treatment cycles") == 126.0
    assert duration_dataset.frame_days("Cycle 6 Day 21 (each cycle is 21 days)") == 126.0
    assert duration_dataset.frame_days("five 21-day cycles") == 105.0
    assert duration_dataset.frame_days("6 cycles (21 days/cycle)") == 126.0
    assert duration_dataset.frame_days("6 cycles, 21 days each") == 126.0
    assert duration_dataset.frame_days("6 cycles (.5 month per cycle)") == 91.3
    assert (
        duration_dataset.frame_days("Arm A: 6 cycles (14 days per cycle); Arm B: 4 cycles (28 days per cycle)") == 112.0
    )
    assert duration_dataset.frame_days("Cycle 1 and 21 days") == 21.0
    assert duration_dataset.frame_days("Cycle 1 and 2.5 months (each cycle is 21 days)") == 76.1
    assert duration_dataset.frame_days("6 cycles, assessed 7 days each month") == 7.0
    assert duration_dataset.frame_days("Baseline to the 3rd menstrual cycle") is None
    assert duration_dataset.frame_days("B1MO protocol") is None
    assert duration_dataset.frame_days("min 5 patients") is None
    assert duration_dataset.frame_days("Day 0") == 0.0
    assert duration_dataset.frame_days("Up to 50 years") is None
    assert duration_dataset.frame_days(None) is None


def test_region_flags_cover_all_regions():
    con = duckdb.connect()
    _seed_db(con)
    con.execute(
        """
        INSERT INTO study_locations VALUES
        ('NCT5', 'China'),
        ('NCT5', 'Japan'),
        ('NCT5', 'Brazil'),
        ('NCT5', 'Australia'),
        ('NCT5', 'Israel'),
        ('NCT7', NULL)
        """
    )
    by_id = {r["nct_id"]: r for r in duration_dataset.fetch_rows(con)}
    nct5, nct7 = by_id["NCT5"], by_id["NCT7"]
    assert nct5["num_locations"] == 5 and nct5["num_countries"] == 5
    assert nct5["is_multicountry"] == 1
    assert nct5["subjects_per_location"] == 80.0 and nct5["locations_per_country"] == 1.0
    assert nct5["us_location_share"] == 0.0 and nct5["top_country_share"] == 0.2
    assert (
        nct5["has_china"] == 1
        and nct5["has_japan"] == 1
        and nct5["has_latam"] == 1
        and nct5["has_apac_other"] == 1
        and nct5["has_other_region"] == 1
        and nct5["has_us"] == 0
    )
    # Location row with NULL country: num_locations=1, num_countries=0, no division by zero
    assert nct7["num_locations"] == 1 and nct7["num_countries"] == 0
    assert nct7["has_no_locations"] == 0 and nct7["locations_per_country"] is None
    assert nct7["top_country_share"] is None and nct7["has_other_region"] == 0


def test_parse_eligibility():
    assert duration_dataset.parse_eligibility(None) == (0, 0)
    assert duration_dataset.parse_eligibility("   ") == (0, 0)
    text = (
        "Inclusion Criteria:\n"
        "- Age >= 18\n"
        "- PD-L1 positive by central lab\n"
        "Key Exclusion Criteria:\n"
        "- Uncontrolled hypertension\n"
    )
    assert duration_dataset.parse_eligibility(text) == (3, 1)
    assert duration_dataset.parse_eligibility("Adults aged 18-75\nNo prior surgery") == (2, 0)


def test_secondary_outcome_edge_cases():
    con = duckdb.connect()
    _seed_db(con)
    con.execute(
        """
        INSERT INTO study_outcomes VALUES
        -- NCT5: secondary shorter than primary -> excess is 0.0, all_max is primary
        ('NCT5', 'primary', 'Up to 2 years'),
        ('NCT5', 'secondary', 'Up to 6 months'),
        -- NCT7: has secondary outcome but time_frame unparseable -> excess is NULL, all_max is primary
        ('NCT7', 'primary', 'Up to 12 weeks'),
        ('NCT7', 'secondary', 'Through end of study'),
        -- NCT8: primary unparseable, secondary parseable -> excess is NULL, all_max is secondary
        ('NCT8', 'primary', 'At discharge'),
        ('NCT8', 'secondary', 'Up to 1 year')
        """
    )
    by_id = {r["nct_id"]: r for r in duration_dataset.fetch_rows(con)}
    nct5, nct7, nct8 = by_id["NCT5"], by_id["NCT7"], by_id["NCT8"]

    assert nct5["num_secondary_outcomes"] == 1 and nct5["has_secondary_outcomes"] == 1
    assert nct5["secondary_outcome_max_days"] == 182.6
    assert nct5["secondary_excess_days"] == 0.0
    assert nct5["all_outcome_max_days"] == 730.5

    assert nct7["num_secondary_outcomes"] == 1 and nct7["has_secondary_outcomes"] == 1
    assert nct7["secondary_outcome_max_days"] is None
    assert nct7["secondary_excess_days"] is None
    assert nct7["all_outcome_max_days"] == 84.0

    assert nct8["num_secondary_outcomes"] == 1 and nct8["has_secondary_outcomes"] == 1
    assert nct8["primary_outcome_max_days"] is None
    assert nct8["secondary_outcome_max_days"] == 365.2
    assert nct8["secondary_excess_days"] is None
    assert nct8["all_outcome_max_days"] == 365.2

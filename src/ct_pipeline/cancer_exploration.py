"""
Explore duration homogeneity across ICD-10-CM Chapter 2 (Neoplasms, C00-D49) cancer
subcategories for completed interventional cancer treatment trials.

Uses only DuckDB and the Python standard library.
"""

from __future__ import annotations

import csv
import json
import math
import random
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

import duckdb

from .duration_dataset import frame_days

TABLES = (
    "studies",
    "study_condition_codes",
    "study_locations",
    "study_outcomes",
)
PREFIX = "analysis/cancer_duration_exploration/"

# Standard clinical oncology groupings over ICD-10-CM Chapter 2 (C00-D49).
# Order in the SQL CASE below is mutually exclusive per code row.
CANCER_GROUP_SQL = """
CASE
    WHEN c.icd10_category BETWEEN 'C81' AND 'C96' OR c.icd10_category IN ('D46', 'D47')
        THEN 'Hematologic (Blood)'
    WHEN c.icd10_category = 'C50'
        THEN 'Breast'
    WHEN c.icd10_category BETWEEN 'C18' AND 'C21'
        THEN 'Colorectal'
    WHEN c.icd10_category BETWEEN 'C15' AND 'C17' OR c.icd10_category BETWEEN 'C22' AND 'C26'
        THEN 'Other GI / Hepatobiliary'
    WHEN c.icd10_category BETWEEN 'C30' AND 'C39' OR c.icd10_category = 'C45'
        THEN 'Lung & Thoracic'
    WHEN c.icd10_category BETWEEN 'C60' AND 'C68'
        THEN 'Genitourinary'
    WHEN c.icd10_category BETWEEN 'C51' AND 'C58'
        THEN 'Gynecologic'
    WHEN c.icd10_category BETWEEN 'C69' AND 'C72'
        THEN 'CNS / Brain'
    WHEN c.icd10_category BETWEEN 'C43' AND 'C44'
        THEN 'Melanoma & Skin'
    WHEN c.icd10_category BETWEEN 'C00' AND 'C14' OR c.code = 'C76.0'
        THEN 'Head & Neck'
    WHEN c.icd10_category BETWEEN 'C40' AND 'C41' OR c.icd10_category BETWEEN 'C46' AND 'C49'
        THEN 'Sarcoma / Bone & Soft Tissue'
    WHEN c.icd10_category BETWEEN 'C73' AND 'C75'
        THEN 'Endocrine / Thyroid'
    WHEN c.icd10_category BETWEEN 'D00' AND 'D49'
        THEN 'Benign / In Situ / Uncertain'
    ELSE 'Unspecified / Broad Neoplasm'
END
"""

UNSPECIFIED_GROUP = "Unspecified / Broad Neoplasm"
MULTI_CANCER_GROUP = "Multi-cancer / Pan-tumor"

COHORT_SQL = f"""
WITH ch2_codes AS (
    SELECT DISTINCT
        c.nct_id,
        c.icd10_category,
        {CANCER_GROUP_SQL} AS cancer_group
    FROM study_condition_codes c
    WHERE c.code_system = 'ICD10CM'
      AND c.icd10_chapter = 2
),
per_study AS (
    SELECT
        nct_id,
        list_sort(
            list_distinct(list(cancer_group) FILTER (WHERE cancer_group <> '{UNSPECIFIED_GROUP}'))
        ) AS spec_groups,
        list_sort(list_distinct(list(icd10_category) FILTER (WHERE icd10_category IS NOT NULL))) AS categories
    FROM ch2_codes
    GROUP BY nct_id
),
loc AS (
    SELECT nct_id, count(*)::INTEGER AS num_locations, count(DISTINCT country)::INTEGER AS num_countries
    FROM study_locations
    GROUP BY nct_id
)
SELECT
    s.nct_id,
    s.phase_group,
    s.start_end::INTEGER AS duration_days,
    year(s.start_date)::INTEGER AS start_year,
    s.enrollment_count,
    s.lead_sponsor_class,
    coalesce(loc.num_locations, 0)::INTEGER AS num_locations,
    coalesce(loc.num_countries, 0)::INTEGER AS num_countries,
    CASE
        WHEN len(g.spec_groups) = 1 THEN g.spec_groups[1]
        WHEN len(g.spec_groups) > 1 THEN '{MULTI_CANCER_GROUP}'
        ELSE '{UNSPECIFIED_GROUP}'
    END AS cancer_group,
    CASE
        WHEN len(g.spec_groups) = 1 AND g.spec_groups[1] = 'Hematologic (Blood)' THEN 'Hematologic (Blood)'
        WHEN len(g.spec_groups) = 1 AND g.spec_groups[1] = 'Benign / In Situ / Uncertain' THEN 'Benign / In Situ'
        WHEN len(g.spec_groups) = 1 THEN 'Solid Tumor (Single Site)'
        WHEN len(g.spec_groups) > 1 THEN '{MULTI_CANCER_GROUP}'
        ELSE '{UNSPECIFIED_GROUP}'
    END AS coarse_group,
    CASE
        WHEN len(g.categories) = 1 THEN g.categories[1]
        WHEN len(g.categories) > 1 THEN 'MULTI_CAT'
        ELSE 'BROAD_CH2'
    END AS primary_category
FROM studies s
JOIN per_study g USING (nct_id)
LEFT JOIN loc USING (nct_id)
WHERE s.overall_status = 'COMPLETED'
  AND s.study_type = 'INTERVENTIONAL'
  AND s.primary_purpose = 'TREATMENT'
  AND s.start_end > 0
  AND s.start_date_type = 'ACTUAL'
  AND s.completion_date_type = 'ACTUAL'
ORDER BY s.nct_id
"""


def classify_cancer_code(icd10_category: str | None, code: str | None = None) -> str:
    """Classify a single ICD-10-CM Chapter 2 category/code into a clinical cancer group."""
    cat = (icd10_category or "").strip().upper()
    raw = (code or "").strip().upper()
    if ("C81" <= cat <= "C96") or cat in ("D46", "D47"):
        return "Hematologic (Blood)"
    if cat == "C50":
        return "Breast"
    if "C18" <= cat <= "C21":
        return "Colorectal"
    if ("C15" <= cat <= "C17") or ("C22" <= cat <= "C26"):
        return "Other GI / Hepatobiliary"
    if ("C30" <= cat <= "C39") or cat == "C45":
        return "Lung & Thoracic"
    if "C60" <= cat <= "C68":
        return "Genitourinary"
    if "C51" <= cat <= "C58":
        return "Gynecologic"
    if "C69" <= cat <= "C72":
        return "CNS / Brain"
    if "C43" <= cat <= "C44":
        return "Melanoma & Skin"
    if ("C00" <= cat <= "C14") or raw == "C76.0":
        return "Head & Neck"
    if ("C40" <= cat <= "C41") or ("C46" <= cat <= "C49"):
        return "Sarcoma / Bone & Soft Tissue"
    if "C73" <= cat <= "C75":
        return "Endocrine / Thyroid"
    if "D00" <= cat <= "D49":
        return "Benign / In Situ / Uncertain"
    return UNSPECIFIED_GROUP


def _quantile(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return math.nan
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def summarize_durations(values: list[float]) -> dict[str, float | int]:
    """Compute distribution summary statistics for a non-empty list of durations in days."""
    n = len(values)
    if n == 0:
        return {"n": 0}
    s = sorted(float(v) for v in values)
    mean = sum(s) / n
    median = _quantile(s, 0.5)
    p25 = _quantile(s, 0.25)
    p75 = _quantile(s, 0.75)
    iqr = p75 - p25
    sd = math.sqrt(sum((x - mean) ** 2 for x in s) / (n - 1)) if n > 1 else 0.0
    cv = (sd / mean) if mean > 0 else 0.0
    return {
        "n": n,
        "mean": round(mean, 1),
        "median": round(median, 1),
        "sd": round(sd, 1),
        "p25": round(p25, 1),
        "p75": round(p75, 1),
        "iqr": round(iqr, 1),
        "cv": round(cv, 3),
    }


def _rank_values(values: list[float]) -> list[float]:
    """Average ranks (1-based) with tie handling for Kruskal-Wallis."""
    indexed = sorted(enumerate(values), key=lambda pair: pair[1])
    ranks = [0.0] * len(values)
    i = 0
    n = len(indexed)
    while i < n:
        j = i
        while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        for idx in range(i, j + 1):
            ranks[indexed[idx][0]] = avg_rank
        i = j + 1
    return ranks


def kruskal_wallis_h(groups: dict[str, list[float]]) -> tuple[float, int]:
    """Compute Kruskal-Wallis H statistic and degrees of freedom across non-empty groups."""
    non_empty = [vals for vals in groups.values() if vals]
    k = len(non_empty)
    if k < 2:
        return 0.0, 0
    all_vals = [v for vals in non_empty for v in vals]
    n = len(all_vals)
    ranks = _rank_values(all_vals)
    offset = 0
    rank_sum_sq = 0.0
    for vals in non_empty:
        m = len(vals)
        r_sum = sum(ranks[offset : offset + m])
        rank_sum_sq += (r_sum * r_sum) / m
        offset += m
    h = (12.0 / (n * (n + 1.0))) * rank_sum_sq - 3.0 * (n + 1.0)
    return max(0.0, h), k - 1


def evaluate_grouping(
    rows: list[dict],
    key_fn: Callable[[dict], str],
    *,
    k_folds: int = 5,
    seed: int = 42,
) -> dict[str, float | int]:
    """Measure homogeneity and out-of-sample predictive value of a categorical grouping."""
    n = len(rows)
    if n < 2:
        return {"n": n, "groups": 0}

    vals = [float(r["duration_days"]) for r in rows]
    log_vals = [math.log(v) for v in vals]
    grand = sum(vals) / n
    grand_log = sum(log_vals) / n
    ss_tot = sum((v - grand) ** 2 for v in vals)
    ss_tot_log = sum((v - grand_log) ** 2 for v in log_vals)

    groups: dict[str, list[float]] = defaultdict(list)
    log_groups: dict[str, list[float]] = defaultdict(list)
    for r, v, lv in zip(rows, vals, log_vals, strict=True):
        g = str(key_fn(r))
        groups[g].append(v)
        log_groups[g].append(lv)

    k = len(groups)
    ss_between = sum(len(g) * ((sum(g) / len(g) - grand) ** 2) for g in groups.values())
    ss_within = sum(sum((v - sum(g) / len(g)) ** 2 for v in g) for g in groups.values())
    ss_between_log = sum(len(g) * ((sum(g) / len(g) - grand_log) ** 2) for g in log_groups.values())

    eta2 = (ss_between / ss_tot) if ss_tot > 0 else 0.0
    eta2_log = (ss_between_log / ss_tot_log) if ss_tot_log > 0 else 0.0
    adj_r2 = (1.0 - (1.0 - eta2) * ((n - 1) / (n - k))) if n > k and k > 1 else 0.0
    f_stat = ((ss_between / (k - 1)) / (ss_within / (n - k))) if k > 1 and n > k and ss_within > 0 else 0.0
    kw_h, kw_df = kruskal_wallis_h(groups)

    overall_sd = math.sqrt(ss_tot / (n - 1))
    weighted_within_sd = math.sqrt(ss_within / (n - k)) if n > k else overall_sd

    # 5-fold cross-validated group-mean (RMSE / R^2) and group-median (MAE) predictors
    rng = random.Random(seed)
    idx = list(range(n))
    rng.shuffle(idx)
    folds = [idx[i::k_folds] for i in range(min(k_folds, n))]
    sq_base = sq_grp = abs_base = abs_grp = 0.0
    for fold in folds:
        test_set = set(fold)
        train = [rows[i] for i in range(n) if i not in test_set]
        test = [rows[i] for i in fold]
        tr_vals = [float(x["duration_days"]) for x in train]
        g_mean = sum(tr_vals) / len(tr_vals)
        g_med = _quantile(sorted(tr_vals), 0.5)

        by_k: dict[str, list[float]] = defaultdict(list)
        for x in train:
            by_k[str(key_fn(x))].append(float(x["duration_days"]))
        k_mean = {grp: sum(vs) / len(vs) for grp, vs in by_k.items()}
        k_med = {grp: _quantile(sorted(vs), 0.5) for grp, vs in by_k.items()}

        for x in test:
            y = float(x["duration_days"])
            key = str(key_fn(x))
            sq_base += (y - g_mean) ** 2
            abs_base += abs(y - g_med)
            sq_grp += (y - k_mean.get(key, g_mean)) ** 2
            abs_grp += abs(y - k_med.get(key, g_med))

    rmse_base = math.sqrt(sq_base / n)
    rmse_grp = math.sqrt(sq_grp / n)
    mae_base = abs_base / n
    mae_grp = abs_grp / n
    cv_r2 = (1.0 - sq_grp / sq_base) if sq_base > 0 else 0.0

    return {
        "n": n,
        "groups": k,
        "eta2": round(eta2, 4),
        "eta2_log": round(eta2_log, 4),
        "adj_r2": round(adj_r2, 4),
        "anova_f": round(f_stat, 2),
        "kruskal_wallis_h": round(kw_h, 2),
        "kruskal_wallis_df": kw_df,
        "overall_sd": round(overall_sd, 1),
        "within_sd": round(weighted_within_sd, 1),
        "cv_r2": round(cv_r2, 4),
        "cv_rmse_base": round(rmse_base, 1),
        "cv_rmse_group": round(rmse_grp, 1),
        "cv_mae_base": round(mae_base, 1),
        "cv_mae_group": round(mae_grp, 1),
    }


def _bucket_po(val: float | None) -> str:
    if val is None:
        return "missing"
    if val <= 180:
        return "<=6mo"
    if val <= 365:
        return "6-12mo"
    if val <= 730:
        return "1-2yr"
    if val <= 1460:
        return "2-4yr"
    return ">4yr"


def _bucket_enrollment(val: int | None) -> str:
    if val is None:
        return "missing"
    if val < 30:
        return "<30"
    if val < 100:
        return "30-99"
    if val < 300:
        return "100-299"
    return "300+"


def _bucket_locations(val: int | None) -> str:
    if not val or val <= 1:
        return "0-1"
    if val <= 10:
        return "2-10"
    if val <= 50:
        return "11-50"
    return "51+"


def fetch_cohort(con: duckdb.DuckDBPyConnection) -> list[dict]:
    """Load completed Chapter 2 cancer treatment trials plus parsed primary outcome time frame."""
    rows = con.execute(COHORT_SQL).fetchall()
    cols = [d[0] for d in con.description]
    cohort = [dict(zip(cols, r, strict=True)) for r in rows]
    if not cohort:
        return cohort

    po_rows = con.execute(
        """
        SELECT o.nct_id, o.time_frame
        FROM study_outcomes o
        WHERE lower(o.outcome_type) = 'primary'
        """
    ).fetchall()
    po_max: dict[str, float] = {}
    for nct_id, tf in po_rows:
        days = frame_days(tf)
        if days is not None:
            po_max[nct_id] = max(po_max.get(nct_id, 0.0), days)

    for row in cohort:
        row["primary_outcome_max_days"] = po_max.get(row["nct_id"])
    return cohort


def analyze_cohort(rows: list[dict]) -> dict:
    """Run overall, per-subcategory, and homogeneity/benchmark comparisons on a cohort."""
    overall = summarize_durations([r["duration_days"] for r in rows])

    by_group: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        by_group[r["cancer_group"]].append(r["duration_days"])
    subcategories = [
        {"cancer_group": grp, **summarize_durations(vals)}
        for grp, vals in sorted(by_group.items(), key=lambda item: -len(item[1]))
    ]

    benchmarks = {
        "cancer_group": evaluate_grouping(rows, lambda r: r["cancer_group"]),
        "coarse_group": evaluate_grouping(rows, lambda r: r["coarse_group"]),
        "primary_category": evaluate_grouping(rows, lambda r: r["primary_category"]),
        "phase_group": evaluate_grouping(rows, lambda r: r["phase_group"] or "NA"),
        "primary_outcome_bucket": evaluate_grouping(rows, lambda r: _bucket_po(r.get("primary_outcome_max_days"))),
        "enrollment_bucket": evaluate_grouping(rows, lambda r: _bucket_enrollment(r.get("enrollment_count"))),
        "locations_bucket": evaluate_grouping(rows, lambda r: _bucket_locations(r.get("num_locations"))),
        "lead_sponsor_class": evaluate_grouping(rows, lambda r: r.get("lead_sponsor_class") or "NA"),
        "start_year": evaluate_grouping(rows, lambda r: str(r.get("start_year") or "NA")),
    }

    spotlight_groups = ("Hematologic (Blood)", "Breast", "Colorectal")
    spotlight_rows = [r for r in rows if r["cancer_group"] in spotlight_groups]
    spotlight = {
        "groups": [
            {"cancer_group": g, **summarize_durations(by_group.get(g, []))} for g in spotlight_groups if by_group.get(g)
        ],
        "homogeneity": (
            evaluate_grouping(spotlight_rows, lambda r: r["cancer_group"]) if len(spotlight_rows) >= 2 else {}
        ),
    }

    return {
        "overall": overall,
        "subcategories": subcategories,
        "spotlight_blood_breast_colorectal": spotlight,
        "benchmarks": benchmarks,
    }


def render_markdown(results: dict) -> str:
    """Render a concise Markdown report of the exploration findings."""
    lines = [
        "# Cancer Treatment Trial Duration Exploration (ICD-10-CM Chapter 2)",
        "",
        f"Snapshot: `{results.get('run_id') or 'local'}` | Generated: `{results['generated_at']}`",
        "",
        "Population: completed interventional treatment trials (`overall_status = 'COMPLETED'`, "
        "`primary_purpose = 'TREATMENT'`, actual start and completion dates, `duration_days > 0`) "
        "coded to ICD-10-CM Chapter 2 (Neoplasms, C00–D49).",
        "",
    ]

    for key, title in (
        ("all_phases", "All Phases (Phase 1–3)"),
        ("phase3", "Phase 3 Only"),
        ("pre_2020_all_phases", "Sensitivity: Started 2016–2019 (All Phases)"),
    ):
        sec = results["cohorts"].get(key)
        if not sec or sec["overall"]["n"] == 0:
            continue
        ov = sec["overall"]
        lines.extend(
            [
                f"## {title} (n={ov['n']:,})",
                "",
                f"- Overall: mean **{ov['mean']:.1f}** days, median **{ov['median']:.1f}** days, "
                f"SD **{ov['sd']:.1f}** days, IQR **{ov['iqr']:.1f}** days (CV {ov['cv']:.3f}).",
                "",
                "| Cancer Subcategory | n | Mean (d) | Median (d) | SD (d) | IQR (d) | CV |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for row in sec["subcategories"]:
            lines.append(
                f"| {row['cancer_group']} | {row['n']:,} | {row['mean']:.1f} | {row['median']:.1f} | "
                f"{row['sd']:.1f} | {row['iqr']:.1f} | {row['cv']:.3f} |"
            )
        lines.extend(
            [
                "",
                "### Homogeneity & 5-Fold CV Benchmark",
                "",
                "| Grouping Feature | Groups | eta^2 | Log eta^2 | Adj R^2 "
                "| 5-Fold CV R^2 | CV RMSE (d) | CV MAE (d) |",
                "|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for feat, m in sec["benchmarks"].items():
            if not m or m.get("groups", 0) < 2:
                continue
            lines.append(
                f"| `{feat}` | {m['groups']} | {100 * m['eta2']:.2f}% | {100 * m['eta2_log']:.2f}% | "
                f"{100 * m['adj_r2']:.2f}% | {100 * m['cv_r2']:.2f}% | "
                f"{m['cv_rmse_group']:.1f} (base {m['cv_rmse_base']:.1f}) | "
                f"{m['cv_mae_group']:.1f} (base {m['cv_mae_base']:.1f}) |"
            )
        lines.append("")

    return "\n".join(lines)


def write_report(con: duckdb.DuckDBPyConnection, out_dir: Path, *, run_id: str | None = None) -> dict:
    """Run the full exploration and write summary.json, cancer_subcategories.csv, and report.md."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cohort = fetch_cohort(con)
    phase3 = [r for r in cohort if r["phase_group"] == "PHASE3"]
    pre2020 = [r for r in cohort if r["start_year"] is not None and r["start_year"] <= 2019]

    results = {
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cohorts": {
            "all_phases": analyze_cohort(cohort),
            "phase3": analyze_cohort(phase3),
            "pre_2020_all_phases": analyze_cohort(pre2020),
        },
    }

    (out_dir / "summary.json").write_text(json.dumps(results, indent=2) + "\n")
    (out_dir / "report.md").write_text(render_markdown(results) + "\n")

    with open(out_dir / "cancer_subcategories.csv", "w", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["cohort", "cancer_group", "n", "mean", "median", "sd", "p25", "p75", "iqr", "cv"],
        )
        writer.writeheader()
        for cohort_name, sec in results["cohorts"].items():
            for row in sec["subcategories"]:
                writer.writerow({"cohort": cohort_name, **row})

    return results

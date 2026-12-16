"""
Test whether secondary outcomes (presence/absence, count, max time frame, and excess
beyond primary outcome time frame) contribute to overall study duration (``duration_days``)
and the primary-to-final completion tail (``tail_days``) in completed Phase 3 treatment trials.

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
PREFIX = "analysis/secondary_outcomes_duration/"

COHORT_SQL = """
WITH loc AS (
    SELECT nct_id, count(*)::INTEGER AS num_locations, count(DISTINCT country)::INTEGER AS num_countries
    FROM study_locations
    GROUP BY nct_id
),
ch AS (
    SELECT nct_id, min(icd10_chapter)::INTEGER AS icd10_chapter
    FROM study_condition_codes
    WHERE code_system = 'ICD10CM' AND icd10_chapter IS NOT NULL
    GROUP BY nct_id
)
SELECT
    s.nct_id,
    s.start_end::DOUBLE AS duration_days,
    CASE
        WHEN s.primary_completion_date IS NOT NULL
         AND s.primary_completion_date_type = 'ACTUAL'
         AND s.completion_date >= s.primary_completion_date
        THEN date_diff('day', s.primary_completion_date, s.completion_date)::DOUBLE
    END AS tail_days,
    year(s.start_date)::INTEGER AS start_year,
    coalesce(s.enrollment_count, 0)::DOUBLE AS enrollment_count,
    coalesce(s.lead_sponsor_class, 'OTHER') AS lead_sponsor_class,
    coalesce(loc.num_locations, 0)::DOUBLE AS num_locations,
    coalesce(loc.num_countries, 0)::DOUBLE AS num_countries,
    coalesce(ch.icd10_chapter, 0)::INTEGER AS icd10_chapter
FROM studies s
LEFT JOIN loc USING (nct_id)
LEFT JOIN ch USING (nct_id)
WHERE s.overall_status = 'COMPLETED'
  AND s.study_type = 'INTERVENTIONAL'
  AND s.primary_purpose = 'TREATMENT'
  AND s.phase_group = 'PHASE3'
  AND s.start_end > 0
  AND s.start_date_type = 'ACTUAL'
  AND s.completion_date_type = 'ACTUAL'
ORDER BY s.nct_id
"""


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


def summarize(values: list[float]) -> dict[str, float | int]:
    """Compute distribution summary statistics for a list of numeric values."""
    n = len(values)
    if n == 0:
        return {"n": 0}
    s = sorted(float(v) for v in values)
    mean = sum(s) / n
    median = _quantile(s, 0.5)
    p25 = _quantile(s, 0.25)
    p75 = _quantile(s, 0.75)
    sd = math.sqrt(sum((x - mean) ** 2 for x in s) / (n - 1)) if n > 1 else 0.0
    return {
        "n": n,
        "mean": round(mean, 1),
        "median": round(median, 1),
        "sd": round(sd, 1),
        "p25": round(p25, 1),
        "p75": round(p75, 1),
        "iqr": round(p75 - p25, 1),
    }


def _invert_matrix(mat: list[list[float]]) -> list[list[float]]:
    """Invert a small square matrix via Gauss-Jordan elimination with partial pivoting."""
    p = len(mat)
    aug = [row[:] + [1.0 if i == j else 0.0 for j in range(p)] for i, row in enumerate(mat)]
    for col in range(p):
        pivot = max(range(col, p), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-12:
            raise ValueError("Singular matrix in OLS fit")
        aug[col], aug[pivot] = aug[pivot], aug[col]
        diag = aug[col][col]
        aug[col] = [v / diag for v in aug[col]]
        for r in range(p):
            if r != col and aug[r][col] != 0.0:
                factor = aug[r][col]
                aug[r] = [aug[r][c] - factor * aug[col][c] for c in range(2 * p)]
    return [row[p:] for row in aug]


def fit_ols(x_rows: list[list[float]], y: list[float], ridge: float = 1e-8) -> tuple[list[float], list[float]]:
    """Fit OLS (with tiny ridge stabilization on non-intercept terms) and return (beta, se)."""
    n = len(y)
    p = len(x_rows[0])
    xtx = [[0.0] * p for _ in range(p)]
    xty = [0.0] * p
    for row, yi in zip(x_rows, y, strict=True):
        for i in range(p):
            ri = row[i]
            xty[i] += ri * yi
            for j in range(i, p):
                xtx[i][j] += ri * row[j]
    for i in range(p):
        for j in range(i):
            xtx[i][j] = xtx[j][i]
        if i > 0:
            xtx[i][i] += ridge
    inv = _invert_matrix(xtx)
    beta = [sum(inv[i][j] * xty[j] for j in range(p)) for i in range(p)]
    rss = sum(
        (yi - sum(b * xi for b, xi in zip(beta, row, strict=True))) ** 2 for row, yi in zip(x_rows, y, strict=True)
    )
    s2 = rss / max(1, n - p)
    se = [math.sqrt(max(0.0, s2 * inv[i][i])) for i in range(p)]
    return beta, se


def cv_ols(
    rows: list[dict],
    feat_fn: Callable[[dict], list[float]],
    target: str,
    *,
    k_folds: int = 5,
    seed: int = 42,
) -> dict[str, float | int]:
    """Evaluate an OLS specification via k-fold cross-validation."""
    valid = [r for r in rows if r.get(target) is not None]
    n = len(valid)
    if n < 10:
        return {"n": n}
    x_all = [[1.0] + feat_fn(r) for r in valid]
    y_all = [float(r[target]) for r in valid]

    rng = random.Random(seed)
    idx = list(range(n))
    rng.shuffle(idx)
    folds = [idx[i::k_folds] for i in range(min(k_folds, n))]
    preds = [0.0] * n
    for fold in folds:
        test_set = set(fold)
        x_tr = [x_all[i] for i in range(n) if i not in test_set]
        y_tr = [y_all[i] for i in range(n) if i not in test_set]
        beta, _ = fit_ols(x_tr, y_tr)
        for i in fold:
            preds[i] = sum(b * xi for b, xi in zip(beta, x_all[i], strict=True))

    y_mean = sum(y_all) / n
    ss_tot = sum((yi - y_mean) ** 2 for yi in y_all)
    ss_res = sum((yi - pi) ** 2 for yi, pi in zip(y_all, preds, strict=True))
    cv_r2 = (1.0 - ss_res / ss_tot) if ss_tot > 0 else 0.0
    rmse = math.sqrt(ss_res / n)
    mae = sum(abs(yi - pi) for yi, pi in zip(y_all, preds, strict=True)) / n
    return {
        "n": n,
        "cv_r2": round(cv_r2, 4),
        "cv_rmse": round(rmse, 1),
        "cv_mae": round(mae, 1),
    }


def _count_bucket(n_sec: int) -> str:
    if n_sec == 0:
        return "0 secondary"
    if n_sec <= 2:
        return "1-2 secondary"
    if n_sec <= 5:
        return "3-5 secondary"
    if n_sec <= 10:
        return "6-10 secondary"
    if n_sec <= 20:
        return "11-20 secondary"
    return "21+ secondary"


def _excess_bucket(row: dict) -> str:
    if not row["has_secondary"]:
        return "No secondary outcome"
    p_max = row["primary_outcome_max_days"]
    s_max = row["secondary_outcome_max_days"]
    if p_max is None or s_max is None:
        return "Unparsed primary or secondary"
    excess = s_max - p_max
    if excess <= 1.0:
        return "Secondary <= Primary"
    if excess <= 180.0:
        return "Secondary > Primary by <=6mo"
    if excess <= 365.0:
        return "Secondary > Primary by 6-12mo"
    if excess <= 730.0:
        return "Secondary > Primary by 1-2yr"
    return "Secondary > Primary by >2yr"


def _sec_max_bucket(row: dict) -> str:
    if not row["has_secondary"]:
        return "No secondary outcome"
    s_max = row["secondary_outcome_max_days"]
    if s_max is None:
        return "Unparsed secondary"
    if s_max <= 90.0:
        return "<=3mo"
    if s_max <= 180.0:
        return "3-6mo"
    if s_max <= 365.0:
        return "6-12mo"
    if s_max <= 730.0:
        return "1-2yr"
    if s_max <= 1460.0:
        return "2-4yr"
    return ">4yr"


def fetch_cohort(con: duckdb.DuckDBPyConnection) -> list[dict]:
    """Load completed Phase 3 treatment trials with parsed primary and secondary outcome features."""
    rows = con.execute(COHORT_SQL).fetchall()
    cols = [d[0] for d in con.description]
    cohort = {r[0]: dict(zip(cols, r, strict=True)) for r in rows}
    if not cohort:
        return []

    o_rows = con.execute(
        """
        SELECT o.nct_id, lower(o.outcome_type) AS otype, o.time_frame
        FROM study_outcomes o
        WHERE lower(o.outcome_type) IN ('primary', 'secondary')
        """
    ).fetchall()

    p_cnt: dict[str, int] = defaultdict(int)
    s_cnt: dict[str, int] = defaultdict(int)
    p_max: dict[str, float] = {}
    s_max: dict[str, float] = {}
    for nct_id, otype, tf in o_rows:
        if nct_id not in cohort:
            continue
        days = frame_days(tf)
        if otype == "primary":
            p_cnt[nct_id] += 1
            if days is not None:
                p_max[nct_id] = max(p_max.get(nct_id, 0.0), days)
        else:
            s_cnt[nct_id] += 1
            if days is not None:
                s_max[nct_id] = max(s_max.get(nct_id, 0.0), days)

    out = []
    for nct_id, r in cohort.items():
        pm = p_max.get(nct_id)
        sm = s_max.get(nct_id)
        has_sec = 1 if s_cnt[nct_id] > 0 else 0
        r["num_primary_outcomes"] = p_cnt[nct_id]
        r["num_secondary_outcomes"] = s_cnt[nct_id]
        r["has_secondary"] = has_sec
        r["primary_outcome_max_days"] = pm
        r["secondary_outcome_max_days"] = sm
        if pm is not None:
            r["sec_excess_days"] = max(0.0, (sm or 0.0) - pm) if sm is not None else 0.0
            r["all_outcome_max_days"] = max(pm, sm or 0.0)
        else:
            r["sec_excess_days"] = None
            r["all_outcome_max_days"] = sm
        out.append(r)
    return out


def _group_table(rows: list[dict], key_fn: Callable[[dict], str], order: list[str]) -> list[dict]:
    by_k: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_k[key_fn(r)].append(r)
    table = []
    for label in order:
        items = by_k.get(label, [])
        if not items:
            continue
        dur = summarize([x["duration_days"] for x in items])
        tails = [x["tail_days"] for x in items if x["tail_days"] is not None]
        tail = summarize(tails)
        pct_tail_pos = round(100.0 * sum(1 for t in tails if t > 0) / len(tails), 1) if tails else 0.0
        table.append(
            {
                "group": label,
                "n": dur["n"],
                "dur_mean": dur["mean"],
                "dur_median": dur["median"],
                "dur_iqr": dur["iqr"],
                "dur_sd": dur["sd"],
                "tail_mean": tail.get("mean"),
                "tail_median": tail.get("median"),
                "pct_tail_pos": pct_tail_pos,
            }
        )
    return table


def _base_feats(r: dict) -> list[float]:
    pm = float(r["primary_outcome_max_days"])
    return [
        math.log1p(pm),
        min(pm, 3650.0),
        math.log1p(float(r["enrollment_count"])),
        math.log1p(float(r["num_locations"])),
        math.log1p(float(r["num_countries"])),
        1.0 if r["lead_sponsor_class"] == "INDUSTRY" else 0.0,
        1.0 if r["icd10_chapter"] == 2 else 0.0,
        float((r["start_year"] or 2016) - 2016),
    ]


def _sec_feats(r: dict) -> list[float]:
    ex = float(r["sec_excess_days"] or 0.0)
    am = float(r["all_outcome_max_days"] or 0.0)
    return [
        float(r["has_secondary"]),
        math.log1p(float(r["num_secondary_outcomes"])),
        math.log1p(ex),
        min(ex, 3650.0),
        math.log1p(am),
    ]


def _interp_feats(r: dict) -> list[float]:
    return [
        min(float(r["primary_outcome_max_days"]), 3650.0),
        min(float(r["sec_excess_days"] or 0.0), 3650.0),
        float(r["has_secondary"]),
        math.log1p(float(r["num_secondary_outcomes"])),
        math.log1p(float(r["enrollment_count"])),
        math.log1p(float(r["num_locations"])),
        1.0 if r["lead_sponsor_class"] == "INDUSTRY" else 0.0,
        1.0 if r["icd10_chapter"] == 2 else 0.0,
        float((r["start_year"] or 2016) - 2016),
    ]


_INTERP_NAMES = [
    "intercept",
    "primary_max_days",
    "sec_excess_days",
    "has_secondary",
    "log1p_num_secondary",
    "log1p_enrollment",
    "log1p_locations",
    "is_industry",
    "is_cancer_ch2",
    "start_year_offset",
]


def analyze_cohort(rows: list[dict]) -> dict:
    """Run stratified breakdowns, 5-fold CV model comparisons, and linear effect estimates."""
    overall_dur = summarize([r["duration_days"] for r in rows])
    overall_tail = summarize([r["tail_days"] for r in rows if r["tail_days"] is not None])

    by_presence = _group_table(
        rows,
        lambda r: "Has secondary (>=1)" if r["has_secondary"] else "No secondary (0)",
        ["No secondary (0)", "Has secondary (>=1)"],
    )
    by_count = _group_table(
        rows,
        lambda r: _count_bucket(r["num_secondary_outcomes"]),
        ["0 secondary", "1-2 secondary", "3-5 secondary", "6-10 secondary", "11-20 secondary", "21+ secondary"],
    )
    by_excess = _group_table(
        rows,
        _excess_bucket,
        [
            "No secondary outcome",
            "Secondary <= Primary",
            "Secondary > Primary by <=6mo",
            "Secondary > Primary by 6-12mo",
            "Secondary > Primary by 1-2yr",
            "Secondary > Primary by >2yr",
            "Unparsed primary or secondary",
        ],
    )
    by_sec_max = _group_table(
        rows,
        _sec_max_bucket,
        ["No secondary outcome", "<=3mo", "3-6mo", "6-12mo", "1-2yr", "2-4yr", ">4yr", "Unparsed secondary"],
    )

    complete = [r for r in rows if r["primary_outcome_max_days"] is not None]
    specs = [
        (
            "primary_only",
            lambda r: [math.log1p(r["primary_outcome_max_days"]), min(r["primary_outcome_max_days"], 3650.0)],
        ),
        ("secondary_only", _sec_feats),
        (
            "primary_plus_secondary",
            lambda r: (
                [math.log1p(r["primary_outcome_max_days"]), min(r["primary_outcome_max_days"], 3650.0)] + _sec_feats(r)
            ),
        ),
        ("covariates_no_secondary", _base_feats),
        ("covariates_plus_secondary", lambda r: _base_feats(r) + _sec_feats(r)),
    ]
    cv_models = {
        name: {
            "duration_days": cv_ols(complete, fn, "duration_days"),
            "tail_days": cv_ols(complete, fn, "tail_days"),
        }
        for name, fn in specs
    }

    coefficients: dict[str, list[dict]] = {}
    if len(complete) >= 20:
        for target in ("duration_days", "tail_days"):
            valid = [r for r in complete if r.get(target) is not None]
            if len(valid) < 20:
                continue
            x_mat = [[1.0] + _interp_feats(r) for r in valid]
            y_vec = [float(r[target]) for r in valid]
            beta, se = fit_ols(x_mat, y_vec)
            coefficients[target] = [
                {
                    "feature": nm,
                    "coef": round(b, 3),
                    "se": round(e, 3),
                    "t_stat": round(b / e, 2) if e > 0 else 0.0,
                }
                for nm, b, e in zip(_INTERP_NAMES, beta, se, strict=True)
            ]

    return {
        "n": len(rows),
        "n_complete_primary": len(complete),
        "overall_duration": overall_dur,
        "overall_tail": overall_tail,
        "by_presence": by_presence,
        "by_count": by_count,
        "by_excess": by_excess,
        "by_sec_max": by_sec_max,
        "cv_models": cv_models,
        "coefficients": coefficients,
    }


def render_markdown(results: dict) -> str:
    """Render a concise Markdown report of the secondary-outcome hypothesis test."""
    lines = [
        "# Secondary Outcomes & Study Duration (Completed Phase 3 Treatment Trials)",
        "",
        f"Snapshot: `{results.get('run_id') or 'local'}` | Generated: `{results['generated_at']}`",
        "",
        "Population: completed interventional Phase 3 treatment trials (`overall_status = 'COMPLETED'`, "
        "`phase_group = 'PHASE3'`, `primary_purpose = 'TREATMENT'`, actual start and completion dates, "
        "`duration_days > 0`). `tail_days = completion_date - primary_completion_date`.",
        "",
    ]

    for key, title in (
        ("all_2016_plus", "All Completed Phase 3 Treatment Trials (2016+)"),
        ("pre_2020_sensitivity", "Sensitivity: Started 2016–2019 (Less Right-Truncation)"),
    ):
        sec = results["cohorts"].get(key)
        if not sec or sec["n"] == 0:
            continue
        ov = sec["overall_duration"]
        ot = sec["overall_tail"]
        lines.extend(
            [
                f"## {title} (n={sec['n']:,})",
                "",
                f"- Overall `duration_days`: mean **{ov['mean']:.1f}d**, median **{ov['median']:.1f}d**, "
                f"SD **{ov['sd']:.1f}d**, IQR **{ov['iqr']:.1f}d**.",
                f"- Overall `tail_days`: mean **{ot.get('mean', 0):.1f}d**, median **{ot.get('median', 0):.1f}d**.",
                "",
                "### Secondary Time Frame vs. Primary Time Frame",
                "",
                "| Bucket | n | Dur Mean (d) | Dur Median (d) | Tail Mean (d) | Tail Median (d) | Tail > 0 |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for row in sec["by_excess"]:
            lines.append(
                f"| {row['group']} | {row['n']:,} | {row['dur_mean']:.1f} | {row['dur_median']:.1f} | "
                f"{row['tail_mean']:.1f} | {row['tail_median']:.1f} | {row['pct_tail_pos']:.1f}% |"
            )

        lines.extend(
            [
                "",
                "### 5-Fold Cross-Validated OLS Comparison",
                "",
                "| Model | Dur CV R^2 | Dur RMSE (d) | Dur MAE (d) | Tail CV R^2 | Tail RMSE (d) |",
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        for mname, res in sec["cv_models"].items():
            d = res["duration_days"]
            t = res["tail_days"]
            if "cv_r2" not in d:
                continue
            lines.append(
                f"| `{mname}` | {100 * d['cv_r2']:.2f}% | {d['cv_rmse']:.1f} | {d['cv_mae']:.1f} | "
                f"{100 * t.get('cv_r2', 0):.2f}% | {t.get('cv_rmse', 0):.1f} |"
            )
        lines.append("")

    return "\n".join(lines)


def write_report(con: duckdb.DuckDBPyConnection, out_dir: Path, *, run_id: str | None = None) -> dict:
    """Run the full analysis and write summary.json, breakdown CSV, and report.md."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cohort = fetch_cohort(con)
    pre2020 = [r for r in cohort if r["start_year"] is not None and r["start_year"] <= 2019]

    results = {
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cohorts": {
            "all_2016_plus": analyze_cohort(cohort),
            "pre_2020_sensitivity": analyze_cohort(pre2020),
        },
    }

    (out_dir / "summary.json").write_text(json.dumps(results, indent=2) + "\n")
    (out_dir / "report.md").write_text(render_markdown(results) + "\n")

    with open(out_dir / "secondary_breakdown.csv", "w", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "cohort",
                "dimension",
                "group",
                "n",
                "dur_mean",
                "dur_median",
                "dur_iqr",
                "dur_sd",
                "tail_mean",
                "tail_median",
                "pct_tail_pos",
            ],
        )
        writer.writeheader()
        for cname, sec in results["cohorts"].items():
            for dim in ("by_presence", "by_count", "by_excess", "by_sec_max"):
                for row in sec[dim]:
                    writer.writerow({"cohort": cname, "dimension": dim, **row})

    return results

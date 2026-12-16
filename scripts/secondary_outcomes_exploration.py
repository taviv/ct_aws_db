#!/usr/bin/env python3
"""
Test whether secondary outcomes (presence/absence, count, and time frames) contribute
to overall study duration in completed Phase 3 treatment trials:

  make secondary-outcomes-exploration
  python scripts/secondary_outcomes_exploration.py --data ~/local/data --out secondary_outcomes_report

Reads the current curated snapshot (read-only by default) and writes:
  - <out>/report.md
  - <out>/secondary_breakdown.csv
  - <out>/summary.json

Pass --upload to also copy those files to analysis/secondary_outcomes_duration/ in the data store.
"""

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ct_pipeline import secondary_outcomes_exploration as exp  # noqa: E402
from ct_pipeline.build import attach_snapshot  # noqa: E402
from ct_pipeline.config import CURRENT_KEY  # noqa: E402
from ct_pipeline.db import connect  # noqa: E402
from ct_pipeline.storage import S3Store, open_store  # noqa: E402


def stack_output(stack: str, key: str) -> str:
    import boto3

    outputs = boto3.client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]["Outputs"]
    return next(o["OutputValue"] for o in outputs if o["OutputKey"] == key)


def open_data(args):
    if args.data:
        return open_store(args.data)
    return S3Store(stack_output(args.stack, "DataBucketName"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stack", default="ct-pipeline", help="CloudFormation stack name (ignored when --data is set)")
    ap.add_argument("--data", help="local data directory or s3:// URI instead of the stack's data bucket")
    ap.add_argument("--out", default="secondary_outcomes_report", help="output directory")
    ap.add_argument(
        "--upload",
        action="store_true",
        help=f"also upload outputs to {exp.PREFIX} in the data store",
    )
    args = ap.parse_args()

    store = open_data(args)
    current = store.get_json(CURRENT_KEY)
    if current is None:
        sys.exit("No published snapshot yet (curated/CURRENT.json)")

    out_dir = Path(args.out)
    with tempfile.TemporaryDirectory(prefix="ct-secondary-outcomes-") as tmp:
        work = Path(tmp)
        present = [t for t in exp.TABLES if t in current["tables"]]
        for table in present:
            store.download(current["tables"][table], work / "snapshot" / table / "data.parquet")
        con = connect(work)
        try:
            attach_snapshot(con, work / "snapshot", present)
            if "study_condition_codes" not in present:
                con.execute(
                    "CREATE TEMP TABLE study_condition_codes ("
                    "nct_id VARCHAR, code_system VARCHAR, icd10_chapter INTEGER)"
                )
            results = exp.write_report(con, out_dir, run_id=current["run_id"])
        finally:
            con.close()

    if args.upload:
        for name, ctype in (
            ("report.md", "text/markdown"),
            ("secondary_breakdown.csv", "text/csv"),
            ("summary.json", "application/json"),
        ):
            store.put_bytes(exp.PREFIX + name, (out_dir / name).read_bytes(), ctype)

    sec = results["cohorts"]["all_2016_plus"]
    cv = sec["cv_models"]
    print(f"Snapshot {current['run_id']}: {sec['n']:,} completed Phase 3 treatment trials")
    if "cv_r2" in cv["covariates_no_secondary"]["duration_days"]:
        b = cv["covariates_no_secondary"]["duration_days"]
        f = cv["covariates_plus_secondary"]["duration_days"]
        print(
            f"  duration_days 5-fold CV R^2: {100 * b['cv_r2']:.2f}% -> {100 * f['cv_r2']:.2f}% "
            f"(RMSE {b['cv_rmse']:.1f}d -> {f['cv_rmse']:.1f}d)"
        )
    print(f"  wrote {out_dir / 'report.md'}, {out_dir / 'secondary_breakdown.csv'}, {out_dir / 'summary.json'}")
    if args.upload:
        print(f"  uploaded to {store.location(exp.PREFIX)}")


if __name__ == "__main__":
    main()

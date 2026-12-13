#!/usr/bin/env python3
"""
Extract a Phase 3 clinical trials dataset for predicting duration in days (``duration_days``):

  make phase3-duration-dataset
  python scripts/extract_phase3_duration_dataset.py --data ./local/data --out phase3_duration_dataset

Reads the current curated snapshot (read-only by default) and writes:
  - <out>/phase3_duration.csv
  - <out>/phase3_duration.parquet
  - <out>/summary.json

Pass --upload to also copy those files to analysis/phase3_duration/ in the data store.
"""

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ct_pipeline import duration_dataset  # noqa: E402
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
    ap.add_argument(
        "--phase",
        default=",".join(duration_dataset.DEFAULT_PHASES),
        help="comma-separated phase_group values (default: PHASE3; e.g. PHASE3,PHASE2/PHASE3)",
    )
    ap.add_argument(
        "--status",
        help="optional comma-separated overall_status values to keep (default: all statuses)",
    )
    ap.add_argument("--coded-only", action="store_true", help="drop trials without an ICD-10-CM chapter")
    ap.add_argument(
        "--actual-dates-only",
        action="store_true",
        help="keep only trials with positive duration and non-ESTIMATED start/completion dates",
    )
    ap.add_argument("--out", default="phase3_duration_dataset", help="output directory")
    ap.add_argument(
        "--audit-outcomes",
        action="store_true",
        help="write <out>/outcome_audit.csv (suspicious / unparsed / random samples) to hand-check time_frame parsing",
    )
    ap.add_argument(
        "--audit-sample",
        type=int,
        default=30,
        help="rows per bucket for --audit-outcomes (default: 30)",
    )
    ap.add_argument(
        "--upload",
        action="store_true",
        help=f"also upload outputs to {duration_dataset.PREFIX} in the data store",
    )
    args = ap.parse_args()
    phases = duration_dataset.normalize_phases(args.phase)
    statuses = duration_dataset.normalize_statuses(args.status)

    store = open_data(args)
    current = store.get_json(CURRENT_KEY)
    if current is None:
        sys.exit("No published snapshot yet (curated/CURRENT.json)")

    has_codes = "study_condition_codes" in current["tables"]
    if not has_codes and args.coded_only:
        sys.exit("The snapshot has no study_condition_codes yet: run `make reference` first")

    out_dir = Path(args.out)
    with tempfile.TemporaryDirectory(prefix="ct-phase3-duration-") as tmp:
        work = Path(tmp)
        present = [t for t in duration_dataset.TABLES if t in current["tables"]]
        for table in present:
            store.download(current["tables"][table], work / "snapshot" / table / "data.parquet")
        con = connect(work)
        try:
            attach_snapshot(con, work / "snapshot", present)
            if not has_codes:
                print(
                    "Note: snapshot has no study_condition_codes yet; exporting without ICD-10-CM chapters.",
                    file=sys.stderr,
                )
                con.execute(
                    "CREATE TEMP TABLE study_condition_codes ("
                    "nct_id VARCHAR, code_system VARCHAR, code VARCHAR, icd10_chapter INTEGER, match_type VARCHAR)"
                )
            summary = duration_dataset.write_dataset(
                con,
                out_dir,
                phases=phases,
                statuses=statuses,
                coded_only=args.coded_only,
                actual_dates_only=args.actual_dates_only,
                run_id=current["run_id"],
            )
            audit_counts = (
                duration_dataset.write_outcome_audit(
                    con,
                    out_dir / "outcome_audit.csv",
                    per_bucket=args.audit_sample,
                )
                if args.audit_outcomes
                else None
            )
        finally:
            con.close()

    if args.upload:
        for name, ctype in (
            ("phase3_duration.csv", "text/csv"),
            ("phase3_duration.parquet", "application/octet-stream"),
            ("summary.json", "application/json"),
        ):
            key = duration_dataset.PREFIX + name
            store.put_bytes(key, (out_dir / name).read_bytes(), ctype)

    rows = summary["rows"]
    coded = summary["coded_rows"]
    pct = (100.0 * coded / rows) if rows else 0.0
    parsed_outcomes = rows - summary["missing"]["primary_outcome_max_days"]
    outcome_pct = (100.0 * parsed_outcomes / rows) if rows else 0.0
    print(f"Snapshot {current['run_id']}: {rows:,} {', '.join(summary['phases'])} trials")
    print(f"  ICD-10-CM coded: {coded:,} ({pct:.1f}%), multi-chapter: {summary['multi_chapter_rows']:,}")
    print(f"  primary_outcome_max_days parsed: {parsed_outcomes:,} ({outcome_pct:.1f}%)")
    if summary["duration_days"]:
        d = summary["duration_days"]
        print(
            f"  duration_days ({summary['rows_with_duration']:,} non-null): "
            f"median {d['median']:.0f} (IQR {d['p25']:.0f}–{d['p75']:.0f}, max {d['max']:,})"
        )
    print(
        f"  wrote {out_dir / 'phase3_duration.csv'}, {out_dir / 'phase3_duration.parquet'}, {out_dir / 'summary.json'}"
    )
    if audit_counts is not None:
        print(
            f"  wrote {out_dir / 'outcome_audit.csv'} "
            f"(suspicious: {audit_counts['suspicious']}, unparsed: {audit_counts['unparsed']}, "
            f"random: {audit_counts['random']})"
        )
    if args.upload:
        print(f"  uploaded to {store.location(duration_dataset.PREFIX)}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Explore completed cancer treatment trial durations (ICD-10-CM Chapter 2: Neoplasms)
and test whether breaking Chapter 2 into cancer subcategories yields more homogeneous
subgroups for duration prediction:

  make cancer-duration-exploration
  python scripts/cancer_duration_exploration.py --data ~/local/data --out cancer_duration_report

Reads the current curated snapshot (read-only by default) and writes:
  - <out>/report.md
  - <out>/cancer_subcategories.csv
  - <out>/summary.json

Pass --upload to also copy those files to analysis/cancer_duration_exploration/ in the data store.
"""

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ct_pipeline import cancer_exploration  # noqa: E402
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
    ap.add_argument("--out", default="cancer_duration_report", help="output directory")
    ap.add_argument(
        "--upload",
        action="store_true",
        help=f"also upload outputs to {cancer_exploration.PREFIX} in the data store",
    )
    args = ap.parse_args()

    store = open_data(args)
    current = store.get_json(CURRENT_KEY)
    if current is None:
        sys.exit("No published snapshot yet (curated/CURRENT.json)")
    if "study_condition_codes" not in current["tables"]:
        sys.exit("The snapshot has no study_condition_codes yet: run `make reference` first")

    out_dir = Path(args.out)
    with tempfile.TemporaryDirectory(prefix="ct-cancer-exploration-") as tmp:
        work = Path(tmp)
        present = [t for t in cancer_exploration.TABLES if t in current["tables"]]
        for table in present:
            store.download(current["tables"][table], work / "snapshot" / table / "data.parquet")
        con = connect(work)
        try:
            attach_snapshot(con, work / "snapshot", present)
            results = cancer_exploration.write_report(con, out_dir, run_id=current["run_id"])
        finally:
            con.close()

    if args.upload:
        for name, ctype in (
            ("report.md", "text/markdown"),
            ("cancer_subcategories.csv", "text/csv"),
            ("summary.json", "application/json"),
        ):
            key = cancer_exploration.PREFIX + name
            store.put_bytes(key, (out_dir / name).read_bytes(), ctype)

    all_sec = results["cohorts"]["all_phases"]
    p3_sec = results["cohorts"]["phase3"]
    ov_all = all_sec["overall"]
    ov_p3 = p3_sec["overall"]
    print(f"Snapshot {current['run_id']}: completed ICD-10 Chapter 2 cancer treatment trials")
    if ov_all["n"]:
        bm = all_sec["benchmarks"]["cancer_group"]
        print(
            f"  All phases (n={ov_all['n']:,}): mean {ov_all['mean']:.1f}d, median {ov_all['median']:.1f}d, "
            f"SD {ov_all['sd']:.1f}d, IQR {ov_all['iqr']:.1f}d | "
            f"cancer_group eta^2={100 * bm['eta2']:.2f}%, 5-fold CV R^2={100 * bm['cv_r2']:.2f}%"
        )
    if ov_p3["n"]:
        bm3 = p3_sec["benchmarks"]["cancer_group"]
        print(
            f"  Phase 3    (n={ov_p3['n']:,}): mean {ov_p3['mean']:.1f}d, median {ov_p3['median']:.1f}d, "
            f"SD {ov_p3['sd']:.1f}d, IQR {ov_p3['iqr']:.1f}d | "
            f"cancer_group eta^2={100 * bm3['eta2']:.2f}%, 5-fold CV R^2={100 * bm3['cv_r2']:.2f}%"
        )
    print(f"  wrote {out_dir / 'report.md'}, {out_dir / 'cancer_subcategories.csv'}, {out_dir / 'summary.json'}")
    if args.upload:
        print(f"  uploaded to {store.location(cancer_exploration.PREFIX)}")


if __name__ == "__main__":
    main()

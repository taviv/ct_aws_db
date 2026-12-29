#!/usr/bin/env python3
"""
Phase 3 regulatory & publication linking pipeline CLI (CloudShell or local).

  make registry-run MODEL=us.amazon.nova-lite-v1:0 [ARGS="--dry-run"]
  make registry-run MODEL=us.amazon.nova-lite-v1:0 ARGS="--limit 200"
  make registry-cloud MODEL=us.amazon.nova-lite-v1:0 [ARGS="--limit 500"]
  make registry-status
  make registry-publish

By default targets all Phase 3 studies (`PHASE3,PHASE2/PHASE3`), running deterministic linking ($0)
on every study and Bedrock verification on completed studies with a matched drug product or registry
candidate (pass `--include-all` to run Bedrock on ongoing/zero-candidate studies too).
"""

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ct_pipeline import registry_agent as agent  # noqa: E402
from ct_pipeline import registry_pipeline as rp  # noqa: E402
from ct_pipeline.build import recode_snapshot  # noqa: E402
from ct_pipeline.config import Settings  # noqa: E402
from ct_pipeline.storage import LocalStore, S3Store  # noqa: E402


def stack_outputs(stack: str) -> dict:
    import boto3

    desc = boto3.client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in desc.get("Outputs", [])}


def open_data(args):
    if args.data:
        return LocalStore(args.data)
    return S3Store(stack_outputs(args.stack)["DataBucketName"])


def parse_phases(raw: str) -> tuple[str, ...]:
    aliases = {"PHASE2/3": "PHASE2/PHASE3", "PHASE1/2": "PHASE1/PHASE2"}
    return tuple(aliases.get(p.strip().upper(), p.strip().upper()) for p in raw.split(",") if p.strip())


def cmd_run(args) -> None:
    store = open_data(args)
    phases = parse_phases(args.phase)
    with tempfile.TemporaryDirectory(prefix="ct-reg-") as tmp:
        work = Path(tmp)
        if args.dry_run:
            _, con = rp.open_phase3_snapshot(store, work)
            try:
                all_ids = rp.phase3_targets(con, phases=phases, completed_only=args.completed_only)
                comp_ids = rp.phase3_targets(con, phases=phases, completed_only=True)
            finally:
                con.close()
            cache = store.get_json(rp.REGISTRY_CACHE_KEY) or {}
            cached = sum(1 for n in all_ids if rp._cached_entry_valid(cache.get(n), args.model))
            todo = len(all_ids) - cached
            est_llm = todo if args.include_all else max(0, len(comp_ids) - cached)
            print(f"Target phases: {', '.join(phases)}")
            print(f"Studies in snapshot: {len(all_ids)} total ({len(comp_ids)} completed)")
            print(f"Already cached ({agent.PROMPT_VERSION}): {cached} | Remaining: {todo}")
            print(f"Estimated Bedrock trials: ~{est_llm} (model: {args.model})")
            est_cost = est_llm * 0.00057
            print(f"Rough Bedrock cost estimate (nova-lite multi-turn avg): ~${est_cost:.2f}")
            return

        info = rp.run_registry_pass(
            store=store,
            work=work,
            model_id=args.model,
            phases=phases,
            limit=args.limit or None,
            completed_only=args.completed_only,
            include_all=args.include_all,
            refresh_sources=args.refresh_sources,
        )
    print(json.dumps(info, indent=2))


def cmd_cloud(args) -> None:
    import boto3

    outs = stack_outputs(args.stack)
    arn = outs["RegistryStateMachineArn"]
    payload = {
        "model": args.model,
        "phases": list(parse_phases(args.phase)),
        "limit": args.limit or 0,
        "completed_only": bool(args.completed_only),
        "include_all": bool(args.include_all),
        "refresh_sources": bool(args.refresh_sources),
        "publish": not args.no_publish,
    }
    resp = boto3.client("stepfunctions").start_execution(stateMachineArn=arn, input=json.dumps(payload))
    print("Started:", resp["executionArn"])
    print("Payload:", json.dumps(payload))
    print("Check progress with: make registry-status")


def cmd_status(args) -> None:
    import boto3

    outs = stack_outputs(args.stack)
    sfn = boto3.client("stepfunctions")
    execs = sfn.list_executions(stateMachineArn=outs["RegistryStateMachineArn"], maxResults=1).get("executions") or []
    if not execs:
        print("No RegistryStateMachine executions yet.")
        return
    ex = execs[0]
    desc = sfn.describe_execution(executionArn=ex["executionArn"])
    print(f"Execution: {ex['name']}")
    print(f"Status:    {desc['status']} (started {desc['startDate']})")
    if desc.get("error") or desc.get("cause"):
        print(f"Error:     {desc.get('error', '')}")
        print(f"Cause:     {desc.get('cause', '')}")
    hist = sfn.get_execution_history(executionArn=ex["executionArn"], maxResults=200, reverseOrder=True)["events"]
    passes = [
        json.loads(e["taskSucceededEventDetails"]["output"])
        for e in hist
        if e["type"] == "TaskSucceeded" and "Payload" in e["taskSucceededEventDetails"].get("output", "")
    ]
    print(f"Completed Lambda passes: {len(passes)}")
    if passes:
        latest = passes[0].get("Payload", passes[0])
        print("Latest pass:", json.dumps(latest, indent=2))


def cmd_publish(args) -> None:
    if args.data:
        store = LocalStore(args.data)
        settings = Settings(
            data_uri=str(args.data),
            site_uri="",
            query_term="",
            fields="",
            page_size=1000,
            start_year="",
            glue_database="",
            keep_snapshots=3,
            work_dir=str(Path(args.data) / "_work"),
        )
        res = recode_snapshot(settings, store, None, refresh_regulatory_sources=bool(args.refresh_sources))
        print(json.dumps(res, indent=2))
        return
    import boto3

    outs = stack_outputs(args.stack)
    payload = json.dumps({"refresh_regulatory_sources": bool(args.refresh_sources)}).encode("utf-8")
    resp = boto3.client("lambda").invoke(FunctionName=outs["ReferenceFunctionName"], Payload=payload)
    print(resp["Payload"].read().decode("utf-8"))


def main() -> None:
    ap = argparse.ArgumentParser(description="Phase 3 regulatory linking pipeline CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name in ("run", "cloud"):
        p = sub.add_parser(name)
        p.add_argument("--stack", default="ct-pipeline")
        p.add_argument("--data", default="", help="Local data dir instead of S3 stack bucket")
        p.add_argument("--model", required=True, help="Bedrock model or inference-profile id")
        p.add_argument("--phase", default="PHASE3,PHASE2/PHASE3")
        p.add_argument("--limit", type=int, default=0)
        p.add_argument("--completed-only", action="store_true")
        p.add_argument("--include-all", action="store_true", help="Also run Bedrock on ongoing/zero-candidate trials")
        p.add_argument(
            "--refresh-sources",
            action="store_true",
            help="Force re-download of bulk regulatory reference files (drugsfda, EMA, NOC, FDA NCT labels)",
        )
        if name == "run":
            p.add_argument("--dry-run", action="store_true")
        else:
            p.add_argument("--no-publish", action="store_true")

    ps = sub.add_parser("status")
    ps.add_argument("--stack", default="ct-pipeline")

    pp = sub.add_parser("publish")
    pp.add_argument("--stack", default="ct-pipeline")
    pp.add_argument("--data", default="")
    pp.add_argument(
        "--refresh-sources",
        action="store_true",
        help="Re-download drugsfda, EMA, NOC, and OpenFDA NCT label citations before publishing",
    )

    args = ap.parse_args()
    {"run": cmd_run, "cloud": cmd_cloud, "status": cmd_status, "publish": cmd_publish}[args.cmd](args)


if __name__ == "__main__":
    main()

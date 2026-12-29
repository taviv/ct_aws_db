"""Lambda entry points (one code package, six functions)."""

import logging
import shutil
import time
from pathlib import Path

from . import fetch, llm, llm_run
from .build import build_snapshot, recode_snapshot
from .config import CURRENT_KEY, Settings
from .query_api import lambda_handler as query_handler  # noqa: F401
from .reference import build_reference, uts_get
from .storage import open_store
from .transform import transform_page
from .umls import UmlsClient

logger = logging.getLogger(__name__)

LLM_MARGIN_S = 180  # stop starting Bedrock calls this long before the Lambda timeout

logging.getLogger().setLevel(logging.INFO)


def umls_api_key(secret_name: str) -> str | None:
    """The UMLS API key from Secrets Manager; None (UMLS layer skipped) if unset or the secret doesn't exist."""
    if not secret_name:
        return None
    import boto3

    client = boto3.client("secretsmanager")
    try:
        return client.get_secret_value(SecretId=secret_name)["SecretString"].strip() or None
    except client.exceptions.ResourceNotFoundException:
        logger.warning("Secret %s not found; skipping the UMLS layer", secret_name)
        return None


def fetch_handler(event, context):
    settings = Settings.from_env()
    store = open_store(settings.data_uri)
    action = event.get("action", "start")
    if action == "start":
        return fetch.start(event.get("input") or event, settings, store)
    if action == "fetch_page":
        return fetch.fetch_page(event["state"], settings, store)
    if action == "finalize":
        return fetch.finalize(event["state"], settings, store)
    raise ValueError(f"Unknown action {action!r}; expected start | fetch_page | finalize")


def transform_handler(event, context):
    settings = Settings.from_env()
    return transform_page(settings, open_store(settings.data_uri), event["run_id"], event["key"])


def build_handler(event, context):
    import boto3

    settings = Settings.from_env()
    glue = boto3.client("glue") if settings.glue_database else None
    return build_snapshot(
        settings,
        open_store(settings.data_uri),
        open_store(settings.site_uri) if settings.site_uri else None,
        event["run_id"],
        event["mode"],
        event["fetch_started_at"],
        glue_client=glue,
    )


def reference_handler(event, context):
    """Refresh reference/<version>/ and, unless {"recode": false}, recode the current snapshot with it."""
    import boto3

    settings = Settings.from_env()
    store = open_store(settings.data_uri)
    key = umls_api_key(settings.umls_secret_name)
    umls_client = UmlsClient(key, uts_get) if key else None
    # leave ~5 minutes of the 15 for writing the reference and recoding; unfinished lookups resume next run
    deadline = time.monotonic() + context.get_remaining_time_in_millis() / 1000 - 300 if context else None
    pointer = build_reference(store, settings.work_dir, umls_client=umls_client, deadline=deadline)
    result = {"reference_version": pointer["version"], "row_counts": pointer["row_counts"]}
    if (event or {}).get("recode", True) and store.get_json(CURRENT_KEY) is not None:
        result["recode"] = recode_snapshot(
            settings,
            store,
            open_store(settings.site_uri) if settings.site_uri else None,
            glue_client=boto3.client("glue") if settings.glue_database else None,
            refresh_regulatory_sources=bool(
                (event or {}).get("refresh_regulatory_sources", False) or (event or {}).get("refresh_sources", False)
            ),
        )
    return result


def llm_handler(event, context):
    """
    One time-boxed `llm-code` pass over the current snapshot; the LLM state machine repeats it while it makes progress
    and is not `complete`. Event: {"model", "phases": [...], "limit", "workers", "prices": [in, out, cache read,
    cache write per million tokens]}. Answers go to reference/llm_cache.json, saved every 50 studies.
    """
    settings = Settings.from_env()
    store = open_store(settings.data_uri)
    work = Path(settings.work_dir) / "llm"
    shutil.rmtree(work, ignore_errors=True)
    deadline = time.monotonic() + context.get_remaining_time_in_millis() / 1000 - LLM_MARGIN_S if context else None
    try:
        _, con, icd = llm_run.open_snapshot(store, work)
        phases = llm_run.parse_phases(con, event.get("phases"))
        ids = llm_run.code_targets(con, phases)[: event.get("limit") or None]
        docs = llm.study_documents(con, ids)
        catalog, categories = llm.category_catalog(con, icd)
        con.close()
        coder = llm.BedrockCoder(event["model"], catalog)
        workers = int(event.get("workers") or llm.WORKERS)
        _, info = llm.code_studies(coder, store, docs, categories, deadline=deadline, workers=workers)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    info["remaining"] = info["studies"] - info["cached"] - info["coded"]
    info["estimated_cost_usd"] = llm_run.estimated_cost(info["usage"], event.get("prices"))
    logger.info("LLM pass: %s", info)
    return info


def registry_handler(event, context):
    """
    One time-boxed Phase 3 regulatory-linking pass over the current snapshot; RegistryStateMachine repeats it
    while it makes progress and is not `complete`. Event: {"model", "phases": [...], "limit", "completed_only",
    "include_all"}. Results go to reference/registry_verify_cache.json, saved every 25 studies.
    """
    from . import registry_pipeline as rp

    settings = Settings.from_env()
    store = open_store(settings.data_uri)
    work = Path(settings.work_dir) / "registry"
    shutil.rmtree(work, ignore_errors=True)
    deadline = time.monotonic() + context.get_remaining_time_in_millis() / 1000 - LLM_MARGIN_S if context else None
    ev = event or {}
    phases = tuple(ev.get("phases") or rp.DEFAULT_PHASES)
    try:
        info = rp.run_registry_pass(
            store=store,
            work=work,
            model_id=ev["model"],
            phases=phases,
            limit=ev.get("limit") or None,
            completed_only=bool(ev.get("completed_only", False)),
            include_all=bool(ev.get("include_all", False)),
            refresh_sources=bool(ev.get("refresh_sources", False)),
            deadline=deadline,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    logger.info("Registry pass: %s", info)
    return info

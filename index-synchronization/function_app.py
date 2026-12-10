"""Periodically reconcile primary and DR using a Durable Functions workflow."""

import asyncio
import logging
import uuid
from datetime import timedelta

import azure.durable_functions as df
import azure.functions as func
from azure.identity import DefaultAzureCredential

from artifacts import BlobArtifacts
from configuration import Config
from search_access import SearchPair
from synchronization import Synchronizer, initial_state, now

app = df.DFApp()
logger = logging.getLogger(__name__)


def pair_is_busy(config):
    with DefaultAzureCredential() as credential:
        store = BlobArtifacts(config, credential)
        try:
            return store.is_locked(config.pair_id)
        finally:
            store.close()


@app.timer_trigger(
    schedule="%SYNC_SCHEDULE%", arg_name="timer", run_on_startup=False, use_monitor=True
)
@app.durable_client_input(client_name="client")
async def scheduled_sync(
    timer: func.TimerRequest, client: df.DurableOrchestrationClient
):
    config = Config.from_env()
    if await asyncio.to_thread(pair_is_busy, config):
        logger.info(
            "Skipping scheduled sync: pair %s already has an active run", config.pair_id
        )
        return
    if timer.past_due:
        logger.info("Starting a past-due synchronization schedule")
    run_id = str(uuid.uuid4())
    await client.start_new(
        "synchronize", instance_id=run_id, client_input=initial_state(config, run_id)
    )
    logger.info("Started synchronization %s for pair %s", run_id, config.pair_id)


@app.orchestration_trigger(context_name="context")
def synchronize(context: df.DurableOrchestrationContext):
    state = context.get_input()
    retries = df.RetryOptions(
        first_retry_interval_in_milliseconds=5000, max_number_of_attempts=3
    )
    try:
        if state.get("wait_seconds"):
            yield context.create_timer(
                context.current_utc_datetime + timedelta(seconds=state["wait_seconds"])
            )
        next_state = yield context.call_activity_with_retry("sync_step", retries, state)
        context.set_custom_status(
            {"stage": next_state["stage"], "run_id": state["run_id"]}
        )
        if next_state["stage"] == "done":
            yield context.call_activity_with_retry(
                "close_run", retries, {**state, "failed": False}
            )
            return next_state["summary"]
        # History stays bounded even when a run scans thousands of Search pages.
        context.continue_as_new(next_state)
    except Exception:
        yield context.call_activity_with_retry(
            "close_run", retries, {**state, "failed": True}
        )
        raise


@app.activity_trigger(input_name="state")
def sync_step(state: dict):
    config = Config(**state["config"])
    with DefaultAzureCredential() as credential:
        store = BlobArtifacts(config, credential)
        search = SearchPair(config, credential)
        try:
            return Synchronizer(config, state["run_id"], store, search).step(state)
        finally:
            search.close()
            store.close()


@app.activity_trigger(input_name="state")
def close_run(state: dict):
    config = Config(**state["config"])
    prefix = f"index-sync/{config.pair_id}/{state['run_id']}"
    with DefaultAzureCredential() as credential:
        store = BlobArtifacts(config, credential)
        try:
            if state["failed"]:
                summary = store.get(f"{prefix}/summary.json") or {
                    "run_id": state["run_id"]
                }
                if summary.get("state") not in ("completed_diff", "completed_sync"):
                    summary.update(
                        state="failed",
                        completed_at=now(),
                        error="Synchronization activity failed; see Durable status and Function logs.",
                    )
                    store.ensure_container()
                    store.put(f"{prefix}/summary.json", summary)
        finally:
            try:
                store.release(config.pair_id, state["run_id"])
            finally:
                store.close()

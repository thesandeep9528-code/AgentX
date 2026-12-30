"""Run one durable application job independently of the Streamlit session."""

import argparse
import asyncio
import hashlib
import json

from agent.executor import ExecutionError, execute_instruction
from agent.result_processor import process_result
from monitoring.execution_logger import safe_logger
from services.application_store import ApplicationStore


def argument_digest(arguments):
    return hashlib.sha256(json.dumps(arguments, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


async def wait_for_approval(store, job_id, task_id, step_id, server, tool, arguments):
    if task_id != job_id:
        return False
    approval_id = store.request_approval(job_id, step_id, server, tool, arguments,
                                         argument_digest(arguments))
    store.status(job_id, "awaiting_approval")
    try:
        while True:
            row = store.approval(approval_id)
            if not row or row["argument_digest"] != argument_digest(arguments):
                return False
            if row["status"] != "pending":
                return row["status"] == "approved"
            store.expire(approval_id)
            await asyncio.sleep(1)
    finally:
        pending = any(row["status"] == "pending" for row in store.approvals(job_id))
        store.status(job_id, "awaiting_approval" if pending else "running")


async def run_job(job_id, store=None):
    store = store or ApplicationStore()
    if not store.claim(job_id):
        return
    job = store.job(job_id)
    logger = safe_logger()

    async def heartbeat():
        while True:
            store.heartbeat(job_id)
            await asyncio.sleep(5)

    async def approve(task_id, step_id, server, tool, arguments):
        return await wait_for_approval(store, job_id, task_id, step_id, server, tool, arguments)

    beat = asyncio.create_task(heartbeat())
    try:
        result = await execute_instruction(job["instruction"], logger, task_id=job_id,
            approval_handler=approve, initial_context=job.get("context"))
        processed = await asyncio.to_thread(process_result, job["instruction"], result)
        store.finish(job_id, result["status"], processed, result.get("error"))
    except (ExecutionError, ValueError) as exc:
        store.finish(job_id, "failed", error=str(exc))
    except Exception:
        store.finish(job_id, "failed", error="The task could not be completed. Check configuration and server availability.")
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
        logger.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("job_id")
    args = parser.parse_args()
    asyncio.run(run_job(args.job_id))


if __name__ == "__main__":
    main()

"""Run queued AgentX tasks from a separately hosted worker process."""

import argparse
import asyncio
import logging

from agent.executor import ExecutionError, execute_instruction
from services.task_queue import QueueNotConfigured, create_task_queue

logger = logging.getLogger("agentx.worker")


async def execute_payload(payload, task_id):
    from monitoring.execution_logger import safe_logger
    if not isinstance(payload, dict) or not isinstance(payload.get("instruction"), str):
        raise ValueError("Task payload is invalid.")
    log = safe_logger()
    try:
        result = await execute_instruction(payload["instruction"], log, task_id=task_id,
                                           initial_context=payload.get("context"))
        if result.get("status") != "completed":
            raise ExecutionError("Task requires clarification or did not complete.")
        return result
    finally:
        log.close()


async def run_worker(*, once=False, poll_seconds=1):
    queue = create_task_queue()
    while True:
        item = queue.claim()
        if item is None:
            if once:
                return
            await asyncio.sleep(poll_seconds)
            continue
        try:
            job = asyncio.create_task(execute_payload(item["payload"], item["task_id"]))
            while not job.done():
                done, _ = await asyncio.wait({job}, timeout=30)
                if not done and not queue.renew(item["task_id"], expected_attempt=item["attempts"]):
                    job.cancel()
                    raise RuntimeError("Task lease was lost.")
            result = await job
            queue.finish(item["task_id"], result=result, expected_attempt=item["attempts"])
        except Exception:
            logger.error("Queued AgentX task failed; task_id=%s", item["task_id"])
            queue.finish(item["task_id"], error="Task execution failed. Check worker configuration and logs.",
                         expected_attempt=item["attempts"])
        if once:
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process at most one queued task.")
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    args = parser.parse_args()
    if not 0.1 <= args.poll_seconds <= 60:
        parser.error("--poll-seconds must be between 0.1 and 60")
    try:
        asyncio.run(run_worker(once=args.once, poll_seconds=args.poll_seconds))
    except QueueNotConfigured as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()

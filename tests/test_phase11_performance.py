"""Reproducible local concurrency/load checks (reports measured values)."""

import json
import platform
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from services.task_queue import SQLiteTaskQueue


class LocalLoadTests(unittest.TestCase):
    def test_concurrent_task_submission_and_idempotency(self):
        with tempfile.TemporaryDirectory() as folder:
            queue = SQLiteTaskQueue(Path(folder) / "queue.sqlite3")
            started = time.perf_counter()
            with ThreadPoolExecutor(max_workers=8) as pool:
                ids = list(
                    pool.map(
                        lambda n: queue.submit(
                            {"instruction": f"task-{n}"},
                            f"load-task-{n:04d}",
                            owner_id="load-user",
                        ),
                        range(64),
                    )
                )
            elapsed = time.perf_counter() - started
            self.assertEqual(len(set(ids)), 64)
            repeated = queue.submit(
                {"instruction": "different"}, "load-task-0000", owner_id="load-user"
            )
            self.assertEqual(repeated, ids[0])
            print(
                "PHASE11_PERF "
                + json.dumps(
                    {
                        "case": "sqlite_concurrent_submit",
                        "tasks": 64,
                        "workers": 8,
                        "elapsed_seconds": round(elapsed, 4),
                        "tasks_per_second": round(64 / elapsed, 2),
                        "python": platform.python_version(),
                        "platform": platform.platform(),
                        "storage": "local SQLite temporary directory",
                    }
                )
            )

    def test_expired_worker_lease_is_failed_without_replaying_unknown_work(self):
        with tempfile.TemporaryDirectory() as folder:
            queue = SQLiteTaskQueue(Path(folder) / "queue.sqlite3")
            task_id = queue.submit(
                {"instruction": "recover"}, "lease-recovery-001", owner_id="worker-user"
            )
            old_worker = queue.claim(lease_seconds=1)
            self.assertEqual(old_worker["task_id"], task_id)
            db = sqlite3.connect(queue.path)
            try:
                db.execute(
                    "UPDATE queued_tasks SET lease_until='2000-01-01T00:00:00+00:00' WHERE task_id=?",
                    (task_id,),
                )
                db.commit()
            finally:
                db.close()
            self.assertIsNone(queue.claim(lease_seconds=30))
            stale = queue.get(task_id, owner_id="worker-user")
            self.assertEqual(stale["status"], "failed")
            self.assertIn("requires review", stale["error"])
            self.assertFalse(
                queue.finish(
                    task_id,
                    error="stale worker",
                    expected_attempt=old_worker["attempts"],
                )
            )
            self.assertFalse(
                queue.finish(
                    task_id,
                    result={"ok": True},
                    expected_attempt=old_worker["attempts"],
                )
            )


if __name__ == "__main__":
    unittest.main()

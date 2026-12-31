"""Phase 11 security and ownership regression tests."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException, Request, Response

from security.auth import create_session, hash_password, verify_password
from security.tool_permissions import (
    approval_required,
    classify_tool,
    validate_tool_arguments,
)
from services.task_queue import SQLiteTaskQueue
from services.user_store import UserStore


class AuthenticationTests(unittest.TestCase):
    def test_passwords_are_salted_hashed_and_verified(self):
        first = hash_password("very-long-test-password")
        second = hash_password("very-long-test-password")
        self.assertNotEqual(first, second)
        self.assertTrue(verify_password("very-long-test-password", first))
        self.assertFalse(verify_password("wrong-password", first))
        self.assertNotIn("very-long-test-password", first)

    def test_sessions_are_revocable_and_expiring(self):
        with tempfile.TemporaryDirectory() as folder:
            store = UserStore(environ={}, local_path=Path(folder) / "users.sqlite3")
            user = store.create_user(
                "owner@example.test", hash_password("a-long-password-123")
            )
            token, _ = create_session(user["user_id"], store)
            import hashlib

            digest = hashlib.sha256(token.encode()).hexdigest()
            self.assertEqual(store.user_for_session(digest)["user_id"], user["user_id"])
            store.delete_session(digest)
            self.assertIsNone(store.user_for_session(digest))

    def test_cross_user_task_access_and_history_are_filtered(self):
        with tempfile.TemporaryDirectory() as folder:
            queue = SQLiteTaskQueue(Path(folder) / "tasks.sqlite3")
            task_a = queue.submit(
                {"instruction": "private"}, "idem-user-a", owner_id="user-a"
            )
            task_b = queue.submit(
                {"instruction": "other"}, "idem-user-b", owner_id="user-b"
            )
            self.assertIsNone(queue.get(task_a, owner_id="user-b"))
            self.assertEqual(
                [x["task_id"] for x in queue.list_for_user("user-a")], [task_a]
            )
            self.assertEqual(
                [x["task_id"] for x in queue.list_for_user("user-b")], [task_b]
            )

    def test_local_uploaded_documents_are_owner_namespaced(self):
        from services.document_processor import (
            DocumentProcessingError,
            load_task_document,
            store_upload,
        )

        with (
            tempfile.TemporaryDirectory() as folder,
            patch("services.document_processor.ROOT", Path(folder)),
        ):
            task_id = "00000000-0000-0000-0000-000000000001"
            owner_a = "10000000-0000-0000-0000-000000000001"
            owner_b = "20000000-0000-0000-0000-000000000002"
            descriptor = store_upload(
                task_id, "private.txt", b"A private owner document.", owner_id=owner_a
            )
            self.assertEqual(
                load_task_document(
                    task_id, descriptor["document_id"], owner_id=owner_a
                ).read_text(),
                "A private owner document.",
            )
            with self.assertRaises(DocumentProcessingError):
                load_task_document(task_id, descriptor["document_id"], owner_id=owner_b)

    def test_tool_policy_defaults_unknown_remote_to_approval(self):
        permission = classify_tool("Unreviewed Remote", "send_email")
        self.assertEqual(permission.category, "external_communication")
        self.assertTrue(permission.requires_approval)
        self.assertTrue(approval_required("Unreviewed Remote", "send_email"))
        self.assertFalse(approval_required("AgentX Utilities", "calculate"))

    def test_discovered_schema_is_enforced(self):
        from mcp_client.tool_registry import ToolInfo

        tool = ToolInfo(
            "AgentX Utilities",
            "calculate",
            "safe arithmetic",
            {
                "type": "object",
                "properties": {"expression": {"type": "string"}},
                "required": ["expression"],
                "additionalProperties": False,
            },
        )
        validate_tool_arguments(tool, {"expression": "1+2"})
        with self.assertRaises(ValueError):
            validate_tool_arguments(tool, {"expression": "1+2", "unexpected": True})

    def test_signed_download_is_private_and_expiry_is_bounded(self):
        from services.storage_interface import S3ObjectStorage

        class FakeS3:
            def head_object(self, **_kwargs):
                return {}

            def generate_presigned_url(self, operation, *, Params, ExpiresIn):
                return f"signed:{operation}:{Params['Key']}:{ExpiresIn}"

        with patch("boto3.client", return_value=FakeS3()):
            storage = S3ObjectStorage("agentx-private-bucket", "us-east-1")
            url = storage.presign_get(
                "reports", "private-user/report.pdf", expires_in=300
            )
            self.assertEqual(
                url, "signed:get_object:reports/private-user/report.pdf:300"
            )
            with self.assertRaises(ValueError):
                storage.presign_get(
                    "reports", "private-user/report.pdf", expires_in=3600
                )

    def test_production_refuses_sqlite_execution_history(self):
        from monitoring.execution_logger import ExecutionLogger

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, {"AGENTX_ENV": "production"}, clear=False),
        ):
            path = Path(folder) / "must-not-open.sqlite3"
            with self.assertRaisesRegex(RuntimeError, "local-only"):
                ExecutionLogger(path)
            self.assertFalse(path.exists())

    def test_api_registration_login_logout_and_owner_scoping(self):
        from api import index

        def request(method="POST", cookie=None):
            headers = (
                [(b"cookie", f"agentx_session={cookie}".encode())] if cookie else []
            )
            return Request(
                {
                    "type": "http",
                    "method": method,
                    "path": "/test",
                    "headers": headers,
                    "query_string": b"",
                    "server": ("test", 80),
                    "client": ("127.0.0.1", 1234),
                    "scheme": "http",
                }
            )

        with tempfile.TemporaryDirectory() as folder:
            store = UserStore(environ={}, local_path=Path(folder) / "users.sqlite3")
            queue = SQLiteTaskQueue(Path(folder) / "queue.sqlite3")
            with (
                patch.object(index, "get_user_store", return_value=store),
                patch.object(index, "create_task_queue", return_value=queue),
            ):
                response_a, response_b = Response(), Response()
                user_a = asyncio.run(
                    index.register(
                        index.Credentials(
                            email="a@example.test", password="a-long-password-123"
                        ),
                        request(),
                        response_a,
                    )
                )
                user_b = asyncio.run(
                    index.register(
                        index.Credentials(
                            email="b@example.test", password="b-long-password-123"
                        ),
                        request(),
                        response_b,
                    )
                )
                login_response = Response()
                logged_in = asyncio.run(
                    index.login(
                        index.Credentials(
                            email="a@example.test", password="a-long-password-123"
                        ),
                        request(),
                        login_response,
                    )
                )
                self.assertEqual(
                    logged_in["user"]["user_id"], user_a["user"]["user_id"]
                )
                token_a = (
                    login_response.headers["set-cookie"]
                    .split(";", 1)[0]
                    .split("=", 1)[1]
                )
                authenticated_request = request("GET", token_a)
                resolved = index.current_user(authenticated_request)
                self.assertEqual(resolved["user_id"], user_a["user"]["user_id"])
                accepted = asyncio.run(
                    index.submit_task(
                        index.TaskSubmission(instruction="keep private"),
                        request(),
                        idempotency_key="user-a-task-001",
                        user=resolved,
                    )
                )
                task_id = accepted["task_id"]
                with self.assertRaises(HTTPException) as denied:
                    asyncio.run(index.task_status(task_id, user_b["user"]))
                self.assertEqual(denied.exception.status_code, 404)
                self.assertEqual(
                    asyncio.run(index.task_history(user_b["user"])), {"tasks": []}
                )
                self.assertEqual(
                    asyncio.run(index.task_history(resolved))["tasks"][0]["task_id"],
                    task_id,
                )
                logout_response = Response()
                asyncio.run(
                    index.logout(request("POST", token_a), logout_response, resolved)
                )
                self.assertEqual(logout_response.status_code, 204)
                with self.assertRaises(HTTPException) as logged_out:
                    index.current_user(request("GET", token_a))
                self.assertEqual(logged_out.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()

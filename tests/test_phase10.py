"""Phase 10 tests: actual MCP Streamable HTTP protocol and deployment adapters."""

import asyncio
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mcp.server.fastmcp import FastMCP
import uvicorn

from mcp_client.remote_config import RemoteServerConfig
from mcp_client.client import RemoteMCPClient
from mcp_client.server_manager import connected_servers
from mcp_client.tool_registry import ToolInfo, ToolRegistry
from monitoring.health_checker import check_health
from services.storage_interface import LocalSQLiteStorage, create_storage
from services.task_queue import SQLiteTaskQueue, create_task_queue


class RemoteMCPProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.apps = {}
        self.servers = []

    async def asyncTearDown(self):
        for server, task in self.servers:
            server.should_exit = True
            try:
                await asyncio.wait_for(task, 3)
            except asyncio.TimeoutError:
                task.cancel()

    async def _server(self, name, value, *, require_token=None):
        server = FastMCP(name)

        @server.tool(description="Return a server-specific value.")
        def lookup() -> dict:
            return {"value": value}

        @server.tool(description="Wrap a value received from another MCP tool.")
        def wrap(data: dict) -> dict:
            return {"wrapped": data}

        app = server.streamable_http_app()
        if require_token:
            original = app

            async def guarded(scope, receive, send):
                if scope["type"] == "http":
                    headers = dict(scope.get("headers", []))
                    if headers.get(b"authorization") != ("Bearer " + require_token).encode():
                        from starlette.responses import PlainTextResponse
                        await PlainTextResponse("unauthorized", status_code=401)(scope, receive, send)
                        return
                await original(scope, receive, send)

            app = guarded
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                               log_level="critical", lifespan="on"))
        task = asyncio.create_task(server.serve())
        for _ in range(100):
            if server.started:
                break
            if task.done():
                await task
            await asyncio.sleep(0.02)
        if not server.started:
            server.should_exit = True
            await task
            raise RuntimeError("MCP test server failed to start.")
        self.servers.append((server, task))
        self.apps[name] = app
        return f"http://127.0.0.1:{port}/mcp"

    def config(self, name, endpoint, *, auth_env_var=None):
        return RemoteServerConfig(name.lower().replace(" ", "-"), name,
                                  endpoint, auth_env_var=auth_env_var, enabled=True).validate(
                                      allow_insecure_localhost=True)

    async def test_discover_and_call_actual_remote_mcp_tools_with_overlapping_names(self):
        endpoint_a = await self._server("Remote Alpha", 41)
        endpoint_b = await self._server("Remote Beta", 1)
        configs = [self.config("Remote Alpha", endpoint_a), self.config("Remote Beta", endpoint_b)]
        async with connected_servers(remote_configs=configs, include_local=False) as result:
            self.assertFalse(result.errors)
            registry, sessions = result.registry, result.sessions
            self.assertEqual({item["tool_name"] for item in registry.list_tools()}, {"lookup", "wrap"})
            self.assertEqual(len(registry.list_tools()), 4)
            self.assertEqual(registry.get("Remote Alpha", "lookup").name,
                             registry.get("Remote Beta", "lookup").name)
            first = await sessions["Remote Alpha"].call_tool("lookup", {})
            first_data = first.structuredContent or __import__("json").loads(first.content[0].text)
            value = first_data["value"]
            second = await sessions["Remote Beta"].call_tool("wrap", {"data": {"value": value}})
            second_data = second.structuredContent or __import__("json").loads(second.content[0].text)
            self.assertEqual(second_data, {"wrapped": {"value": 41}})

    async def test_auth_failure_is_safe_and_missing_credentials_are_clear(self):
        token = "remote-test"
        endpoint = await self._server("Secure Remote", 3, require_token=token)
        config = self.config("Secure Remote", endpoint, auth_env_var="AGENTX_TEST_REMOTE_TOKEN")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTX_TEST_REMOTE_TOKEN", None)
            with self.assertRaisesRegex(ValueError, "not configured"):
                config.auth_headers()
            os.environ["AGENTX_TEST_REMOTE_TOKEN"] = "wrong-token"
            client = RemoteMCPClient(config)
            with self.assertRaises(Exception):
                async with asyncio.timeout(3):
                    async with client:
                        pass

    async def test_unavailable_remote_server_reports_generic_error(self):
        config = self.config("Offline Remote", "http://127.0.0.1:1/mcp")
        client = RemoteMCPClient(config)
        with self.assertRaises(Exception):
            async with asyncio.timeout(3):
                async with client:
                    pass

    async def test_health_check_probes_local_adapters(self):
        result = await check_health(environ={"AGENTX_STORAGE_BACKEND": "local"}, check_mcp=False)
        self.assertEqual(result["services"]["object_storage"]["status"], "healthy")
        self.assertIn(result["services"]["database"]["status"], {"healthy", "unhealthy"})


class Phase10LocalArchitectureTests(unittest.TestCase):
    def test_dynamic_registry_duplicate_qualified_name_and_availability(self):
        registry = ToolRegistry()
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        registry.register(ToolInfo("A", "same", "a", schema))
        registry.register(ToolInfo("B", "same", "b", schema))
        self.assertEqual(len(registry.list_tools()), 2)
        registry.mark_server_available("A", False)
        self.assertEqual([x["server_name"] for x in registry.list_tools()], ["B"])
        registry.unregister_server("A")
        self.assertEqual(len(registry.list_tools()), 1)

    def test_queue_survives_reopening_and_idempotent_submit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queue.sqlite3"
            one = SQLiteTaskQueue(path)
            task_id = one.submit({"instruction": "calculate"}, "idempotency-123")
            self.assertEqual(one.submit({"instruction": "other"}, "idempotency-123"), task_id)
            two = SQLiteTaskQueue(path)
            self.assertEqual(two.get(task_id)["payload"]["instruction"], "calculate")

    def test_production_rejects_local_queue_and_storage(self):
        production = {"VERCEL": "1", "AGENTX_STORAGE_BACKEND": "local"}
        with self.assertRaises(RuntimeError):
            create_storage(environ=production)
        with self.assertRaises(Exception):
            create_task_queue(environ={"VERCEL": "1"})

    def test_local_object_storage_is_namespaced_and_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as folder:
            storage = LocalSQLiteStorage(Path(folder) / "objects.sqlite3")
            storage.put("uploads", "task/file.bin", b"bytes")
            self.assertEqual(storage.get("uploads", "task/file.bin")[0], b"bytes")
            for key in ("../escape", "/absolute", "task/../escape"):
                with self.assertRaises(ValueError):
                    storage.put("uploads", key, b"x")

    def test_document_upload_and_report_use_configured_object_storage(self):
        class MemoryExternalStorage:
            production = True
            def __init__(self):
                self.objects, self.records = {}, {}
            def put(self, namespace, key, value, content_type="application/octet-stream"):
                self.objects[(namespace, key)] = (value, content_type)
            def get(self, namespace, key):
                return self.objects.get((namespace, key))
            def put_record(self, namespace, key, value):
                self.records[(namespace, key)] = value
            def get_record(self, namespace, key):
                return self.records.get((namespace, key))

        memory = MemoryExternalStorage()
        task_id = "00000000-0000-0000-0000-000000000001"
        owner_id = "10000000-0000-0000-0000-000000000001"
        with patch("services.storage_interface.create_storage", return_value=memory), \
                patch.dict(os.environ, {"AGENTX_STORAGE_BACKEND": "postgres_s3", "AGENTX_ENV": "development"}, clear=False):
            from services.document_processor import store_upload, task_document_path
            from mcp_servers.document_server import save_report
            uploaded = store_upload(task_id, "notes.txt", b"A report stored outside local disk.", owner_id=owner_id)
            key = f"{owner_id}/{task_id}/{uploaded['document_id']}.txt"
            self.assertIn(("uploads", key), memory.objects)
            with task_document_path(task_id, uploaded["document_id"], owner_id=owner_id) as path:
                self.assertEqual(path.read_text(encoding="utf-8-sig"), "A report stored outside local disk.")
            report = save_report("Stored report", "phase10-storage-proof", owner_id=owner_id)
            self.assertEqual(report["path"], f"storage://{owner_id}/phase10-storage-proof.txt")
            self.assertIn(("reports", f"{owner_id}/phase10-storage-proof.txt"), memory.objects)

    def test_stateless_api_auth_queue_submission_and_health_startup(self):
        from api import index
        paths = {route.path for route in index.app.routes}
        self.assertTrue({"/api/health", "/api/tasks", "/api/tasks/{task_id}"}.issubset(paths))
        submission = index.TaskSubmission(instruction="hello")
        self.assertEqual(submission.instruction, "hello")
        with self.assertRaises(Exception):
            index.TaskSubmission(instruction="x" * 20_001)
        with patch.object(index, "check_health", AsyncMock(return_value={"status": "healthy"})):
            self.assertEqual(asyncio.run(index.health()).status_code, 200)


if __name__ == "__main__":
    unittest.main()

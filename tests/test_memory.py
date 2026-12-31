"""Persistent user memory tests using the local SQLite adapter."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import Request

from agent.planner import Planner
from mcp_client.tool_registry import ToolInfo, ToolRegistry
from services.memory_store import MemoryStore


class MemoryStoreTests(unittest.TestCase):
    @staticmethod
    def run_immediate(coroutine):
        try:
            coroutine.send(None)
        except StopIteration as completed:
            return completed.value
        raise AssertionError("Expected an immediately completed API coroutine.")

    def test_memory_survives_store_recreation_and_is_retrieved(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "memory.sqlite3"
            first = MemoryStore(environ={}, local_path=path)
            first.set_preference("user-a", "report_style", "Concise tables")
            first.append_conversation("user-a", "user", "Find options for Kyoto")
            first.append_conversation("user-a", "assistant", "I found verified options.")
            first.save_task_summary("user-a", "task-1", "Research Kyoto options",
                                    "Collected three verified options.", "completed")
            first.save_task_summary("user-a", "task-2", "Incomplete task", "No result", "failed")

            reopened = MemoryStore(environ={}, local_path=path)
            context = reopened.retrieve_context("user-a", "Research travel options in Kyoto")
            self.assertEqual(context["preferences"]["report_style"], "Concise tables")
            self.assertEqual(len(context["recent_conversation"]), 2)
            self.assertEqual(context["relevant_completed_tasks"][0]["task_id"], "task-1")
            self.assertEqual(len(reopened.list_entries("user-a")), 4)
            self.assertEqual(reopened.list_entries("user-b"), [])

    def test_clear_memory_removes_only_selected_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            store = MemoryStore(environ={}, local_path=Path(folder) / "memory.sqlite3")
            store.set_preference("user-a", "tone", "Direct")
            store.append_conversation("user-a", "user", "Remember this")
            store.set_preference("user-b", "tone", "Detailed")
            self.assertEqual(store.clear("user-a"), 2)
            self.assertEqual(store.list_entries("user-a"), [])
            self.assertEqual(len(store.list_entries("user-b")), 1)

    def test_invalid_preferences_and_conversation_roles_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            store = MemoryStore(environ={}, local_path=Path(folder) / "memory.sqlite3")
            with self.assertRaises(ValueError):
                store.set_preference("user-a", "bad key", "value")
            with self.assertRaises(ValueError):
                store.append_conversation("user-a", "system", "Not a user message")

    def test_saved_memory_is_included_in_planning_context(self):
        registry = ToolRegistry()
        registry.register(ToolInfo("Utility", "calculate", "Calculate safely.",
                                   {"type": "object", "properties": {"expression": {"type": "string"}},
                                    "required": ["expression"], "additionalProperties": False}))
        llm = MagicMock()
        llm.complete_json.return_value = {"status": "ready", "objective": "Calculate",
            "steps": [{"step_id": "s1", "description": "Calculate", "tool_name": "calculate",
                       "server_name": "Utility", "arguments": {"expression": "2+2"},
                       "depends_on": [], "execution_type": "sequential"}], "questions": []}
        memory = {"preferences": {"report_style": "Concise"}, "recent_conversation": [],
                  "relevant_completed_tasks": []}
        Planner(registry, llm=llm).plan("Calculate 2 + 2", {"saved_memory": memory})
        payload = json.loads(llm.complete_json.call_args.args[1])
        self.assertEqual(payload["prior_results"], {"saved_memory": memory})

    def test_authenticated_memory_api_can_view_save_and_clear(self):
        from api import index

        request = Request({"type": "http", "method": "DELETE", "path": "/api/memory",
                           "headers": [], "query_string": b"", "server": ("test", 80),
                           "client": ("127.0.0.1", 1234), "scheme": "http"})

        with tempfile.TemporaryDirectory() as folder:
            store = MemoryStore(environ={}, local_path=Path(folder) / "memory.sqlite3")
            user = {"user_id": "test-owner"}
            with patch.object(index, "get_memory_store", return_value=store):
                self.run_immediate(index.save_memory_preference(
                    index.MemoryPreference(key="tone", value="Concise"), request, user))
                viewed = self.run_immediate(index.read_memory(user))
                self.assertEqual(viewed["memory"][0]["content"]["value"], "Concise")
                cleared = self.run_immediate(index.clear_memory(request, user))
                self.assertTrue(cleared["cleared"])
                self.assertEqual(store.list_entries("test-owner"), [])


if __name__ == "__main__":
    unittest.main()

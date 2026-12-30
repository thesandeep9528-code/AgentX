"""Read-only Streamlit monitoring view for actual AgentX executions."""

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import streamlit as st

from mcp_client.server_manager import SERVER_MODULES
from monitoring.execution_logger import HistoryStore, elapsed
from monitoring.task_monitor import TaskMonitor

st.set_page_config(page_title="AgentX Monitor", layout="wide")
st.title("AgentX execution monitor")
st.caption("Read-only view of recorded MCP activity.")
live = st.toggle("Live updates", value=True)
store = HistoryStore()


def seconds(value):
    return f"{value:.2f} s" if isinstance(value, (int, float)) else "—"


def show_servers():
    st.subheader("MCP servers")
    records = store.servers()
    now = datetime.now(timezone.utc).isoformat()
    columns = st.columns(len(SERVER_MODULES))
    for column, module in zip(columns, SERVER_MODULES):
        candidates = [row for row in records if row["module"] == module]
        fresh = [row for row in candidates if row["status"] == "connected"
                 and elapsed(row.get("last_interaction"), now) is not None
                 and elapsed(row.get("last_interaction"), now) < 60]
        row = (fresh or candidates or [None])[0]
        with column:
            st.markdown(f"**{row['server_name'] if row else module}**")
            status = row["status"] if row else "disconnected"
            if status == "connected" and not fresh:
                status = "unknown (stale)"
            st.write(status.replace("_", " ").title())
            if row:
                st.caption("Last interaction " + (row.get("last_interaction") or "—"))
                tools = row.get("tools") or []
                st.write(", ".join(tools) if isinstance(tools, list) and tools else "No tools discovered")
                if row.get("error_message"):
                    st.warning(row["error_message"])
            else:
                st.caption("No connection recorded")
            errors = store.server_errors(module)
            if errors:
                with st.expander("Recent connection errors"):
                    for event in errors:
                        st.write(event["timestamp"], event["error_message"])


@st.fragment(run_every="2s" if live else None)
def monitoring_view():
    try:
        tasks = store.tasks()
        show_servers()
        st.subheader("Task overview")
        if not tasks:
            st.info("No recorded tasks yet. Start an AgentX execution in a separate terminal.")
            return
        by_id = {task["task_id"]: task for task in tasks}
        selected = st.selectbox("Task history", ["latest", *by_id],
            format_func=lambda key: "Latest task" if key == "latest" else
            f"{by_id[key]['started_at']} · {key[:8]} · {by_id[key]['status']}",
            key="monitor_task")
        task_id = next(iter(by_id)) if selected == "latest" else selected
        task = by_id[task_id]
        steps = store.steps(task_id)
        events = store.events(task_id)
        monitor = TaskMonitor()
        for event in events:
            monitor.apply(event)
        view = monitor.task(task_id)
        duration = task.get("duration")
        if duration is None:
            duration = elapsed(task.get("started_at"), task.get("completed_at") or
                               datetime.now(timezone.utc).isoformat())
        st.write(task.get("objective", ""))
        a, b, c = st.columns(3)
        a.metric("Status", "Running (recorded)" if task["status"] == "running" else task["status"].title())
        if task["status"] == "running":
            st.caption("The last recorded status is running. An interrupted process may leave an incomplete task.")
        b.metric("Elapsed", seconds(duration))
        c.metric("Steps completed", f"{sum(s['execution_status'] == 'completed' for s in steps)}/{len(steps)}")
        if view and view["running_tools"]:
            st.caption("Running " + ", ".join(s["tool_name"] for s in view["running_tools"]))
        if task.get("summary"):
            st.write(task["summary"])
        if task.get("error_message"):
            st.error(task["error_message"])

        st.subheader("Activity timeline")
        timeline = view["timeline"] if view else []
        if timeline:
            for event in timeline:
                label = (f"{event['timestamp']} · {event['event_type']} · "
                         f"{event.get('server_name') or '—'} / {event.get('tool_name') or '—'}")
                with st.expander(label):
                    st.write("Step", event.get("step_id"), "· Duration", seconds(event.get("duration")))
                    st.json({"input": event.get("input_summary"), "output": event.get("output_summary"),
                             "error": event.get("error_message"), "attempt": event["data"].get("attempt")})
        else:
            invocations = store.invocations(task_id)
            if invocations:
                st.caption("Legacy invocation records")
                for invocation in invocations:
                    with st.expander(f"{invocation['tool_name']} · {invocation['execution_status']}"):
                        st.json(invocation)
            else:
                st.info("No tool invocations recorded.")

        st.subheader("Step details")
        for step in steps:
            with st.expander(f"{step['step_id']} · {step['tool_name']} · {step['execution_status']}"):
                st.json({"server": step["server_name"], "depends_on": step.get("depends_on") or [],
                         "input": step["input_arguments"], "output": step["output_result"],
                         "duration": step["execution_duration"], "error": step["error_message"]})
    except (sqlite3.Error, ValueError, KeyError, OSError):
        st.warning("Monitoring storage is unavailable or incomplete. Execution can continue.")


monitoring_view()

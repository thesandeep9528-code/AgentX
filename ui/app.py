"""AgentX application for submitting and reviewing durable tasks."""

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import streamlit as st

from agent.result_processor import process_result, verified_report
from config import load_settings
from monitoring.event_manager import redact
from monitoring.execution_logger import HistoryStore
from monitoring.task_monitor import TaskMonitor
from services.application_store import ApplicationStore

ROOT = Path(__file__).resolve().parents[1]


def launch_job(store, instruction, parent_id=None, context=None):
    job_id = store.create_job(instruction, parent_id, context)
    options = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else {"start_new_session": True}
    try:
        subprocess.Popen([sys.executable, "-m", "agent.application_worker", job_id], cwd=ROOT,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **options)
    except OSError:
        store.finish(job_id, "failed", error="Could not start the background worker.")
    return job_id


st.set_page_config(page_title="AgentX", layout="wide")
st.title("AgentX")
st.caption("Autonomous research, analysis and report generation")
try:
    store = ApplicationStore()
except (sqlite3.Error, OSError):
    st.error("Application storage is unavailable. Check the database directory permissions.")
    st.stop()
history = HistoryStore()

if not load_settings().openai_api_key:
    st.warning("Configure OPENAI_API_KEY in your private .env file to run natural-language tasks.")

with st.form("new_task"):
    instruction = st.text_area("What would you like AgentX to do?", max_chars=20000, height=110)
    submitted = st.form_submit_button("Submit task", type="primary")
if submitted:
    if not instruction.strip():
        st.error("Enter a task instruction.")
    elif not load_settings().openai_api_key:
        st.error("An OpenAI API key is required to plan this task.")
    else:
        st.session_state["selected_job"] = launch_job(store, instruction.strip())
        st.rerun()


def show_timeline(task_id):
    monitor = TaskMonitor()
    events = history.events(task_id)
    for event in events:
        monitor.apply(event)
    view = monitor.task(task_id)
    if view:
        st.progress(view["completed_steps"] / view["total_steps"] if view["total_steps"] else 0,
                    text=f"{view['completed_steps']} of {view['total_steps']} steps completed")
    visible = {"planning.started", "plan.generated", "step.started", "tool.started",
               "tool.completed", "tool.failed", "retry.started", "approval.requested",
               "approval.granted", "task.completed", "evaluation.started", "evaluation.completed",
               "issue.detected", "correction.started", "correction.plan_generated",
               "alternative.selected", "execution.resumed", "iterations.exhausted"}
    for event in events:
        if event["event_type"] in visible or event["event_type"].startswith("research."):
            label = f"{event['timestamp']} · {event['event_type']}"
            if event.get("tool_name"):
                label += f" · {event.get('server_name')} / {event['tool_name']}"
            with st.expander(label):
                st.json({"step": event.get("step_id"), "duration": event.get("duration"),
                         "input": event.get("input_summary"), "output": event.get("output_summary"),
                         "error": event.get("error_message"), "details": event.get("data")})
    with st.expander("Execution steps"):
        for step in history.steps(task_id):
            st.json(step)


def show_deliverables(items):
    st.subheader("Generated deliverables")
    for item in items:
        path = verified_report(item.get("path"))
        if path:
            st.download_button("Download " + path.name, data=path.read_bytes(), file_name=path.name,
                               key="download_" + path.name)
        else:
            st.caption(f"{item.get('name', 'Report')} is no longer available.")


@st.fragment(run_every="2s")
def workspace():
    try:
        jobs = store.jobs()
        legacy = history.tasks()
        ids = {job["job_id"] for job in jobs}
        entries = [(job["job_id"], job["instruction"], job["status"]) for job in jobs]
        entries += [(task["task_id"], task["objective"], task["status"]) for task in legacy
                    if task["task_id"] not in ids]
        st.subheader("Task history")
        if not entries:
            st.info("No tasks have been recorded.")
            return
        labels = {identifier: f"{status} · {(title or '')[:65]} · {identifier[:8]}"
                  for identifier, title, status in entries}
        if "requested_job" in st.session_state:
            st.session_state["selected_job"] = st.session_state.pop("requested_job")
        if st.session_state.get("selected_job") not in labels:
            st.session_state["selected_job"] = entries[0][0]
        selected = st.selectbox("Open task", list(labels), format_func=labels.get, key="selected_job")
        job = store.job(selected)
        if job:
            status = job["status"]
            if status in ("running", "awaiting_approval") and job.get("heartbeat") and time.time() - job["heartbeat"] > 90:
                st.warning("The worker heartbeat is stale. This task may have been interrupted.")
            st.subheader("Current task")
            st.write(job["instruction"])
            st.metric("Status", status.replace("_", " ").title())
            for request in store.approvals(selected):
                if request["status"] == "pending" and request["expires_at"] > time.time():
                    st.warning("Explicit approval is required before this action can run.")
                    st.write(f"{request['server_name']} / {request['tool_name']}")
                    st.json(json.loads(request["arguments"]))
                    a, b = st.columns(2)
                    if a.button("Approve action", key="approve_" + request["approval_id"]):
                        store.decide(request["approval_id"], True)
                        st.rerun()
                    if b.button("Reject action", key="reject_" + request["approval_id"]):
                        store.decide(request["approval_id"], False)
                        st.rerun()
            result = job.get("result") or {}
            if job.get("error"):
                st.error(job["error"])
            if result.get("questions"):
                st.subheader("Clarification needed")
                for question in result["questions"]:
                    st.write(question)
                with st.form("clarify_" + selected):
                    answer = st.text_area("Your answer", max_chars=10000)
                    if st.form_submit_button("Continue task") and answer.strip():
                        context = {"parent_task_id": selected, "previous_instruction": job["instruction"],
                                   "questions": result["questions"]}
                        followup = job["instruction"] + "\nClarification: " + answer.strip()
                        new_id = launch_job(store, followup, selected, context)
                        st.session_state["requested_job"] = new_id
                        st.rerun()
            st.subheader("Final response")
            st.text(result.get("response") or "No final response recorded yet.")
            issues = result.get("validation", {}).get("issues", [])
            if issues:
                with st.expander("Evidence validation issues"):
                    for issue in issues:
                        st.write(issue["message"])
            show_deliverables(result.get("deliverables", []))
            if result.get("sources"):
                with st.expander("Sources"):
                    for source in result["sources"]:
                        st.write(source["title"], source["url"])
        else:
            task = next((t for t in legacy if t["task_id"] == selected), {})
            st.subheader("Recorded task")
            st.write(task.get("objective", ""))
            st.metric("Status", task.get("status", "unknown"))
            st.text(task.get("summary") or "No final response recorded.")
            steps = {step["step_id"]: step for step in history.steps(selected)}
            prior = process_result("", {"status": "historical", "steps": steps})
            show_deliverables(prior["deliverables"])
        st.subheader("Live activity")
        show_timeline(selected)
    except (sqlite3.Error, OSError, ValueError, KeyError):
        st.warning("Application storage is temporarily unavailable.")


workspace()

"""Execute validated AgentX plans through MCP sessions."""

import argparse
import asyncio
import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from config import load_settings
from mcp_client.server_manager import connected_servers
from monitoring.event_manager import EventManager, utc_now
from monitoring.execution_logger import safe_logger
from .llm_client import LLMError
from .planner import Planner, PlanValidationError, is_reference, validate_plan
from .approval import is_retry_safe
from security.tool_permissions import approval_required, validate_tool_arguments
from .evaluator import EvaluationError, evaluate_task
from .self_corrector import SelfCorrector
from .task_memory import TaskMemory
from services.research_engine import ResearchEngine
from services.research_storage import compact_history, compact_steps


class ExecutionError(RuntimeError):
    pass


def research_extraction_fallback(candidate, feedback, prior_steps, registry, max_steps, task_id):
    """Use actual recorded search URLs when the model returns empty clarification."""
    if (not isinstance(candidate, dict) or candidate.get("status") != "clarification"
            or candidate.get("questions") or not isinstance(feedback, dict)
            or not any(item.get("code") == "unextracted_research"
                       for item in feedback.get("evidence_issues", []) if isinstance(item, dict))):
        return None
    try:
        tool = registry.get("AgentX Research", "extract_webpage")
    except ValueError:
        return None

    completed_urls = set()
    search_results = []
    for step in prior_steps.values():
        if step.get("execution_status") != "completed":
            continue
        output = step.get("output_result")
        if not isinstance(output, dict):
            continue
        arguments = step.get("input_arguments") or {}
        if step.get("server_name") == "AgentX Research" and step.get("tool_name") == "extract_webpage":
            url = arguments.get("url")
            if isinstance(url, str):
                completed_urls.add(url)
        if step.get("server_name") == "AgentX Research" and step.get("tool_name") == "web_search":
            search_results.extend(item for item in output.get("results", []) if isinstance(item, dict))

    candidates, seen = [], set()
    for item in search_results:
        url = item.get("url")
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
        except ValueError:
            parsed = None
        if (not parsed or parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or url in completed_urls or url in seen):
            continue
        seen.add(url)
        candidates.append(item)
    candidates = candidates[:min(max_steps, 3)]
    if not candidates:
        return None

    steps = [{"step_id": f"extract_{index}",
              "description": "Extract an actual search result source to verify trip details.",
              "tool_name": tool.name, "server_name": tool.server_name,
              "arguments": {"url": item["url"]}, "depends_on": [],
              "execution_type": "parallel" if len(candidates) > 1 else "sequential"}
             for index, item in enumerate(candidates, 1)]
    return validate_plan({"status": "ready",
                          "objective": str(candidate.get("objective") or "Verify trip information from collected sources."),
                          "steps": steps, "questions": []}, registry, max_steps, task_id, prior_steps)


# Keep the executor policy hook patchable for tests and integrations while
# delegating the default decision to the centralized permission classifier.
requires_approval = approval_required


def call_fingerprint(server, tool, arguments):
    payload = json.dumps([server, tool, arguments], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def resolve_pointer(value, pointer):
    for segment in pointer[1:].split("/"):
        key = segment.replace("~1", "/").replace("~0", "~")
        try:
            if isinstance(value, list):
                if not re.fullmatch(r"0|[1-9][0-9]*", key):
                    raise KeyError
                value = value[int(key)]
            elif isinstance(value, dict):
                value = value[key]
            else:
                raise KeyError
        except (KeyError, IndexError, ValueError):
            raise ExecutionError("Referenced output path does not exist.") from None
    return value


def resolve_arguments(value, outputs):
    if is_reference(value):
        if value["$from_step"] not in outputs:
            raise ExecutionError("Referenced step output is unavailable.")
        result = resolve_pointer(outputs[value["$from_step"]], value["path"])
        if value.get("format") == "json":
            return json.dumps(result, ensure_ascii=False, allow_nan=False)
        if value.get("format") == "rows":
            fields = value["fields"]
            if not isinstance(result, list) or any(not isinstance(row, dict) for row in result):
                raise ExecutionError("Row reference requires a list of objects.")
            if any(field not in row for row in result for field in fields):
                raise ExecutionError("Referenced row field does not exist.")
            return [fields] + [[row[field] for field in fields] for row in result]
        return result
    if isinstance(value, dict):
        return {key: resolve_arguments(item, outputs) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_arguments(item, outputs) for item in value]
    return value


def result_payload(result):
    if result.structuredContent is not None:
        return result.structuredContent
    texts = [item.text for item in result.content if item.type == "text"]
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except ValueError:
            return {"text": texts[0]}
    return {"content": [item.model_dump(mode="json") for item in result.content]}


def transient_failure(payload):
    if not isinstance(payload, dict) or payload.get("ok") is not False:
        return False
    error = payload.get("error")
    if not isinstance(error, dict):
        return False
    if error.get("transient") is True:
        return True
    message = str(error.get("message", ""))
    return error.get("code") == "http_error" and bool(re.search(r"\b(429|500|502|503|504)\b", message))


class ExecutionEngine:
    def __init__(self, registry, sessions, logger, events=None, settings=None, approval_handler=None):
        self.registry = registry
        self.sessions = sessions
        self.logger = safe_logger(logger)
        self.events = events or EventManager()
        self.events.attach_logger(self.logger)
        self.settings = settings or load_settings()
        self.approval_handler = approval_handler
        self.attempted = {}
        self.reusable_prior = {}
        self.research = None
        self.document_llm = None
        self.owner_id = None

    def seed_prior(self, steps):
        for sid, step in steps.items():
            if step.get("execution_status") == "completed":
                fingerprint = call_fingerprint(step["server_name"], step["tool_name"],
                                               step["input_arguments"])
                self.attempted[fingerprint] = sid
                if step.get("output_result") is not None:
                    self.reusable_prior[fingerprint] = sid

    def update(self, state, status, **changes):
        state.update(changes, execution_status=status)
        self.logger.step(state)
        self.events.emit("step.status", state["task_id"], step_id=state["step_id"],
            tool_name=state["tool_name"], server_name=state["server_name"], status=status,
            depends_on=state.get("depends_on", []), input_summary=state["input_arguments"],
            output_summary=state["output_result"], duration=state["execution_duration"],
            error_message=state["error_message"])

    async def run_step(self, step, state, outputs):
        task_id, step_id = state["task_id"], state["step_id"]
        started = time.monotonic()
        self.update(state, "running", start_time=utc_now())
        self.events.emit("step.started", task_id, step_id=step_id)
        try:
            arguments = resolve_arguments(step["arguments"], outputs)
            if (self.owner_id and step["server_name"] == "AgentX Documents"
                    and step["tool_name"] in {"create_pdf", "create_excel", "save_report",
                                                "inspect_document", "search_document",
                                                "extract_document_data", "compare_documents_tool"}):
                # The authenticated task owner always overrides any model argument.
                arguments["owner_id"] = self.owner_id
            if self.research and self.research.expected and step["server_name"] == "AgentX Documents" and step["tool_name"] in ("create_pdf", "create_excel"):
                try:
                    rendered = self.research.deliverable(step["tool_name"])
                except ValueError as exc:
                    raise ExecutionError(str(exc)) from None
                arguments = {**arguments, "data" if step["tool_name"] == "create_excel" else "content": rendered}
            tool_info = self.registry.get(step["server_name"], step["tool_name"])
            try:
                validate_tool_arguments(tool_info, arguments)
            except ValueError:
                raise ExecutionError("Resolved tool arguments do not match the MCP schema.")
            fingerprint = call_fingerprint(step["server_name"], step["tool_name"], arguments)
            prior_step_id = self.reusable_prior.get(fingerprint)
            if prior_step_id and prior_step_id in outputs:
                # Clarification follow-ups often regenerate an already completed
                # search. Reuse that recorded MCP output instead of failing or
                # making a duplicate provider request.
                payload = outputs[prior_step_id]
                outputs[step_id] = payload
                if (self.research and step["server_name"] == "AgentX Research"
                        and step["tool_name"] in ("web_search", "extract_webpage")):
                    self.research.observe(step["tool_name"], arguments, payload, step_id, None)
                self.update(state, "completed", input_arguments=arguments, output_result=payload,
                            completion_time=utc_now(), execution_duration=time.monotonic() - started,
                            error_message=None)
                self.events.emit("step.reused", task_id, step_id=step_id, status="completed",
                                 tool_name=step["tool_name"], server_name=step["server_name"],
                                 output_summary=payload, reused_from=prior_step_id)
                return
            if fingerprint in self.attempted:
                raise ExecutionError("Identical tool call already attempted; reuse its recorded output or change the plan.")
            session = self.sessions.get(step["server_name"])
            if session is None:
                raise ExecutionError("MCP server is unavailable.")
            self.update(state, "running", input_arguments=arguments)
            for attempt in range(1, self.settings.max_tool_retries + 2):
                if requires_approval(step["server_name"], step["tool_name"]):
                    if self.approval_handler is None:
                        raise ExecutionError("This action requires explicit user approval.")
                    self.events.emit("approval.requested", task_id, step_id=step_id, status="awaiting_approval")
                    approved = await self.approval_handler(task_id, step_id, step["server_name"],
                                                           step["tool_name"], arguments)
                    if approved is not True:
                        raise ExecutionError("The action was not approved.")
                    self.events.emit("approval.granted", task_id, step_id=step_id, status="running")
                if attempt == 1 and fingerprint in self.attempted:
                    raise ExecutionError("Identical tool call already attempted; reuse its recorded output or change the plan.")
                invocation_id = str(uuid.uuid4())
                self.attempted[fingerprint] = step_id
                self.logger.invocation_start(invocation_id, state, attempt)
                self.events.emit("tool.started", task_id, step_id=step_id,
                                 tool_name=step["tool_name"], server_name=step["server_name"],
                                 status="running", input_summary=arguments, attempt=attempt)
                research_call = self.research and step["server_name"] == "AgentX Research" and step["tool_name"] in ("web_search", "extract_webpage")
                document_call = step["server_name"] == "AgentX Documents" and step["tool_name"] in (
                    "inspect_document", "search_document", "extract_document_data", "compare_documents_tool")
                if document_call:
                    self.events.emit("document.extraction.started", task_id, step_id=step_id,
                                     status="running", tool_name=step["tool_name"])
                    if step["tool_name"] == "search_document":
                        self.events.emit("document.retrieval.started", task_id, step_id=step_id, status="running")
                    elif step["tool_name"] == "compare_documents_tool":
                        self.events.emit("document.comparison.started", task_id, step_id=step_id, status="running")
                if research_call:
                    self.research.invocation_started(step["tool_name"], arguments, step_id)
                call_started = time.monotonic()
                payload = None
                error = None
                retry = False
                try:
                    result = await asyncio.wait_for(
                        session.call_tool(step["tool_name"], arguments=arguments),
                        timeout=self.settings.tool_timeout_seconds)
                    payload = result_payload(result)
                    if result.isError:
                        error = "MCP tool returned an error."
                    elif isinstance(payload, dict) and payload.get("ok") is False:
                        detail = payload.get("error", {})
                        error = str(detail.get("message", "Tool returned a failure.")) if isinstance(detail, dict) else "Tool returned a failure."
                        retry = (transient_failure(payload) and is_retry_safe(step["server_name"], step["tool_name"])
                                 and attempt <= self.settings.max_tool_retries)
                    else:
                        output_schema = self.registry.get(step["server_name"], step["tool_name"]).output_schema
                        if output_schema and not Draft202012Validator(output_schema).is_valid(payload):
                            error = "Invalid tool output: result does not match the MCP schema."
                    if not error and isinstance(payload, dict) and payload.get("ok") and self.document_llm:
                        if step["server_name"] == "AgentX Documents" and step["tool_name"] == "search_document":
                            from services.document_qa import answer_question
                            try:
                                payload["answer"] = await asyncio.to_thread(answer_question,
                                    {"chunks": payload.get("matches", [])}, arguments.get("query", ""),
                                    self.document_llm)
                            except Exception:
                                payload["answer_error"] = "A grounded document answer could not be generated."
                        elif step["server_name"] == "AgentX Documents" and step["tool_name"] == "inspect_document":
                            from services.document_analyzer import analyze_document
                            self.events.emit("document.analysis.started", task_id, status="running")
                            try:
                                payload["analysis"] = await asyncio.to_thread(analyze_document,
                                    {"metadata": payload.get("metadata", {}), "chunks": payload.get("chunks", []),
                                     "errors": payload.get("extraction_errors", [])}, self.document_llm)
                            except Exception:
                                payload["analysis_error"] = "Document analysis could not be completed."
                            self.events.emit("document.analysis.completed", task_id, status="completed",
                                output_summary={"document_id": payload.get("metadata", {}).get("document_id"),
                                                "analysis_available": "analysis" in payload})
                except asyncio.TimeoutError:
                    error = "Tool call timed out. Its outcome may be unknown."
                except asyncio.CancelledError:
                    self.logger.invocation_finish(invocation_id, "failed", None,
                        time.monotonic() - call_started, "Tool call cancelled; outcome may be unknown.")
                    raise
                except Exception:
                    error = "MCP connection failed. The tool outcome may be unknown."
                    self.registry.mark_server_available(step["server_name"], False)
                    try:
                        await asyncio.wait_for(session.send_ping(), timeout=2)
                    except Exception:
                        self.events.server_connection_lost(step["server_name"])
                duration = time.monotonic() - call_started
                if research_call:
                    self.research.observe(step["tool_name"], arguments, payload, step_id, error)
                if (step["server_name"] == "AgentX Documents"
                        and step["tool_name"] in ("create_pdf", "create_excel", "save_report")
                        and not error and isinstance(payload, dict) and payload.get("ok")):
                    self.events.emit("document.report.generated", task_id, step_id=step_id,
                        status="completed", output_summary={"tool_name": step["tool_name"],
                            "bytes_written": payload.get("bytes_written")})
                if document_call:
                    self.events.emit("document.extraction.failed" if error else "document.extraction.completed",
                        task_id, step_id=step_id, status="failed" if error else "completed",
                        tool_name=step["tool_name"], error_message=error,
                        output_summary={"document_id": arguments.get("document_id"),
                            "match_count": len(payload.get("matches", [])) if isinstance(payload, dict) else 0})
                    if step["tool_name"] == "search_document":
                        self.events.emit("document.retrieval.completed", task_id, step_id=step_id,
                            status="failed" if error else "completed",
                            output_summary={"match_count": len(payload.get("matches", [])) if isinstance(payload, dict) else 0})
                    elif step["tool_name"] == "compare_documents_tool":
                        self.events.emit("document.comparison.completed", task_id, step_id=step_id,
                                         status="failed" if error else "completed")
                self.logger.invocation_finish(invocation_id, "failed" if error else "completed",
                                              payload, duration, error)
                if error:
                    self.events.emit("tool.failed", task_id, step_id=step_id, attempt=attempt,
                        status="failed", duration=duration, output_summary=payload, error_message=error)
                    if retry:
                        self.update(state, "retrying", output_result=payload, error_message=error)
                        self.events.emit("retry.started", task_id, step_id=step_id,
                                         status="retrying", attempt=attempt + 1)
                        await asyncio.sleep(min(2 ** (attempt - 1), 8))
                        self.update(state, "running", error_message=None)
                        continue
                    state["output_result"] = payload
                    raise ExecutionError(error)
                self.events.emit("tool.completed", task_id, step_id=step_id, attempt=attempt,
                                 status="completed", duration=duration, output_summary=payload)
                self.events.server_interaction(step["server_name"])
                self.registry.mark_server_available(step["server_name"], True)
                self.reusable_prior[fingerprint] = step_id
                outputs[step_id] = payload
                self.update(state, "completed", output_result=payload, error_message=None,
                            completion_time=utc_now(), execution_duration=time.monotonic() - started)
                return
        except asyncio.CancelledError:
            self.update(state, "failed", error_message="Execution cancelled.",
                        completion_time=utc_now(), execution_duration=time.monotonic() - started)
            raise
        except ExecutionError as exc:
            self.update(state, "failed", error_message=str(exc), completion_time=utc_now(),
                        execution_duration=time.monotonic() - started)
        except (ValueError, TypeError) as exc:
            self.update(state, "failed", error_message="Invalid resolved arguments or output.",
                        completion_time=utc_now(), execution_duration=time.monotonic() - started)

    async def execute_steps(self, plan, prior_steps=None):
        # Revalidate even plans loaded from disk or supplied by another caller.
        raw = {key: value for key, value in plan.items() if key != "task_id"}
        prior_steps = prior_steps or {}
        plan = validate_plan(raw, self.registry, self.settings.max_plan_steps, plan["task_id"], prior_steps)
        if plan["status"] != "ready":
            return {}
        if self.research and any(s["server_name"] == "AgentX Research" and
                                 s["tool_name"] in ("web_search", "extract_webpage") for s in plan["steps"]):
            self.research.expected = True
        states = {}
        outputs = {sid: step["output_result"] for sid, step in prior_steps.items()}
        for step in plan["steps"]:
            state = {"task_id": plan["task_id"], "step_id": step["step_id"],
                     "tool_name": step["tool_name"], "server_name": step["server_name"],
                     "input_arguments": step["arguments"], "output_result": None,
                     "execution_status": "pending", "start_time": None, "completion_time": None,
                     "execution_duration": None, "error_message": None, "depends_on": step["depends_on"]}
            states[step["step_id"]] = state
            self.update(state, "pending")
        pending = {step["step_id"]: step for step in plan["steps"]}
        running = set()
        try:
            while pending or running:
                ready = [step for step in pending.values()
                         if all(dep in prior_steps or states[dep]["execution_status"] in ("completed", "failed", "skipped")
                                for dep in step["depends_on"])]
                for step in ready:
                    state = states[step["step_id"]]
                    if any(dep not in prior_steps and states[dep]["execution_status"] != "completed"
                           for dep in step["depends_on"]):
                        self.update(state, "skipped", error_message="A dependency failed or was skipped.",
                                    completion_time=utc_now())
                    else:
                        running.add(asyncio.create_task(self.run_step(step, state, outputs)))
                    del pending[step["step_id"]]
                if running:
                    done, running = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                elif pending and not ready:
                    raise ExecutionError("No runnable steps remain.")
        finally:
            for task in running:
                task.cancel()
            if running:
                await asyncio.gather(*running, return_exceptions=True)
            for step_id in pending:
                self.update(states[step_id], "skipped", error_message="Execution aborted.",
                            completion_time=utc_now())
        return states

    async def execute_plan(self, plan):
        task_id = plan["task_id"]
        self.logger.task_start(task_id, plan["objective"])
        self.events.emit("task.started", task_id, status="running", objective=plan["objective"])
        try:
            states = await self.execute_steps(plan)
            if plan["status"] == "clarification":
                result = {"status": "clarification", "questions": plan["questions"], "steps": {}}
            else:
                status = "completed" if all(s["execution_status"] == "completed" for s in states.values()) else "failed"
                count = sum(s["execution_status"] == "completed" for s in states.values())
                result = {"status": status, "steps": states,
                          "summary": f"{count} of {len(states)} steps completed."}
            return {"task_id": task_id, **result}
        except BaseException:
            self.logger.task_finish(task_id, "failed", "Execution aborted.")
            self.events.emit("task.completed", task_id, status="failed")
            raise
        finally:
            if "result" in locals():
                self.logger.task_finish(task_id, result["status"], summary=result.get("summary"))
                self.events.emit("task.completed", task_id, status=result["status"])


def rebase_plan(plan, task_id, iteration):
    """Keep step IDs unique across planning rounds, including result references."""
    plan = json.loads(json.dumps(plan))
    plan["task_id"] = task_id
    prefix = f"i{iteration}_"
    local_ids = {step["step_id"] for step in plan["steps"]}

    def rebase_refs(value):
        if is_reference(value):
            source = value["$from_step"]
            return {**value, "$from_step": prefix + source if source in local_ids else source}
        if isinstance(value, dict):
            return {key: rebase_refs(item) for key, item in value.items()}
        if isinstance(value, list):
            return [rebase_refs(item) for item in value]
        return value

    for step in plan["steps"]:
        step["step_id"] = prefix + step["step_id"]
        step["depends_on"] = [prefix + dep if dep in local_ids else dep for dep in step["depends_on"]]
        step["arguments"] = rebase_refs(step["arguments"])
    return plan


async def run_instruction(instruction, registry, sessions, logger, events=None, settings=None, planner=None,
                          task_id=None, approval_handler=None, initial_context=None):
    settings = settings or load_settings()
    planner = planner or Planner(registry)
    events = events or EventManager()
    engine = ExecutionEngine(registry, sessions, logger, events, settings, approval_handler)
    task_id = task_id or str(uuid.uuid4())
    logger = safe_logger(logger)
    events.attach_logger(logger)
    logger.task_start(task_id, instruction)
    events.emit("task.started", task_id, status="running", objective=instruction)
    memory = TaskMemory(logger, task_id)
    engine.research = ResearchEngine(instruction, task_id, memory, events)
    engine.document_llm = planner.llm
    engine.owner_id = initial_context.get("_agentx_user_id") if isinstance(initial_context, dict) else None
    engine.research.expected = bool(re.search(r"\b(research|investigate|sources|web search|fact.check)\b", instruction, re.I))
    memory.record("objective", {"instruction": instruction})
    if initial_context and initial_context.get("documents"):
        memory.record("documents", {"documents": initial_context["documents"], "task_id": task_id})
    corrector = SelfCorrector(registry)
    history, prior_steps = [], {}
    feedback = None
    last_plan_validation_error = None
    status = "failed"
    response = {}
    try:
        if initial_context and initial_context.get("parent_task_id"):
            if memory.db is None:
                raise ExecutionError("Cannot recover the previous task safely.")
            prior_steps = memory.clarification_steps(initial_context["parent_task_id"])
            if prior_steps:
                memory.record("inherited_steps", prior_steps)
                history.append({"iteration": 0, "steps": prior_steps.copy()})
                engine.seed_prior(prior_steps)
        offset = max((int(m.group(1)) for sid in prior_steps
                      if (m := re.match(r"i(\d+)_", sid))), default=0)
        for iteration in range(1, settings.max_execution_iterations + 1):
            public_context = ({key: value for key, value in initial_context.items()
                              if not str(key).startswith("_agentx_")} if isinstance(initial_context, dict) else initial_context)
            context = {"original_instruction": instruction, "history": compact_history(history),
                       "previous_context": public_context, "available_prior_steps": prior_steps,
                       "correction": feedback, "research": engine.research.context() if engine.research.expected else None} if history or initial_context or feedback else None
            events.emit("planning.started", task_id, status="planning")
            try:
                plan = await asyncio.to_thread(planner.plan, instruction, context)
            except PlanValidationError as exc:
                memory.record("plan_rejected", {"iteration": iteration, "error": str(exc), "candidate": exc.candidate})
                plan = corrector.repair_candidate(exc.candidate, settings.max_plan_steps, task_id, prior_steps)
                if plan is None:
                    plan = research_extraction_fallback(exc.candidate, feedback, prior_steps,
                        registry, settings.max_plan_steps, task_id)
                events.emit("issue.detected", task_id, error_message=str(exc), status="invalid")
                if plan is None:
                    if str(exc) == last_plan_validation_error:
                        status = "failed"
                        response = {"error": "Planner repeated the same invalid plan after a correction attempt. Please retry or rephrase the task.",
                                    "steps": history}
                        break
                    last_plan_validation_error = str(exc)
                    feedback = {**(feedback or {}), "plan_validation_error": str(exc),
                        "reason": str(exc),
                        "action": ("Return a ready plan using discovered tools and the observed evidence. "
                                   "Return clarification only when a concrete required value is still missing; "
                                   "never return clarification with an empty questions list. Reuse completed "
                                   "tool outputs and do not invent prices or arithmetic inputs.")}
                    memory.record("correction", {"iteration": iteration, **feedback})
                    events.emit("correction.started", task_id, status="replanning", input_summary=feedback)
                    if iteration < settings.max_execution_iterations:
                        continue
                    status = "iteration_limit"
                    response = {"error": "Maximum planning iterations reached.", "steps": history}
                    break
                feedback = {"reason": str(exc), "action": "Corrected an unambiguous scalar representation."}
                memory.record("correction", {"iteration": iteration, **feedback})
                events.emit("correction.started", task_id, status="correcting", input_summary=feedback)
            plan = rebase_plan(plan, task_id, offset + iteration)
            memory.record("plan", {"iteration": iteration, "plan": plan})
            events.emit("plan.generated", task_id, status=plan["status"], steps=[
                {"step_id": s["step_id"], "tool_name": s["tool_name"], "server_name": s["server_name"]}
                for s in plan["steps"]])
            if feedback:
                events.emit("correction.plan_generated", task_id, status="ready", output_summary=feedback)
                options = {(a["server_name"], a["tool_name"]) for e in feedback.get("errors", [])
                           for a in e.get("alternative_tools", [])}
                for step in plan["steps"]:
                    if (step["server_name"], step["tool_name"]) in options:
                        events.emit("alternative.selected", task_id, step_id=step["step_id"],
                            server_name=step["server_name"], tool_name=step["tool_name"], status="selected")
            if plan["status"] == "clarification":
                await engine.execute_steps(plan, prior_steps)
                status = "clarification"
                response = {"questions": plan["questions"], "steps": history}
                break
            if iteration > 1 or prior_steps:
                events.emit("execution.resumed", task_id, status="running")
            states = await engine.execute_steps(plan, prior_steps)
            memory.record("steps", {"iteration": iteration, "steps": compact_steps(states)})
            history.append({"iteration": iteration, "steps": states})
            prior_steps.update({sid: state for sid, state in states.items()
                                if state["execution_status"] == "completed"})
            events.emit("evaluation.started", task_id, status="evaluating")
            evaluation, checks = await evaluate_task(instruction, history, registry, planner.llm, initial_context,
                engine.research.context() if engine.research.expected else None)
            memory.record("evaluation", {"iteration": iteration, "evaluation": evaluation.model_dump(), "checks": checks})
            events.emit("evaluation.completed", task_id, status=evaluation.quality_status,
                        output_summary=evaluation.model_dump())
            for issue in checks["issues"]:
                events.emit("issue.detected", task_id, status="detected", output_summary=issue)
            decision = corrector.decide(evaluation, history, instruction, initial_context)
            if decision.action == "complete":
                status = "completed"
                response = {"summary": evaluation.summary or "The objective was completed.",
                            "steps": history, "evaluation": evaluation.model_dump()}
                break
            if decision.action == "clarification":
                status = "clarification"
                response = {"questions": decision.questions, "steps": history, "evaluation": evaluation.model_dump()}
                break
            if decision.action == "stop":
                status = "failed" if any(s["execution_status"] == "failed" for s in states.values()) else "incomplete"
                response = {"error": decision.reason, "steps": history, "evaluation": evaluation.model_dump()}
                break
            feedback = {**decision.as_dict(),
                        "evidence_issues": checks.get("issues", []),
                        "missing_information": evaluation.missing_information,
                        "evaluation_status": evaluation.quality_status,
                        "action": ("Use discovered tools to resolve the listed evidence gaps and reuse completed "
                                   "outputs. Ask the user only for a concrete unanswered required value; if none "
                                   "is missing, return a ready plan instead of clarification.")}
            memory.record("correction", {"iteration": iteration, **feedback})
            events.emit("correction.started", task_id, status="replanning", input_summary=feedback)
        else:
            status = "incomplete"
            last_assessment = evaluation.model_dump()
            summary = evaluation.summary.strip() if evaluation.summary else ""
            if not summary:
                summary = "AgentX collected partial results but could not verify every requested detail."
            gaps = list(dict.fromkeys(evaluation.missing_information + evaluation.detected_issues))
            if gaps:
                summary += "\n\nStill unverified: " + "; ".join(gaps)
            response = {"summary": summary, "steps": history, "evaluation": last_assessment,
                        "incomplete": True, "iteration_limit_reached": True}
        if response.get("iteration_limit_reached"):
            events.emit("iterations.exhausted", task_id, status="iteration_limit")
    except (ValueError, LLMError, ExecutionError, EvaluationError) as exc:
        status = "failed"
        response = {"error": str(exc), "steps": history}
    except BaseException:
        logger.task_finish(task_id, "failed", "Execution aborted.")
        memory.record("final", {"status": "failed", "error": "Execution aborted."})
        events.emit("task.completed", task_id, status="failed")
        raise
    logger.task_finish(task_id, status, response.get("error"), response.get("summary"))
    if engine.research.started:
        response["research_report"] = engine.research.finish()
    memory.record("final", {"status": status, "summary": response.get("summary"), "error": response.get("error")})
    events.emit("task.completed", task_id, status=status, output_summary=response.get("summary"),
                error_message=response.get("error"))
    return {"task_id": task_id, "status": status, **response}


async def execute_saved_plan(plan, logger, events=None):
    logger = safe_logger(logger)
    events = events or EventManager()
    events.attach_logger(logger)
    async with connected_servers(events=events) as connections:
        if connections.errors:
            raise ExecutionError("MCP discovery failed for: " + ", ".join(connections.errors))
        engine = ExecutionEngine(connections.registry, connections.sessions, logger, events)
        return await engine.execute_plan(plan)


async def execute_instruction(instruction, logger, events=None, *, task_id=None,
                              approval_handler=None, initial_context=None):
    logger = safe_logger(logger)
    events = events or EventManager()
    events.attach_logger(logger)
    context = dict(initial_context) if isinstance(initial_context, dict) else {}
    owner_id = context.get("_agentx_user_id") or "local-user"
    memory_store = None
    try:
        # Load .env before selecting local/production memory and its database URL.
        load_settings()
        from services.memory_store import get_memory_store
        memory_store = get_memory_store()
        context["saved_memory"] = memory_store.retrieve_context(owner_id, instruction)
        memory_store.append_conversation(owner_id, "user", instruction, task_id)
    except Exception:
        from monitoring.event_manager import monitoring_warning
        monitoring_warning()
        memory_store = None
    try:
        async with connected_servers(events=events) as connections:
            if connections.errors:
                raise ExecutionError("MCP discovery failed for: " + ", ".join(connections.errors))
            result = await run_instruction(instruction, connections.registry, connections.sessions, logger, events,
                task_id=task_id, approval_handler=approval_handler, initial_context=context)
    except BaseException as exc:
        if memory_store:
            try:
                memory_store.append_conversation(owner_id, "assistant",
                    "Task failed: " + str(exc)[:2_000], task_id)
            except Exception:
                pass
        raise
    if memory_store:
        try:
            summary = result.get("summary") or result.get("error") or (
                "Clarification requested." if result.get("status") == "clarification" else
                "Task ended with status " + str(result.get("status", "unknown")))
            memory_store.append_conversation(owner_id, "assistant", str(summary), result.get("task_id", task_id))
            memory_store.save_task_summary(owner_id, result.get("task_id", task_id), instruction,
                                           str(summary), result.get("status"))
        except Exception:
            from monitoring.event_manager import monitoring_warning
            monitoring_warning()
    return result


def main():
    parser = argparse.ArgumentParser(description="Execute an AgentX instruction or saved plan.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--instruction")
    group.add_argument("--plan-file", type=Path)
    args = parser.parse_args()
    logger = safe_logger()
    try:
        if args.plan_file:
            plan = json.loads(args.plan_file.read_text(encoding="utf-8"))
            result = asyncio.run(execute_saved_plan(plan, logger))
        else:
            result = asyncio.run(execute_instruction(args.instruction, logger))
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if result["status"] in ("failed", "iteration_limit"):
            raise SystemExit(1)
    except (ValueError, KeyError, OSError, ExecutionError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}))
        raise SystemExit(1) from None
    finally:
        logger.close()


if __name__ == "__main__":
    main()

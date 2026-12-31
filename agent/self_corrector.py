"""Bounded correction decisions and conservative plan repairs."""

import math
import re
from dataclasses import dataclass, field

from jsonschema import Draft202012Validator

from .error_classifier import classify_error
from .planner import (has_total_budget, is_budget_allocation_question,
                      is_numeric_expression, is_reference, validate_plan)


@dataclass
class Correction:
    action: str
    reason: str
    questions: list[str] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)

    def as_dict(self):
        return vars(self)


class SelfCorrector:
    def __init__(self, registry):
        self.registry = registry

    def decide(self, evaluation, history, objective="", previous_context=None):
        if evaluation.task_completed:
            return Correction("complete", "The objective is supported by the recorded evidence.")
        questions = list(evaluation.questions)
        context = previous_context if isinstance(previous_context, dict) else {}
        answer = str(context.get("clarification_answer", ""))
        known = (str(objective) + " " + answer).casefold()
        no_preference = bool(re.search(r"\bno\s+(?:\w+\s+){0,2}preference\b|\bany\s+is\s+fine\b", known))
        budget_hotels = "budget" in known and bool(re.search(r"\bhotels?\b|\baccommodation\b", known))
        has_return_date = bool(re.search(
            r"\b(?:20\d{2}-\d{2}-\d{2}|\d{1,2}\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+20\d{2})\b",
            answer, re.I))
        has_stated_budget = bool(re.search(r"(?:INR|₹|rupees?)\s*\d[\d,]*(?:\.\d+)?|\b\d[\d,]*\s*(?:INR|rupees?)\b",
                                           known, re.I))
        if no_preference:
            questions = [q for q in questions if not re.search(
                r"preference|activity|activities|itinerary|hotel choice", q, re.I)]
        if budget_hotels:
            questions = [q for q in questions if not re.search(
                r"specific hotel|which hotel|hotel choice|accommodation choice|choose a hotel|"
                r"how much.*(?:hotel|accommodation)|(?:hotel|accommodation).*(?:budget|spend|allocate)|"
                r"budget.*(?:hotel|accommodation)|preferred.*accommodation|accommodation type|"
                r"hotel style|hotel area|where.*stay|stay.*area|preferred neighborhood|"
                r"which (?:area|neighborhood)|specific areas?", q, re.I)]
        if has_total_budget(objective, context):
            questions = [q for q in questions if not is_budget_allocation_question(q)]
        if any(tool["server_name"] == "AgentX Travel" and tool["tool_name"] == "search_flights"
               for tool in self.registry.list_tools()):
            questions = [q for q in questions if not re.search(
                r"preferred flight|which flight|choose.*flight|select.*flight|flight option to summarize", q, re.I)]
        questions = [q for q in questions if not re.search(
            r"exchange rate|currency conversion|convert.*(?:inr|usd|aed)|(?:inr|usd|aed).*rate", q, re.I)]
        if has_return_date:
            questions = [q for q in questions if not re.search(r"return date|when.*return|date.*return", q, re.I)]
        if has_stated_budget:
            questions = [q for q in questions if not re.search(
                r"confirm.*budget|budget.*confirm|total budget.*trip|budget.*all expenses", q, re.I)]
        if questions:
            return Correction("clarification", "Additional user information is required.", questions)
        latest = history[-1].get("steps", {}) if history else {}
        errors = []
        for step in latest.values():
            if step.get("execution_status") not in ("failed", "skipped"):
                continue
            decision = classify_error(step, registry=self.registry, server=step.get("server_name"),
                                      tool=step.get("tool_name"))
            errors.append({"step_id": step["step_id"], "server_name": step.get("server_name"),
                           "tool_name": step.get("tool_name"), **decision.as_dict()})
        source_failures = [error for error in errors
                           if error["code"] in ("source_access_denied", "source_rate_limited")]
        extracted_source_exists = any(
            step.get("execution_status") == "completed"
            and step.get("server_name") == "AgentX Research"
            and step.get("tool_name") == "extract_webpage"
            and isinstance(step.get("output_result"), dict)
            and isinstance(step["output_result"].get("text"), str)
            and bool(step["output_result"]["text"].strip())
            for iteration in history for step in (iteration.get("steps", {}) or {}).values()
        )
        if source_failures and not extracted_source_exists:
            return Correction("replan", "Some source sites denied or rate-limited extraction. Try other real search result URLs.",
                              errors=source_failures)
        if extracted_source_exists:
            errors = [error for error in errors if error not in source_failures]
        if any(e["code"] == "approval_required" for e in errors):
            return Correction("stop", "An action requires explicit approval.", errors=errors)
        credential_errors = [e for e in errors
                             if e["code"] in ("authentication_error", "missing_credentials")
                             and not e["alternative_tools"]]
        if credential_errors:
            failed = credential_errors[0]
            if failed.get("server_name") == "AgentX Travel" and failed.get("tool_name") == "search_flights":
                message = ("SerpApi rejected SERPAPI_KEY. Update the key in your private .env file and retry."
                           if failed["code"] == "authentication_error" else
                           "SERPAPI_KEY is missing. Add it to your private .env file and retry flight search.")
            elif failed.get("server_name") == "AgentX Travel" and failed.get("tool_name") == "get_airline_details":
                message = ("Amadeus rejected its configured credentials. Verify AMADEUS_CLIENT_ID and "
                           "AMADEUS_CLIENT_SECRET and retry."
                           if failed["code"] == "authentication_error" else
                           "Configure AMADEUS_CLIENT_ID and AMADEUS_CLIENT_SECRET to use airline lookup.")
            else:
                message = "The tool provider credentials need attention before this action can continue."
            return Correction("stop", message, errors=errors)
        if any(not (e["argument_correction"] or e["alternative_tools"] or e["retry_safe"])
               and e["code"] != "dependency_failure" for e in errors):
            return Correction("stop", "The failed action cannot be safely retried or replaced.", errors=errors)
        if evaluation.quality_status == "blocked":
            return Correction("stop", "The objective is blocked by missing information or capability.", errors=errors)
        return Correction("replan", evaluation.recommended_next_action or "Resolve the recorded issues.", errors=errors)

    def repair_candidate(self, candidate, max_steps, task_id, prior_ids=()):
        """Repair unambiguous server/argument mismatches, then validate the whole plan."""
        if not isinstance(candidate, dict) or not isinstance(candidate.get("steps"), list):
            return None
        import copy
        repaired = copy.deepcopy(candidate)
        changed = False
        try:
            for step in list(repaired["steps"]):
                if (step.get("server_name") == "AgentX Utilities" and step.get("tool_name") == "calculate"
                        and not is_numeric_expression((step.get("arguments") or {}).get("expression"))):
                    dependents = [other for other in repaired["steps"] if other is not step
                                  and step.get("step_id") in other.get("depends_on", [])]
                    if dependents or len(repaired["steps"]) <= 1:
                        return None
                    repaired["steps"].remove(step)
                    changed = True
            for step in repaired["steps"]:
                try:
                    tool = self.registry.get(step["server_name"], step["tool_name"])
                except ValueError:
                    matches = [item for item in self.registry.list_tools()
                               if item["tool_name"] == step.get("tool_name")]
                    if len(matches) != 1:
                        return None
                    step["server_name"] = matches[0]["server_name"]
                    tool = self.registry.get(step["server_name"], step["tool_name"])
                    changed = True
                schema = tool.input_schema
                args = step["arguments"]
                if not isinstance(args, dict):
                    return None
                for key, value in args.items():
                    if not isinstance(value, str) or is_reference(value):
                        continue
                    kind = schema.get("properties", {}).get(key, {}).get("type")
                    if kind == "integer" and re.fullmatch(r"-?(0|[1-9][0-9]*)", value):
                        args[key] = int(value)
                    elif kind == "number" and re.fullmatch(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?", value):
                        number = float(value)
                        if not math.isfinite(number):
                            continue
                        args[key] = number
                    elif kind == "boolean" and value.lower() in ("true", "false"):
                        args[key] = value.lower() == "true"
                    else:
                        continue
                    changed = True
            for step in list(repaired["steps"]):
                if (step.get("server_name") == "AgentX Utilities" and step.get("tool_name") == "calculate"
                        and not is_numeric_expression((step.get("arguments") or {}).get("expression"))):
                    dependents = [other for other in repaired["steps"] if other is not step
                                  and step.get("step_id") in other.get("depends_on", [])]
                    if dependents or len(repaired["steps"]) <= 1:
                        return None
                    repaired["steps"].remove(step)
                    changed = True
            if changed:
                return validate_plan(repaired, self.registry, max_steps, task_id, prior_ids)
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
        return None

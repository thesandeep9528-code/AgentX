"""Bounded correction decisions and conservative plan repairs."""

import math
import re
from dataclasses import dataclass, field

from jsonschema import Draft202012Validator

from .error_classifier import classify_error
from .planner import is_reference, validate_plan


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

    def decide(self, evaluation, history):
        if evaluation.task_completed:
            return Correction("complete", "The objective is supported by the recorded evidence.")
        if evaluation.questions:
            return Correction("clarification", "Additional user information is required.", evaluation.questions)
        latest = history[-1].get("steps", {}) if history else {}
        errors = []
        for step in latest.values():
            if step.get("execution_status") not in ("failed", "skipped"):
                continue
            decision = classify_error(step, registry=self.registry, server=step.get("server_name"),
                                      tool=step.get("tool_name"))
            errors.append({"step_id": step["step_id"], "server_name": step.get("server_name"),
                           "tool_name": step.get("tool_name"), **decision.as_dict()})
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
        """Coerce unambiguous scalar representations only, then validate the whole plan."""
        if not isinstance(candidate, dict) or not isinstance(candidate.get("steps"), list):
            return None
        import copy
        repaired = copy.deepcopy(candidate)
        changed = False
        try:
            for step in repaired["steps"]:
                schema = self.registry.get(step["server_name"], step["tool_name"]).input_schema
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
            if changed:
                return validate_plan(repaired, self.registry, max_steps, task_id, prior_ids)
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
        return None

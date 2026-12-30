"""Local utility tools."""

import ast
import json
import math
import operator
from datetime import datetime

from mcp.server.fastmcp import FastMCP

from .common import failure, success

mcp = FastMCP("AgentX Utilities")
OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
             ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
             ast.Mod: operator.mod, ast.Pow: operator.pow}


def evaluate(node):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        value = node.value
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = evaluate(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
    elif isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
        left, right = evaluate(node.left), evaluate(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 10 or abs(left) > 1e6):
            raise ValueError
        value = OPERATORS[type(node.op)](left, right)
    else:
        raise ValueError
    if not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > 1e100:
        raise ValueError
    return value


@mcp.tool(structured_output=True, description="Evaluate bounded arithmetic using numbers and + - * / // % ** parentheses.")
def calculate(expression: str) -> dict[str, object]:
    if not expression.strip() or len(expression) > 200:
        return failure("invalid_expression", "Expression must contain 1–200 characters.")
    try:
        tree = ast.parse(expression, mode="eval")
        if sum(1 for _ in ast.walk(tree)) > 60:
            raise ValueError
        return success(result=evaluate(tree.body))
    except (ValueError, SyntaxError, ArithmeticError, RecursionError):
        return failure("invalid_expression", "Invalid or out-of-range arithmetic expression.")


@mcp.tool(structured_output=True, description="Return the current local date and time with timezone offset.")
def get_current_date() -> dict[str, object]:
    now = datetime.now().astimezone()
    return success(date=now.date().isoformat(), datetime=now.isoformat())


@mcp.tool(structured_output=True, description="Format supplied JSON data as indented JSON text.")
def format_data(data: dict | list) -> dict[str, object]:
    try:
        return success(formatted=json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return failure("invalid_data", "Data must be valid JSON.")


if __name__ == "__main__":
    mcp.run(transport="stdio")

"""Generate local reports within the project reports directory."""

import io
import re
from pathlib import Path
from xml.sax.saxutils import escape

from mcp.server.fastmcp import FastMCP
from openpyxl import Workbook
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from .common import failure, success

mcp = FastMCP("AgentX Documents")
REPORTS = Path(__file__).resolve().parent.parent / "generated_reports"


def save_bytes(filename: str, extension: str, data: bytes) -> dict[str, object]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,119}", filename):
        return failure("invalid_filename", "Use a simple filename without directories.")
    if not filename.lower().endswith(extension):
        filename += extension
    if filename.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        return failure("invalid_filename", "Reserved filename.")
    try:
        if REPORTS.is_symlink():
            return failure("invalid_path", "Reports directory cannot be a symbolic link.")
        REPORTS.mkdir(parents=True, exist_ok=True)
        target = REPORTS / filename
        if target.resolve().parent != REPORTS.resolve():
            return failure("invalid_path", "File must be inside the reports directory.")
        with target.open("xb") as file:
            file.write(data)
        return success(path=str(target), bytes_written=len(data))
    except FileExistsError:
        return failure("file_exists", "Choose a new filename.")
    except OSError:
        return failure("write_error", "Unable to save the report.")


@mcp.tool(structured_output=True, description="Create a PDF report from plain text inside generated_reports.")
def create_pdf(content: str, filename: str) -> dict[str, object]:
    if not content.strip() or len(content) > 100_000:
        return failure("invalid_content", "Provide 1–100,000 characters.")
    try:
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer)
        style = getSampleStyleSheet()["BodyText"]
        paragraphs = []
        for line in content.splitlines():
            paragraphs.append(Paragraph(escape(line) or "&#160;", style))
            paragraphs.append(Spacer(1, 6))
        doc.build(paragraphs)
        return save_bytes(filename, ".pdf", buffer.getvalue())
    except Exception:
        return failure("pdf_error", "Unable to generate the PDF.")


@mcp.tool(structured_output=True, description="Create an Excel workbook from a list of rows of scalar values.")
def create_excel(data: list[list[str | int | float | bool | None]], filename: str) -> dict[str, object]:
    if not data or len(data) > 10000 or any(len(row) > 256 for row in data):
        return failure("invalid_data", "Provide up to 10,000 rows and 256 columns.")
    try:
        workbook = Workbook()
        for row in data:
            # Treat formula-like input as text when Excel opens the workbook.
            workbook.active.append(["'" + cell if isinstance(cell, str) and cell.startswith(("=", "+", "-", "@", "\t", "\r")) else cell for cell in row])
        buffer = io.BytesIO()
        workbook.save(buffer)
        return save_bytes(filename, ".xlsx", buffer.getvalue())
    except Exception:
        return failure("excel_error", "Unable to generate the workbook.")


@mcp.tool(structured_output=True, description="Save a plain-text report inside generated_reports.")
def save_report(content: str, filename: str) -> dict[str, object]:
    if not content.strip() or len(content) > 100_000:
        return failure("invalid_content", "Provide 1–100,000 characters.")
    return save_bytes(filename, ".txt", content.encode("utf-8"))


if __name__ == "__main__":
    mcp.run(transport="stdio")

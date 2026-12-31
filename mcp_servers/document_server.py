"""Generate local reports within the project reports directory."""

import io
import os
import re
from pathlib import Path
from xml.sax.saxutils import escape

from mcp.server.fastmcp import FastMCP
from openpyxl import Workbook
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from .common import failure, success
from services.document_processor import (DocumentProcessingError, extract_document,
    task_document_path, retrieve_chunks)
from services.document_comparator import compare_documents

mcp = FastMCP("AgentX Documents")
REPORTS = Path(__file__).resolve().parent.parent / "generated_reports"


def save_bytes(filename: str, extension: str, data: bytes, owner_id: str | None = None) -> dict[str, object]:
    if owner_id is not None and not re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", owner_id):
        return failure("invalid_owner", "Authenticated owner identifier is invalid.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,119}", filename):
        return failure("invalid_filename", "Use a simple filename without directories.")
    if not filename.lower().endswith(extension):
        filename += extension
    if filename.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        return failure("invalid_filename", "Reserved filename.")
    try:
        production = os.getenv("VERCEL") == "1" or os.getenv("AGENTX_ENV") == "production"
        backend = os.getenv("AGENTX_STORAGE_BACKEND", "local").lower()
        if production or backend != "local":
            if not owner_id or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", owner_id):
                return failure("ownership_required", "Authenticated file ownership is required.")
            from services.storage_interface import create_storage
            storage = create_storage()
            key = owner_id + "/" + filename
            if storage.get("reports", key) is not None:
                return failure("file_exists", "Choose a new filename.")
            storage.put("reports", key, data, "application/octet-stream")
            return success(path="storage://" + key, bytes_written=len(data))
        owner_directory = REPORTS / owner_id if owner_id else REPORTS
        if REPORTS.is_symlink() or owner_directory.is_symlink():
            return failure("invalid_path", "Reports directory cannot be a symbolic link.")
        owner_directory.mkdir(parents=True, exist_ok=True)
        target = owner_directory / filename
        if (owner_directory.is_symlink() or target.resolve().parent != owner_directory.resolve()
                or (owner_id and owner_directory.resolve().parent != REPORTS.resolve())):
            return failure("invalid_path", "File must be inside the reports directory.")
        with target.open("xb") as file:
            file.write(data)
        return success(path=str(target), bytes_written=len(data))
    except FileExistsError:
        return failure("file_exists", "Choose a new filename.")
    except (RuntimeError, ValueError):
        return failure("storage_unavailable", "Configured report storage is unavailable.")
    except OSError:
        return failure("write_error", "Unable to save the report.")
    except Exception:
        return failure("storage_error", "Unable to save the report.")


@mcp.tool(structured_output=True, description="Create a PDF report from plain text inside generated_reports.")
def create_pdf(content: str, filename: str, owner_id: str | None = None) -> dict[str, object]:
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
        return save_bytes(filename, ".pdf", buffer.getvalue(), owner_id)
    except Exception:
        return failure("pdf_error", "Unable to generate the PDF.")


@mcp.tool(structured_output=True, description="Create an Excel workbook from a list of rows of scalar values.")
def create_excel(data: list[list[str | int | float | bool | None]], filename: str,
                 owner_id: str | None = None) -> dict[str, object]:
    if not data or len(data) > 10000 or any(len(row) > 256 for row in data):
        return failure("invalid_data", "Provide up to 10,000 rows and 256 columns.")
    try:
        workbook = Workbook()
        for row in data:
            # Treat formula-like input as text when Excel opens the workbook.
            workbook.active.append(["'" + cell if isinstance(cell, str) and cell.startswith(("=", "+", "-", "@", "\t", "\r")) else cell for cell in row])
        buffer = io.BytesIO()
        workbook.save(buffer)
        return save_bytes(filename, ".xlsx", buffer.getvalue(), owner_id)
    except Exception:
        return failure("excel_error", "Unable to generate the workbook.")


@mcp.tool(structured_output=True, description="Save a plain-text report inside generated_reports.")
def save_report(content: str, filename: str, owner_id: str | None = None) -> dict[str, object]:
    if not content.strip() or len(content) > 100_000:
        return failure("invalid_content", "Provide 1–100,000 characters.")
    return save_bytes(filename, ".txt", content.encode("utf-8"), owner_id)


def load_document(task_id, document_id, owner_id=None):
    with task_document_path(task_id, document_id, owner_id=owner_id) as path:
        document = extract_document(path)
        filename = path.name
    document["metadata"]["document_id"] = document_id
    document["metadata"]["task_id"] = task_id
    document["metadata"]["source_filename"] = filename
    return document


@mcp.tool(structured_output=True, description="Inspect a task-owned uploaded PDF, DOCX, TXT, CSV, XLSX, PPTX or JSON. Returns actual extracted text chunks, locations and table metadata.")
def inspect_document(task_id: str, document_id: str, owner_id: str | None = None) -> dict[str, object]:
    try:
        document = load_document(task_id, document_id, owner_id)
        chunks = document["chunks"]
        # Keep the structured MCP response bounded. Additional pages remain retrievable.
        excerpts = [{"location": c["location"], "text": c["text"]} for c in chunks[:20]]
        return success(metadata=document["metadata"], chunks=excerpts, total_chunks=len(chunks),
                       tables=[{"location": t["location"], "row_count": len(t["rows"]),
                                "preview": t["rows"][:20]} for t in document["tables"]],
                       extraction_errors=document["errors"], truncated=len(chunks) > 20)
    except (DocumentProcessingError, OSError, ValueError) as exc:
        return failure("document_processing_error", str(exc)[:300])


@mcp.tool(structured_output=True, description="Retrieve relevant extracted passages from one uploaded task document for document question answering.")
def search_document(task_id: str, document_id: str, query: str, limit: int = 6,
                    owner_id: str | None = None) -> dict[str, object]:
    if not query.strip() or len(query) > 1000 or not 1 <= limit <= 10:
        return failure("invalid_query", "Provide a query of up to 1000 characters and a limit from 1 to 10.")
    try:
        document = load_document(task_id, document_id, owner_id)
        matches = retrieve_chunks(document, query, limit)
        return success(document_id=document_id, filename=document["metadata"]["filename"],
                       matches=matches, found=bool(matches), extraction_errors=document["errors"])
    except (DocumentProcessingError, OSError, ValueError) as exc:
        return failure("document_processing_error", str(exc)[:300])


@mcp.tool(structured_output=True, description="Extract actual rows and sheet/table locations from an uploaded CSV, XLSX, DOCX or PPTX.")
def extract_document_data(task_id: str, document_id: str, owner_id: str | None = None) -> dict[str, object]:
    try:
        document = load_document(task_id, document_id, owner_id)
        tables = [{"location": table["location"], "rows": table["rows"][:200],
                   "total_rows": len(table["rows"])} for table in document["tables"]]
        return success(document_id=document_id, filename=document["metadata"]["filename"],
                       tables=tables, extraction_errors=document["errors"])
    except (DocumentProcessingError, OSError, ValueError) as exc:
        return failure("document_processing_error", str(exc)[:300])


@mcp.tool(structured_output=True, description="Compare extracted sections and tables from at least two uploaded documents belonging to the same task.")
def compare_documents_tool(task_id: str, document_ids: list[str], owner_id: str | None = None) -> dict[str, object]:
    if not 2 <= len(document_ids) <= 10 or len(set(document_ids)) != len(document_ids):
        return failure("invalid_documents", "Provide two to ten distinct document IDs.")
    try:
        documents = [load_document(task_id, document_id, owner_id) for document_id in document_ids]
        result = compare_documents(documents)
        return success(comparisons=result["comparisons"], limitations=result["limitations"],
                       method=result["method"])
    except (DocumentProcessingError, OSError, ValueError) as exc:
        return failure("document_processing_error", str(exc)[:300])


if __name__ == "__main__":
    mcp.run(transport="stdio")

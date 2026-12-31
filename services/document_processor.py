"""Extract evidence and location metadata from bounded document uploads."""

import csv
import hashlib
import json
import os
import re
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pymupdf as fitz
import pandas as pd
from config import load_settings
from docx import Document
from pptx import Presentation

ROOT = Path(__file__).resolve().parents[1] / "database" / "uploads"
SUPPORTED = {".pdf", ".docx", ".txt", ".csv", ".xlsx", ".pptx", ".json"}
MAX_FILE_BYTES = 20 * 1024 * 1024
CHUNK_SIZE = 4000
CHUNK_OVERLAP = 400
ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
TASK_PATTERN = re.compile(r"^(?:[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


class DocumentProcessingError(ValueError):
    pass


def safe_path(task_id, document_id):
    if not TASK_PATTERN.fullmatch(str(task_id)) or not ID_PATTERN.fullmatch(str(document_id)):
        raise DocumentProcessingError("Invalid document reference.")
    directory = ROOT / task_id
    target = directory / document_id
    if ROOT.is_symlink() or directory.is_symlink() or target.is_symlink():
        raise DocumentProcessingError("Unsafe document path.")
    try:
        if target.resolve().parent != directory.resolve():
            raise DocumentProcessingError("Document reference is outside its task.")
    except OSError:
        raise DocumentProcessingError("Document is unavailable.") from None
    return target


def store_upload(task_id, filename, raw, owner_id=None):
    if (not isinstance(filename, str) or not filename or len(filename) > 255
            or any(char in filename for char in ("/", "\\", "\x00"))
            or any(ord(char) < 32 for char in filename)):
        raise DocumentProcessingError("Invalid upload filename.")
    extension = Path(filename).suffix.lower()
    if extension not in SUPPORTED:
        raise DocumentProcessingError(f"Unsupported file type: {extension or 'unknown'}.")
    max_bytes = load_settings().max_document_size_mb * 1024 * 1024
    if not isinstance(raw, bytes) or not raw or len(raw) > max_bytes:
        raise DocumentProcessingError(f"File must contain 1 byte to {max_bytes // (1024 * 1024)} MB.")
    document_id = os.urandom(16).hex()
    if not TASK_PATTERN.fullmatch(str(task_id)):
        raise DocumentProcessingError("Invalid task upload directory.")
    external = _external_storage()
    if owner_id and not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", owner_id):
        raise DocumentProcessingError("Invalid authenticated owner.")
    directory = ROOT / owner_id / str(task_id) if owner_id else ROOT / str(task_id)
    path = None
    try:
        if external:
            if not owner_id:
                raise DocumentProcessingError("Authenticated file ownership is required.")
            object_key = f"{owner_id}/{task_id}/{document_id}{extension}"
            with tempfile.NamedTemporaryFile(suffix=extension, delete=False) as handle:
                path = Path(handle.name)
                handle.write(raw)
            extract_document(path)
            external.put("uploads", object_key, raw,
                         "application/octet-stream")
            external.put_record("upload_metadata", f"{task_id}/{document_id}",
                                json.dumps({"filename": Path(filename).name, "extension": extension,
                                            "size_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                                            "owner_id": owner_id}).encode())
        else:
            owner_directory = ROOT / owner_id if owner_id else ROOT
            if ROOT.is_symlink() or owner_directory.is_symlink() or directory.is_symlink():
                raise DocumentProcessingError("Invalid task upload directory.")
            directory.mkdir(parents=True, exist_ok=True)
            if (owner_directory.is_symlink() or directory.is_symlink()
                    or directory.resolve().parent != owner_directory.resolve()):
                raise DocumentProcessingError("Invalid task upload directory.")
            path = directory / (document_id + extension)
            with path.open("xb") as handle:
                handle.write(raw)
            extract_document(path)
    except DocumentProcessingError:
        if path:
            path.unlink(missing_ok=True)
        raise
    except Exception:
        if path:
            path.unlink(missing_ok=True)
        raise DocumentProcessingError("Uploaded document is corrupt or could not be extracted.") from None
    finally:
        if external and path:
            path.unlink(missing_ok=True)
    digest = hashlib.sha256(raw).hexdigest()
    return {"document_id": document_id, "filename": Path(filename).name,
            "extension": extension, "size_bytes": len(raw), "sha256": digest}


def _validate_actual(path, ext):
    with path.open("rb") as f:
        head = f.read(8)
    if ext == ".pdf" and not head.startswith(b"%PDF-"):
        raise DocumentProcessingError("File extension does not match PDF content.")
    if ext in {".docx", ".xlsx", ".pptx"}:
        try:
            with zipfile.ZipFile(path) as z:
                names = set(z.namelist())
                if sum(info.file_size for info in z.infolist()) > 100 * 1024 * 1024:
                    raise DocumentProcessingError("Office document expands beyond the 100 MB limit.")
                marker = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml",
                          ".pptx": "ppt/presentation.xml"}[ext]
                if marker not in names:
                    raise DocumentProcessingError("File extension does not match Office document content.")
                if any(Path(name).is_absolute() or ".." in Path(name).parts for name in names):
                    raise DocumentProcessingError("Unsafe archive entry.")
        except zipfile.BadZipFile:
            raise DocumentProcessingError("Corrupted Office document.") from None
    if ext in {".txt", ".csv", ".json"}:
        try:
            path.read_text(encoding="utf-8-sig")
        except UnicodeError:
            raise DocumentProcessingError("Text file must use UTF-8 encoding.") from None


def chunks_for(text, location, chunk_size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    if not 100 <= chunk_size <= 20000 or not 0 <= overlap < chunk_size:
        raise ValueError("Invalid chunk configuration.")
    chunks, start = [], 0
    while start < len(text):
        end = min(start + chunk_size, len(text))
        if end < len(text):
            boundary = text.rfind(" ", start + chunk_size // 2, end)
            if boundary > start:
                end = boundary
        excerpt = text[start:end].strip()
        if excerpt:
            chunks.append({"text": excerpt, "location": dict(location), "start": start, "end": end})
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return chunks


def _extract_document(path, chunk_size=None, overlap=None):
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in SUPPORTED:
        raise DocumentProcessingError("Unsupported file type.")
    settings = load_settings()
    max_bytes = settings.max_document_size_mb * 1024 * 1024
    if path.stat().st_size > max_bytes:
        raise DocumentProcessingError(f"Document exceeds the {settings.max_document_size_mb} MB limit.")
    chunk_size = settings.document_chunk_size if chunk_size is None else chunk_size
    overlap = settings.document_chunk_overlap if overlap is None else overlap
    _validate_actual(path, ext)
    sections, tables, errors = [], [], []
    metadata = {"filename": path.name, "format": ext[1:]}
    if ext == ".pdf":
        with fitz.open(path) as pdf:
            metadata.update(pdf.metadata or {})
            for number, page in enumerate(pdf, 1):
                sections.append({"text": page.get_text("text"), "location": {"page": number}})
    elif ext == ".docx":
        doc = Document(path)
        metadata["core_properties"] = {"title": doc.core_properties.title, "author": doc.core_properties.author}
        section_name, paragraphs = "Introduction", []
        for paragraph in doc.paragraphs:
            if paragraph.style and paragraph.style.name.lower().startswith("heading") and paragraph.text.strip():
                if paragraphs:
                    sections.append({"text": "\n".join(paragraphs), "location": {"section": section_name}})
                section_name, paragraphs = paragraph.text.strip(), [paragraph.text.strip()]
            else:
                paragraphs.append(paragraph.text)
        if paragraphs:
            sections.append({"text": "\n".join(paragraphs), "location": {"section": section_name}})
        for i, table in enumerate(doc.tables, 1):
            rows = [[cell.text for cell in row.cells] for row in table.rows]
            tables.append({"location": {"table": i}, "rows": rows})
            sections.append({"text": "\n".join(" | ".join(row) for row in rows),
                             "location": {"table": i}})
    elif ext == ".pptx":
        deck = Presentation(path)
        for number, slide in enumerate(deck.slides, 1):
            text = "\n".join(shape.text for shape in slide.shapes if getattr(shape, "has_text_frame", False))
            sections.append({"text": text, "location": {"slide": number}})
            for shape in slide.shapes:
                if getattr(shape, "has_table", False):
                    rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
                    tables.append({"location": {"slide": number, "table": len(tables) + 1}, "rows": rows})
    elif ext in {".csv", ".xlsx"}:
        if ext == ".csv":
            with path.open("r", encoding="utf-8-sig", newline="") as file:
                reader = csv.reader(file)
                rows = []
                for row_number, row in enumerate(reader):
                    if row_number >= 2000:
                        errors.append("CSV extraction limited to the first 2,000 rows.")
                        break
                    if len(row) > 64:
                        errors.append(f"CSV row {row_number + 1} exceeds the 64-column extraction limit.")
                        row = row[:64]
                    rows.append(row)
            sheet_name = "CSV"
        else:
            book = pd.ExcelFile(path, engine="openpyxl")
            from openpyxl import load_workbook
            dimensions = load_workbook(path, read_only=True, data_only=True)
            rows = None
        if ext == ".csv":
            tables.append({"location": {"sheet": sheet_name}, "rows": rows[:10001]})
            sections.append({"text": "\n".join(" | ".join(row) for row in rows[:10001]),
                             "location": {"sheet": sheet_name}})
        else:
            for sheet_name in book.sheet_names[:100]:
                sheet = dimensions[sheet_name]
                columns = max(1, min(sheet.max_column or 1, 64))
                from openpyxl.utils import get_column_letter
                frame = pd.read_excel(book, sheet_name=sheet_name, header=None, nrows=2000,
                                      usecols=f"A:{get_column_letter(columns)}")
                if frame.shape[1] >= 64:
                    errors.append(f"Sheet {sheet_name} extraction limited to 64 columns.")
                frame = frame.iloc[:, :64]
                data = frame.where(pd.notnull(frame), None).values.tolist()
                data = [[None if pd.isna(v) else v.item() if hasattr(v, "item") else v for v in row] for row in data]
                tables.append({"location": {"sheet": sheet_name}, "rows": data})
                sections.append({"text": "\n".join(" | ".join("" if v is None else str(v) for v in row)
                                                     for row in data),
                                 "location": {"sheet": sheet_name}})
            dimensions.close()
    elif ext == ".json":
        try:
            value = json.loads(path.read_text(encoding="utf-8-sig"))
        except (ValueError, RecursionError):
            raise DocumentProcessingError("JSON document is malformed.") from None
        text = json.dumps(value, ensure_ascii=False, indent=2)
        sections.append({"text": text, "location": {"section": "JSON document"}})
        if isinstance(value, (list, dict)):
            tables.append({"location": {"section": "JSON data"}, "rows": value if isinstance(value, list) else [value]})
    elif ext == ".txt":
        sections.append({"text": path.read_text(encoding="utf-8-sig"), "location": {"section": "text"}})
    output = []
    for section in sections:
        for chunk in chunks_for(section["text"], section["location"], chunk_size, overlap):
            output.append(chunk)
    if not output and not tables:
        errors.append("No readable text or tables were found. Scanned PDF images require OCR, which is not enabled.")
    return {"metadata": metadata, "chunks": output, "tables": tables, "errors": errors,
            "chunk_size": chunk_size, "chunk_overlap": overlap}


def extract_document(path, chunk_size=None, overlap=None):
    try:
        return _extract_document(path, chunk_size, overlap)
    except DocumentProcessingError:
        raise
    except Exception:
        raise DocumentProcessingError("Document extraction failed. The file may be corrupt or unsupported.") from None


def load_task_document(task_id, document_id, owner_id=None):
    if not TASK_PATTERN.fullmatch(str(task_id)) or not ID_PATTERN.fullmatch(str(document_id)):
        raise DocumentProcessingError("Invalid document reference.")
    external = _external_storage()
    if external:
        metadata_raw = external.get_record("upload_metadata", f"{task_id}/{document_id}")
        if not metadata_raw:
            raise DocumentProcessingError("Document reference is unavailable.")
        try:
            metadata = json.loads(metadata_raw)
            if not owner_id or metadata.get("owner_id") != owner_id:
                raise ValueError
            extension = metadata["extension"]
            if extension not in SUPPORTED:
                raise ValueError
            stored = external.get("uploads", f"{owner_id}/{task_id}/{document_id}{extension}")
            if stored is None:
                raise ValueError
            with tempfile.NamedTemporaryFile(suffix=extension, delete=False) as handle:
                handle.write(stored[0])
                return Path(handle.name)
        except Exception:
            raise DocumentProcessingError("Document reference is unavailable.") from None
    if owner_id and not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", owner_id):
        raise DocumentProcessingError("Invalid authenticated owner.")
    directory = ROOT / owner_id / str(task_id) if owner_id else ROOT / str(task_id)
    owner_directory = ROOT / owner_id if owner_id else ROOT
    if ROOT.is_symlink() or owner_directory.is_symlink() or directory.is_symlink():
        raise DocumentProcessingError("Unsafe document location.")
    try:
        expected_parent = owner_directory.resolve()
        if directory.resolve().parent != expected_parent:
            raise DocumentProcessingError("Document reference is outside its task.")
    except OSError:
        raise DocumentProcessingError("Document is unavailable.") from None
    candidates = list(directory.glob(str(document_id) + ".*")) if directory.is_dir() else []
    candidates = [path for path in candidates if path.suffix.lower() in SUPPORTED and not path.is_symlink()]
    if len(candidates) != 1:
        raise DocumentProcessingError("Document reference is unavailable.")
    return candidates[0]


@contextmanager
def task_document_path(task_id, document_id, owner_id=None):
    """Yield a local path and remove its ephemeral copy when external storage is used."""
    external = _external_storage()
    path = load_task_document(task_id, document_id, owner_id=owner_id)
    try:
        yield path
    finally:
        if external:
            path.unlink(missing_ok=True)


def _external_storage():
    backend = os.getenv("AGENTX_STORAGE_BACKEND", "local").lower()
    production = os.getenv("VERCEL") == "1" or os.getenv("AGENTX_ENV") == "production"
    if backend == "local":
        if production:
            raise DocumentProcessingError("Production document storage is not configured.")
        return None
    try:
        from services.storage_interface import create_storage
        return create_storage()
    except Exception:
        raise DocumentProcessingError("Configured document storage is unavailable.") from None


def retrieve_chunks(document, query, limit=5):
    from difflib import SequenceMatcher
    stopwords = {"what", "is", "the", "a", "an", "of", "for", "to", "in", "on", "this", "that",
                 "does", "do", "who", "when", "where", "how", "which", "with", "from"}
    words = set(re.findall(r"[a-z0-9]{2,}", query.casefold())) - stopwords
    ranked = []
    for chunk in document["chunks"]:
        text = chunk["text"]
        overlap = len(words & set(re.findall(r"[a-z0-9]{2,}", text.casefold())))
        ratio = SequenceMatcher(None, query.casefold(), text[:500].casefold()).ratio()
        score = overlap / max(1, len(words)) + 0.1 * ratio
        if overlap or ratio >= .35:
            ranked.append((score, chunk))
    return [dict(chunk, relevance=round(score, 3)) for score, chunk in sorted(ranked, key=lambda x: -x[0])[:limit]]

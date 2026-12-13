from __future__ import annotations

import base64
import email.parser
import email.policy
import io
import json
import os
import re
import shutil
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

MIN_PAGE_TEXT = 25
PAGE_LONG_SIDE = 1600

_FILE_ID_RE = re.compile(r"^file-[0-9a-f]{24}$")

NO_LOCAL_READER_EXT = frozenset({
    "doc", "dot", "ppt", "pps", "pot", "pwz", "wiz",
    "xls", "xla", "xlb", "xlc", "xlm", "xlt", "xlw",
})
XLSX_EXT = frozenset({"xlsx", "xlsm"})
PPTX_EXT = frozenset({"pptx", "ppsx", "potx"})
HTML_EXT = frozenset({"html", "htm"})


class FileError(Exception):
    def __init__(self, status: int, message: str, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def parse_multipart(
    content_type: str, body: bytes
) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body
    )
    if not msg.is_multipart():
        raise FileError(400, "expected multipart/form-data")
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename()
        data = part.get_payload(decode=True) or b""
        if filename is not None:
            files[name] = (filename, data)
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields, files


def _ext(filename: str) -> str:
    return Path(filename or "").suffix.lower().lstrip(".")


def _extract_pdf(
    data: bytes, out_dir: Path, max_page_images: int
) -> tuple[str, list[int]]:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(data)
    chunks: list[str] = []
    image_pages: list[int] = []
    try:
        for i in range(len(pdf)):
            page = pdf[i]
            textpage = page.get_textpage()
            try:
                text = textpage.get_text_range().strip()
            finally:
                textpage.close()
            if len(text) >= MIN_PAGE_TEXT:
                chunks.append(f"--- page {i + 1} ---\n{text}")
                continue
            if max_page_images == 0 or len(image_pages) < max_page_images:
                w, h = page.get_size()
                scale = PAGE_LONG_SIDE / max(w, h, 1)
                img = page.render(scale=scale).to_pil().convert("RGB")
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=80)
                _write_atomic(out_dir / f"page-{i + 1}.jpg", buf.getvalue())
                image_pages.append(i + 1)
                chunks.append(
                    f"--- page {i + 1} --- (no text layer; shown as image {len(image_pages)})"
                )
            else:
                chunks.append(
                    f"--- page {i + 1} --- (no text layer; past the {max_page_images}-image limit, not shown)"
                )
    finally:
        pdf.close()
    return "\n\n".join(chunks), image_pages


def _extract_docx(data: bytes) -> str:
    import docx
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = docx.Document(io.BytesIO(data))
    parts: list[str] = []
    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            text = Paragraph(child, doc).text.strip()
            if text:
                parts.append(text)
        elif isinstance(child, CT_Tbl):
            table = Table(child, doc)
            rows = []
            for row in table.rows:
                cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                if any(cells):
                    rows.append(" | ".join(cells))
            if rows:
                parts.append("\n".join(rows))
    return "\n\n".join(parts)


def _extract_xlsx(data: bytes) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    sections: list[str] = []
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            rows: list[str] = []
            for row in ws.iter_rows(values_only=True):
                vals = ["" if v is None else str(v).strip() for v in row]
                if any(vals):
                    rows.append("\t".join(vals))
            if rows:
                sections.append(f"## {name}\n" + "\n".join(rows))
    finally:
        wb.close()
    return "\n\n".join(sections)


def _extract_pptx(data: bytes) -> str:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    slides: list[str] = []
    for idx, slide in enumerate(prs.slides, start=1):
        lines: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                txt = shape.text_frame.text.strip()
                if txt:
                    lines.append(txt)
            if shape.has_table:
                for row in shape.table.rows:
                    cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                    if any(cells):
                        lines.append(" | ".join(cells))
        if lines:
            slides.append(f"--- slide {idx} ---\n" + "\n".join(lines))
    return "\n\n".join(slides)


def _extract_html(data: bytes) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(data, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)


def _extract_odt(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        xml_bytes = zf.read("content.xml")
    root = ET.fromstring(xml_bytes)
    lines: list[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag in ("p", "h"):
            text = "".join(elem.itertext()).strip()
            if text:
                lines.append(text)
    return "\n\n".join(lines)


def _extract_rtf(data: bytes) -> str:
    from striprtf.striprtf import rtf_to_text

    return rtf_to_text(data.decode("latin-1", errors="replace")).strip()


def convert_document(
    data: bytes, filename: str, out_dir: Path, max_page_images: int = 20
) -> tuple[str, list[int]]:
    ext = _ext(filename)
    try:
        if ext in NO_LOCAL_READER_EXT:
            raise FileError(400, f"Invalid file format '.{ext}': no local reader for this format")
        if ext == "pdf" or data[:5] == b"%PDF-":
            return _extract_pdf(data, out_dir, max_page_images)
        if ext == "docx":
            return _extract_docx(data), []
        if ext in XLSX_EXT:
            return _extract_xlsx(data), []
        if ext in PPTX_EXT:
            return _extract_pptx(data), []
        if ext in HTML_EXT:
            return _extract_html(data), []
        if ext == "odt":
            return _extract_odt(data), []
        if ext == "rtf":
            return _extract_rtf(data), []
        if b"\x00" in data[:8192]:
            raise FileError(400, f"Invalid file format '.{ext}': binary content")
        return data.decode("utf-8", "replace"), []
    except FileError:
        raise
    except Exception as e:
        raise FileError(400, f"The file could not be parsed ({type(e).__name__})") from e


class FileStore:
    """Local OpenAI-compatible Files API storage and Chat Completions file-part inliner."""

    def __init__(
        self,
        root: Path,
        max_text_chars: int = 200000,
        max_page_images: int = 20,
    ):
        self.root = root
        self.max_text_chars = max_text_chars
        self.max_page_images = max_page_images

    def _dir(self, file_id: str) -> Path:
        if not isinstance(file_id, str) or not _FILE_ID_RE.match(file_id):
            raise FileError(404, f"No such File object: {file_id}")
        d = self.root / file_id
        if not (d / "meta.json").exists():
            raise FileError(404, f"No such File object: {file_id}")
        return d

    def _meta(self, d: Path) -> dict[str, Any]:
        return json.loads((d / "meta.json").read_text(encoding="utf-8"))

    def _truncate(self, text: str) -> tuple[str, bool]:
        if self.max_text_chars > 0 and len(text) > self.max_text_chars:
            return text[: self.max_text_chars], True
        return text, False

    def create(
        self, content_type: str, body: bytes
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        fields, files = parse_multipart(content_type, body)
        if "file" not in files:
            raise FileError(400, "Missing required parameter: 'file'")
        filename, data = files["file"]
        filename = Path(filename or "upload").name
        purpose = fields.get("purpose") or "user_data"
        file_id = "file-" + uuid.uuid4().hex[:24]

        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass

        work = Path(tempfile.mkdtemp(prefix=".new-", dir=self.root))
        try:
            _write_atomic(work / "content", data)
            doc: dict[str, Any] | None = None
            if purpose != "vision":
                text, pages = convert_document(
                    data, filename, work, max_page_images=self.max_page_images
                )
                clipped, truncated = self._truncate(text)
                doc = {
                    "text": clipped,
                    "chars": len(text),
                    "truncated": truncated,
                    "pages_as_images": pages,
                }
                _write_atomic(work / "doc.json", json.dumps(doc).encode("utf-8"))
            meta = {
                "id": file_id,
                "object": "file",
                "bytes": len(data),
                "created_at": int(time.time()),
                "filename": filename,
                "purpose": purpose,
                "status": "processed",
                "status_details": None,
                "expires_at": None,
            }
            _write_atomic(work / "meta.json", json.dumps(meta).encode("utf-8"))
            os.replace(work, self.root / file_id)
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        return meta, doc

    def list_files(self) -> list[dict[str, Any]]:
        if not self.root.exists():
            return []
        items: list[dict[str, Any]] = []
        for entry in self.root.iterdir():
            if not entry.is_dir() or not _FILE_ID_RE.match(entry.name):
                continue
            meta_path = entry / "meta.json"
            if meta_path.exists():
                try:
                    items.append(json.loads(meta_path.read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    continue
        items.sort(key=lambda item: item.get("created_at", 0), reverse=True)
        return items

    def retrieve(self, file_id: str) -> dict[str, Any]:
        return self._meta(self._dir(file_id))

    def content(self, file_id: str) -> bytes:
        return (self._dir(file_id) / "content").read_bytes()

    def delete(self, file_id: str) -> dict[str, Any]:
        d = self._dir(file_id)
        shutil.rmtree(d)
        return {"id": file_id, "object": "file", "deleted": True}

    def _doc_parts(self, file_id: str) -> list[dict[str, Any]]:
        d = self._dir(file_id)
        meta = self._meta(d)
        doc_path = d / "doc.json"
        if doc_path.exists():
            doc = json.loads(doc_path.read_text(encoding="utf-8"))
        else:
            text, pages = convert_document(
                (d / "content").read_bytes(),
                meta["filename"],
                d,
                max_page_images=self.max_page_images,
            )
            clipped, truncated = self._truncate(text)
            doc = {
                "text": clipped,
                "chars": len(text),
                "truncated": truncated,
                "pages_as_images": pages,
            }
            _write_atomic(doc_path, json.dumps(doc).encode("utf-8"))

        note = (
            f"\n[Attachment cut at {self.max_text_chars} of {doc['chars']} characters]"
            if doc.get("truncated")
            else ""
        )
        parts: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": f'<attachment name="{meta["filename"]}">\n{doc["text"]}{note}\n</attachment>',
            }
        ]
        for n in doc.get("pages_as_images") or []:
            b64 = base64.b64encode((d / f"page-{n}.jpg").read_bytes()).decode("ascii")
            parts.append({"type": "text", "text": f'{meta["filename"]}, page {n}:'})
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                }
            )
        return parts

    def _inline_data_parts(self, file_obj: dict[str, Any]) -> list[dict[str, Any]]:
        data_url = file_obj.get("file_data") or ""
        encoded = data_url.split(",", 1)[1] if data_url.startswith("data:") else data_url
        try:
            raw = base64.b64decode(encoded)
        except Exception as e:
            raise FileError(400, f"Invalid base64 file_data ({type(e).__name__})") from e
        filename = Path(file_obj.get("filename") or "attachment").name
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            text, pages = convert_document(
                raw, filename, tmp_path, max_page_images=self.max_page_images
            )
            clipped, truncated = self._truncate(text)
            note = (
                f"\n[Attachment cut at {self.max_text_chars} of {len(text)} characters]"
                if truncated
                else ""
            )
            parts: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": f'<attachment name="{filename}">\n{clipped}{note}\n</attachment>',
                }
            ]
            for n in pages:
                b64 = base64.b64encode((tmp_path / f"page-{n}.jpg").read_bytes()).decode(
                    "ascii"
                )
                parts.append({"type": "text", "text": f"{filename}, page {n}:"})
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                    }
                )
        return parts

    def inline_file_parts(self, messages: Any) -> int:
        n = 0
        for message in messages or []:
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            out: list[Any] = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "file":
                    file_obj = part.get("file") or {}
                    if file_obj.get("file_id"):
                        out.extend(self._doc_parts(file_obj["file_id"]))
                    else:
                        out.extend(self._inline_data_parts(file_obj))
                    n += 1
                else:
                    out.append(part)
            message["content"] = out
        return n

"""Bounded attachment readers. This module runs in a separate process."""

from dataclasses import asdict, dataclass
from io import BytesIO
import argparse
import json
from pathlib import PurePosixPath
import stat
import subprocess
import sys
from zipfile import ZipFile

from PIL import Image


TEXT_FORMATS = {".txt", ".log", ".out", ".csv", ".tsv", ".json", ".xml", ".md", ".trace"}
IMAGE_FORMATS = {".png", ".jpg", ".jpeg"}
OFFICE_FORMATS = {".docx", ".xlsx", ".pptx"}
SUPPORTED_FORMATS = TEXT_FORMATS | IMAGE_FORMATS | OFFICE_FORMATS | {".pdf", ".zip"}
MAX_ENTRY_BYTES = 32 * 1024 * 1024
MAX_EXPANDED_BYTES = 128 * 1024 * 1024
MAX_PIXELS = 16_000_000
MAX_TEXT = 1_000_000


@dataclass(frozen=True)
class Section:
    locator: str
    text: str


class UnreadableAttachment(Exception):
    """An attachment exceeded a parser limit or its format could not be read."""


def text_section(data: bytes) -> Section:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return Section("", data.decode("utf-16"))
    if b"\x00" in data:
        raise UnreadableAttachment
    try:
        return Section("", data.decode("utf-8-sig"))
    except UnicodeDecodeError:
        return Section("", data.decode("cp1252", errors="replace"))


def safe_zip(archive: ZipFile, *, max_entries: int) -> None:
    entries = archive.infolist()
    if len(entries) > max_entries or sum(item.file_size for item in entries) > MAX_EXPANDED_BYTES:
        raise UnreadableAttachment
    for item in entries:
        path = PurePosixPath(item.filename.replace("\\", "/"))
        if (
            path.is_absolute() or ".." in path.parts or any(":" in part for part in path.parts)
            or stat.S_ISLNK(item.external_attr >> 16) or item.flag_bits & 1
            or item.file_size > MAX_ENTRY_BYTES
            or item.file_size > max(item.compress_size, 1024) * 250
        ):
            raise UnreadableAttachment


def read_zip(data: bytes) -> tuple[list[Section], set[str]]:
    notes: set[str] = set()
    sections = []
    with ZipFile(BytesIO(data)) as archive:
        safe_zip(archive, max_entries=100)
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            if PurePosixPath(entry.filename).suffix.lower() not in TEXT_FORMATS:
                notes.add("unsupported_zip_member")
                continue
            try:
                section = text_section(archive.read(entry))
            except (UnicodeError, UnreadableAttachment):
                notes.add("unreadable_zip_member")
                continue
            sections.append(Section(entry.filename, section.text))
    return sections, notes


def office_sections(data: bytes, suffix: str) -> tuple[list[Section], set[str]]:
    # Check OOXML archive bounds before handing it to a document library.
    with ZipFile(BytesIO(data)) as archive:
        safe_zip(archive, max_entries=2000)
    sections = []
    notes: set[str] = set()
    if suffix == ".docx":
        from docx import Document

        doc = Document(BytesIO(data))
        for index, paragraph in enumerate(doc.paragraphs, 1):
            sections.append(Section(f"paragraph {index}", paragraph.text))
        for index, table in enumerate(doc.tables, 1):
            for row_number, row in enumerate(table.rows, 1):
                sections.append(Section(f"table {index}, row {row_number}", " | ".join(c.text for c in row.cells)))
    elif suffix == ".pptx":
        from pptx import Presentation

        doc = Presentation(BytesIO(data))
        for index, slide in enumerate(doc.slides, 1):
            paragraphs = [shape.text for shape in slide.shapes if shape.has_text_frame]
            for shape in slide.shapes:
                if shape.has_table:
                    paragraphs.extend(" | ".join(cell.text for cell in row.cells) for row in shape.table.rows)
            sections.append(Section(f"slide {index}", "\n".join(paragraphs)))
    else:
        from openpyxl import load_workbook

        workbook = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            for sheet in workbook.worksheets[:30]:
                if (sheet.max_row or 0) > 3000 or (sheet.max_column or 0) > 100:
                    notes.add("sheet_limit")
                for index, row in enumerate(sheet.iter_rows(max_row=min(sheet.max_row or 3000, 3000),
                                                           max_col=min(sheet.max_column or 100, 100),
                                                           values_only=True), 1):
                    text = " | ".join(str(cell) if cell is not None else "" for cell in row).rstrip(" |")
                    if text:
                        sections.append(Section(f"sheet {sheet.title}, row {index}", text))
            if len(workbook.worksheets) > 30:
                notes.add("sheet_limit")
        finally:
            workbook.close()
    return sections, notes


def ocr(image: Image.Image, executable: str, language: str) -> str:
    if image.width * image.height > MAX_PIXELS:
        raise UnreadableAttachment
    buffer = BytesIO()
    image.convert("RGB").save(buffer, format="PNG")
    output = subprocess.run(
        [executable, "stdin", "stdout", "-l", language],
        input=buffer.getvalue(), capture_output=True, check=True, timeout=25,
    )
    return output.stdout.decode("utf-8", errors="replace")


def read_pdf(data: bytes, executable: str, language: str) -> tuple[list[Section], set[str]]:
    from pypdfium2 import PdfDocument

    sections = []
    notes: set[str] = set()
    with PdfDocument(data) as document:
        if len(document) > 300:
            notes.add("pdf_page_limit")
        scanned = 0
        for index in range(min(len(document), 300)):
            page = document[index]
            try:
                text_page = page.get_textpage()
                try:
                    value = text_page.get_text_range()
                finally:
                    text_page.close()
                locator = f"page {index + 1}"
                if not value.strip():
                    scanned += 1
                    if not executable:
                        notes.add("ocr_unconfigured")
                        continue
                    if scanned > 20:
                        notes.add("ocr_page_limit")
                        continue
                    try:
                        width, height = page.get_size()
                        if width <= 0 or height <= 0:
                            raise UnreadableAttachment
                        scale = min(2, (MAX_PIXELS / (width * height)) ** 0.5 * 0.99)
                        bitmap = page.render(scale=scale)
                        try:
                            value = ocr(bitmap.to_pil(), executable, language)
                        finally:
                            bitmap.close()
                        locator += " (OCR)"
                    except (OSError, subprocess.SubprocessError, UnreadableAttachment):
                        notes.add("ocr_failed")
                        continue
                sections.append(Section(locator, value))
            finally:
                page.close()
    return sections, notes


def read_attachment(data: bytes, suffix: str, executable: str = "", language: str = "eng") -> tuple[list[Section], set[str]]:
    if suffix in TEXT_FORMATS:
        sections, notes = [text_section(data)], set()
    elif suffix == ".zip":
        sections, notes = read_zip(data)
    elif suffix in OFFICE_FORMATS:
        sections, notes = office_sections(data, suffix)
    elif suffix == ".pdf":
        sections, notes = read_pdf(data, executable, language)
    elif suffix in IMAGE_FORMATS:
        if not executable:
            return [], {"ocr_unconfigured"}
        with Image.open(BytesIO(data), formats=["PNG", "JPEG"]) as image:
            sections, notes = [Section("image (OCR)", ocr(image, executable, language))], set()
    else:
        return [], {"unsupported_format"}

    bounded = []
    remaining = MAX_TEXT
    for section in sections:
        if not section.text.strip():
            continue
        if len(section.text) > remaining:
            notes.add("text_limit")
            if remaining > 0:
                bounded.append(Section(section.locator, section.text[:remaining]))
            break
        bounded.append(section)
        remaining -= len(section.text)
    return bounded, notes


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("suffix")
    parser.add_argument("--ocr", default="")
    parser.add_argument("--language", default="eng")
    args = parser.parse_args()
    try:
        sections, notes = read_attachment(sys.stdin.buffer.read(), args.suffix, args.ocr, args.language)
        print(json.dumps({"sections": [asdict(section) for section in sections], "notes": sorted(notes)}))
    except Exception:
        # Return a status only. Parser errors may contain unredacted source data.
        print('{"sections":[],"notes":["parser_failed"]}')

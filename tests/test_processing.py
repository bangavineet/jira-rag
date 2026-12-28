from io import BytesIO
from importlib.resources import files
import os
from uuid import uuid4
from zipfile import ZipFile

from docx import Document
from openpyxl import Workbook
from PIL import Image
from pptx import Presentation
import psycopg
from psycopg.types.json import Jsonb
import pytest

from jira_processing.content import issue_passages, redact
from jira_processing.formats import UnreadableAttachment, read_attachment
from jira_processing.pipeline import Settings, initialize, parser_output, process


def zip_log(name="gateway/retry.log", text="Timeout after retry\ncustomer_id=123456\n"):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr(name, text)
    return stream.getvalue()


def test_redacts_credentials_and_identifiers_before_chunking():
    raw = (
        "Contact person@example.test\nAuthorization: Bearer secret-token\n"
        "password='example sensitive value'\ncustomer_id=123456\n"
        "https://person:test@example.test/path?access_token=12345\n"
        "-----BEGIN PRIVATE KEY-----\nprivate line\n-----END PRIVATE KEY-----\n"
        "Retry ERR-718"
    )
    clean = redact(raw)
    for forbidden in ("person@example.test", "secret-token", "sensitive value", "123456", "person:test", "12345", "private line"):
        assert forbidden not in clean
    assert "Retry ERR-718" in clean
    assert clean.count("\n") == raw.count("\n")


def test_issue_text_retains_comment_and_history_source_ids():
    issue = {
        "fields": {"summary": "Checkout timeout", "customfield_7": {"value": "UAT"}},
        "comments": [{"id": "32", "body": {"type": "doc", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Failed twice"}]},
        ]}}],
        "changelog": {"histories": [{"id": "17", "items": [
            {"field": "status", "fromString": "Resolved", "toString": "Reopened"},
        ]}]},
    }
    passages = list(issue_passages(issue))
    assert any(p.source_kind == "comment" and p.source_id == "32" and p.body == "Failed twice" for p in passages)
    assert any(p.source_kind == "history" and p.source_id == "17" and "Resolved → Reopened" in p.body for p in passages)


def test_zip_sources_are_retained_and_unsafe_member_is_rejected():
    sections, notes = read_attachment(zip_log(), ".zip")
    assert notes == set()
    assert sections[0].locator == "gateway/retry.log"
    assert "Timeout" in sections[0].text
    with pytest.raises(UnreadableAttachment):
        read_attachment(zip_log("../unsafe.log"), ".zip")
    result = parser_output(zip_log("../unsafe.log"), "input.zip", Settings("example"))
    assert result == {"sections": [], "notes": ["parser_failed"]}


@pytest.mark.parametrize("suffix", [".docx", ".xlsx", ".pptx"])
def test_office_document_locators(suffix):
    stream = BytesIO()
    if suffix == ".docx":
        doc = Document()
        doc.add_paragraph("Example regression")
        location = "paragraph 1"
    elif suffix == ".xlsx":
        doc = Workbook()
        doc.active.title = "QA"
        doc.active["A1"] = "Example regression"
        location = "sheet QA, row 1"
    else:
        doc = Presentation()
        slide = doc.slides.add_slide(doc.slide_layouts[0])
        slide.shapes.title.text = "Example regression"
        location = "slide 1"
    doc.save(stream)
    sections, notes = read_attachment(stream.getvalue(), suffix)
    assert notes == set()
    assert any(section.locator == location and "Example regression" in section.text for section in sections)


def test_pdf_extraction_retains_page_number():
    content = b"BT /F1 12 Tf 10 20 Td (Example PDF) Tj ET"
    bodies = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 100] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(bodies, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + body + b"\nendobj\n")
    end = len(pdf)
    pdf.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{end}\n%%EOF\n".encode())
    sections, notes = read_attachment(bytes(pdf), ".pdf")
    assert notes == set()
    assert sections[0].locator == "page 1"
    assert "Example PDF" in sections[0].text


def test_image_ocr_status_and_source_locator(monkeypatch):
    stream = BytesIO()
    Image.new("RGB", (20, 20)).save(stream, format="PNG")
    assert read_attachment(stream.getvalue(), ".png") == ([], {"ocr_unconfigured"})
    monkeypatch.setattr("jira_processing.formats.ocr", lambda *args: "Example screenshot")
    sections, notes = read_attachment(stream.getvalue(), ".png", "dummy executable")
    assert notes == set()
    assert sections[0].locator == "image (OCR)"
    assert sections[0].text == "Example screenshot"


def test_database_incremental_processing_and_retention():
    dsn = os.getenv("JIRA_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set JIRA_TEST_DATABASE_URL to test PostgreSQL processing")
    site, profile = uuid4(), "extract_" + uuid4().hex[:10]
    key = (site, profile, "77")
    settings = Settings(dsn, profile=profile)
    sql = files("jira_collector").joinpath("schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(sql, prepare=False)
        initialize(settings)
        payload = {
            "fields": {"summary": "First checkout timeout"},
            "comments": [{"id": "500", "body": "Reported by person@example.test"}],
            "attachments": [
                {"id": "16", "filename": "diagnostics.zip", "content_stored": True},
                {"id": "17", "filename": "unsupported.bin", "content_stored": True},
            ],
        }
        try:
            connection.execute(
                """INSERT INTO jira_ingest.issues (cloud_id, profile, issue_id, issue_key, project_key, issue_type, updated_at, payload)
                   VALUES (%s,%s,%s,'PAY-77','PAY','Bug',CURRENT_TIMESTAMP,%s)""",
                (*key, Jsonb(payload)),
            )
            for identifier, body in [("16", zip_log()), ("17", b"unknown")]:
                connection.execute(
                    """INSERT INTO jira_ingest.attachment_content (cloud_id, profile, issue_id, attachment_id, content)
                       VALUES (%s,%s,%s,%s,%s)""", (*key, identifier, body),
                )
            first = process(settings, 10)
            assert (first["partial"], first["passages"]) == (1, 3)
            rows = connection.execute(
                "SELECT source_id, locator, body FROM jira_extract.current_passages WHERE cloud_id=%s ORDER BY ordinal",
                (site,),
            ).fetchall()
            assert any(source_id == "16" and "gateway/retry.log" in locator for source_id, locator, _ in rows)
            assert "person@example.test" not in repr(rows) and "123456" not in repr(rows)
            assert process(settings, 10)["passages"] == 0

            payload["fields"]["summary"] = "Second checkout timeout"
            connection.execute(
                "UPDATE jira_ingest.issues SET staged_at=CURRENT_TIMESTAMP,payload=%s WHERE cloud_id=%s AND profile=%s AND issue_id=%s",
                (Jsonb(payload), *key),
            )
            assert connection.execute(
                "SELECT count(*) FROM jira_extract.current_passages WHERE cloud_id=%s", (site,),
            ).fetchone() == (0,)
            assert process(settings, 10)["partial"] == 1
            assert connection.execute(
                "SELECT body FROM jira_extract.current_passages WHERE cloud_id=%s AND source_id='summary'", (site,),
            ).fetchone() == ("Second checkout timeout",)
        finally:
            connection.execute("DELETE FROM jira_ingest.attachment_content WHERE cloud_id=%s", (site,))
            connection.execute("DELETE FROM jira_ingest.issues WHERE cloud_id=%s", (site,))
        assert connection.execute(
            "SELECT count(*) FROM jira_extract.passages WHERE cloud_id=%s", (site,),
        ).fetchone() == (0,)

"""Read staged Jira rows and publish redacted passages to PostgreSQL."""

from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
from importlib.resources import files
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from typing import Any

from dotenv import dotenv_values
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .content import Passage, issue_passages, passages, safe_label


PROCESSOR_VERSION = "2"
MAX_PASSAGES = 2000


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    profile: str = "default"
    ocr_exe: str = ""
    ocr_language: str = "eng"
    max_file_mb: int = 50
    timeout_seconds: int = 90

    @property
    def version(self) -> str:
        values = [PROCESSOR_VERSION, self.ocr_exe, self.ocr_language, self.max_file_mb, self.timeout_seconds]
        return sha256(json.dumps(values).encode()).hexdigest()

    @classmethod
    def load(cls, env_file: Path, profile_file: Path | None = None) -> "Settings":
        if not env_file.is_file():
            raise ValueError("The selected .env file was not found")
        values = dotenv_values(env_file, interpolate=False)
        if profile_file is not None:
            if not profile_file.is_file():
                raise ValueError("The collection .env file was not found")
            overrides = dotenv_values(profile_file, interpolate=False)
            if not overrides.get("COLLECTOR_PROFILE"):
                raise ValueError("Set COLLECTOR_PROFILE in the collection .env file")
            values.update(overrides)
        database_url = values.get("JIRA_EXTRACT_DATABASE_URL") or values.get("COLLECTOR_DATABASE_URL")
        if not database_url:
            raise ValueError("Set JIRA_EXTRACT_DATABASE_URL or COLLECTOR_DATABASE_URL")
        profile = values.get("COLLECTOR_PROFILE") or "default"
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", profile):
            raise ValueError("Invalid COLLECTOR_PROFILE")
        exe = values.get("JIRA_EXTRACT_TESSERACT") or ""
        if exe and (not Path(exe).is_absolute() or not Path(exe).is_file()):
            raise ValueError("Set JIRA_EXTRACT_TESSERACT to the full executable path")
        language = values.get("JIRA_EXTRACT_OCR_LANGUAGE") or "eng"
        if not re.fullmatch(r"[a-zA-Z0-9_+]+", language):
            raise ValueError("Invalid JIRA_EXTRACT_OCR_LANGUAGE")

        def bounded_integer(key: str, default: int, upper: int) -> int:
            value = values.get(key) or str(default)
            if not value.isdecimal() or not 1 <= int(value) <= upper:
                raise ValueError(f"{key} must be between 1 and {upper}")
            return int(value)

        return cls(
            database_url, profile, exe, language,
            bounded_integer("JIRA_EXTRACT_MAX_FILE_MB", 50, 256),
            bounded_integer("JIRA_EXTRACT_FILE_TIMEOUT_SECONDS", 90, 900),
        )


def initialize(settings: Settings) -> None:
    schema = files("jira_processing").joinpath("schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('defect-watchdog/extract/schema', 0))")
        conn.execute(schema, prepare=False)


def parser_output(content: bytes, filename: str, settings: Settings) -> dict[str, Any]:
    suffix = PurePosixPath(filename.replace("\\", "/")).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,12}", suffix):
        return {"sections": [], "notes": ["unsupported_format"]}
    env = {key: os.environ[key] for key in ("SystemRoot", "PATH", "TEMP", "TMP", "TESSDATA_PREFIX") if key in os.environ}
    env["PYTHONUTF8"] = "1"
    command = [sys.executable, "-m", "jira_processing.formats", suffix, "--language", settings.ocr_language]
    if settings.ocr_exe:
        command.extend(["--ocr", settings.ocr_exe])
    try:
        result = subprocess.run(
            command, input=content, capture_output=True, timeout=settings.timeout_seconds, check=True, env=env,
            cwd=Path(__file__).resolve().parent.parent,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        return {"sections": [], "notes": ["parser_timeout"]}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"sections": [], "notes": ["parser_failed"]}


class Pipeline:
    def __init__(self, connection: psycopg.Connection, settings: Settings):
        self.db = connection
        self.settings = settings

    def run(self, limit: int, issue_key: str | None = None) -> dict[str, int | str]:
        row = self.db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS acquired",
            (f"defect-watchdog/extract/{self.settings.profile}",),
        ).fetchone()
        if not row["acquired"]:
            raise ValueError("An extraction run is already active for this Jira collection")

        processed: Counter[str] = Counter()
        for _ in range(1 if issue_key else limit):
            issue = self.next_issue(issue_key)
            if issue is None:
                if issue_key:
                    raise ValueError("The Jira issue was not found in this PostgreSQL collection")
                break
            evidence, outcomes, state = self.extract_issue(issue)
            try:
                saved = self.save(issue, evidence, outcomes, state)
            except psycopg.errors.ForeignKeyViolation as error:
                if error.diag.constraint_name != "runs_ingest_issue_fk":
                    raise
                saved = False
            if saved:
                processed[state] += 1
                processed["passages"] += len(evidence)
            else:
                processed["source_changed"] += 1
        return {
            "profile": self.settings.profile,
            **{key: processed[key] for key in ("ready", "partial", "empty", "passages", "source_changed")},
        }

    def next_issue(self, issue_key: str | None) -> dict[str, Any] | None:
        where = (
            "i.issue_key = %s" if issue_key else
            "(r.source_staged_at IS DISTINCT FROM i.staged_at OR r.processor_version IS DISTINCT FROM %s)"
        )
        return self.db.execute(
            f"""SELECT i.cloud_id, i.profile, i.issue_id, i.staged_at, i.payload
                FROM jira_ingest.issues i
                LEFT JOIN jira_extract.runs r USING (cloud_id, profile, issue_id)
                WHERE i.profile = %s AND {where}
                ORDER BY i.staged_at, i.cloud_id, i.issue_id
                LIMIT 1""",
            (self.settings.profile, issue_key or self.settings.version),
        ).fetchone()

    @staticmethod
    def key(issue: dict[str, Any]) -> tuple[Any, str, str]:
        return issue["cloud_id"], issue["profile"], issue["issue_id"]

    def extract_issue(self, issue: dict[str, Any]) -> tuple[list[Passage], list[dict[str, Any]], str]:
        from itertools import islice

        payload = issue["payload"]
        evidence = list(islice(issue_passages(payload), MAX_PASSAGES + 1))
        outcomes = []
        partial = len(evidence) > MAX_PASSAGES or payload.get("changelog_complete") is False
        del evidence[MAX_PASSAGES:]
        attachments = payload.get("attachments")
        for attachment in attachments if isinstance(attachments, list) else ():
            if not isinstance(attachment, dict):
                continue
            attachment_id = str(attachment.get("id", ""))
            if not re.fullmatch(r"[0-9]+", attachment_id):
                partial = True
                continue
            initial = attachment.get("status")
            if attachment.get("content_stored") is not True:
                reason = initial if initial in ("disabled", "too_large", "unavailable") else "not_downloaded"
                outcomes.append({"id": attachment_id, "state": reason})
                partial |= reason != "disabled"
                continue
            available = MAX_PASSAGES - len(evidence)
            if available <= 0:
                outcomes.append({"id": attachment_id, "state": "passage_limit"})
                partial = True
                continue
            filename = attachment.get("filename")
            filename = filename if isinstance(filename, str) else "attachment"
            sections, notes = self.extract_attachment(issue, attachment_id, filename)
            collected = []
            for section in sections:
                if not isinstance(section.get("text"), str) or not isinstance(section.get("locator"), str):
                    notes.add("parser_failed")
                    continue
                locator = " / ".join(part for part in (safe_label(filename), section["locator"]) if part)
                room = available - len(collected)
                collected.extend(islice(passages("attachment", attachment_id, locator, section["text"]), room + 1))
                if len(collected) > available:
                    notes.add("passage_limit")
                    del collected[available:]
                    break
            evidence.extend(collected)
            outcomes.append({
                "id": attachment_id, "state": "partial" if notes else ("ready" if collected else "empty"),
                "notes": sorted(notes), "passages": len(collected),
            })
            partial |= bool(notes)
        return evidence, outcomes, "partial" if partial else ("ready" if evidence else "empty")

    def extract_attachment(
        self, issue: dict[str, Any], attachment_id: str, filename: str,
    ) -> tuple[list[dict[str, str]], set[str]]:
        row = self.db.execute(
            """SELECT CASE WHEN octet_length(content) <= %s THEN content END AS content
               FROM jira_ingest.attachment_content
               WHERE cloud_id = %s AND profile = %s AND issue_id = %s AND attachment_id = %s""",
            (self.settings.max_file_mb * 1024 * 1024, *self.key(issue), attachment_id),
        ).fetchone()
        if row is None:
            return [], {"bytes_missing"}
        if row["content"] is None:
            return [], {"file_size_limit"}
        parsed = parser_output(row["content"], filename, self.settings)
        return parsed["sections"], set(parsed["notes"])

    def save(
        self, issue: dict[str, Any], evidence: list[Passage], outcomes: list[dict[str, Any]], state: str,
    ) -> bool:
        key = self.key(issue)
        with self.db.transaction():
            current = self.db.execute(
                """SELECT staged_at FROM jira_ingest.issues
                   WHERE cloud_id = %s AND profile = %s AND issue_id = %s""", key,
            ).fetchone()
            if current is None or current["staged_at"] != issue["staged_at"]:
                return False
            self.db.execute(
                """INSERT INTO jira_extract.runs
                      (cloud_id, profile, issue_id, source_staged_at, processor_version, state, attachment_outcomes)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (cloud_id, profile, issue_id) DO UPDATE SET
                       source_staged_at = EXCLUDED.source_staged_at, processor_version = EXCLUDED.processor_version,
                       state = EXCLUDED.state, attachment_outcomes = EXCLUDED.attachment_outcomes,
                       processed_at = CURRENT_TIMESTAMP""",
                (*key, issue["staged_at"], self.settings.version, state, Jsonb(outcomes)),
            )
            self.db.execute(
                "DELETE FROM jira_extract.passages WHERE cloud_id = %s AND profile = %s AND issue_id = %s", key,
            )
            if evidence:
                with self.db.cursor() as cursor:
                    cursor.executemany(
                        """INSERT INTO jira_extract.passages
                              (cloud_id, profile, issue_id, ordinal, source_kind, source_id, locator, body, text_hash)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                        [(*key, index, part.source_kind, part.source_id, part.locator, part.body,
                          sha256(part.body.encode()).hexdigest()) for index, part in enumerate(evidence)],
                    )
        return True


def process(settings: Settings, limit: int, issue_key: str | None = None) -> dict[str, int | str]:
    with psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row) as db:
        return Pipeline(db, settings).run(limit, issue_key)

"""Load collector settings from dotenv files, with process environment overrides."""

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import NAMESPACE_URL, uuid5
import hashlib
import json
import os
import re

from dotenv import dotenv_values


REQUIRED_FIELDS = ("project", "issuetype", "status", "updated", "attachment")


@dataclass(frozen=True)
class Settings:
    search_url: str = ""
    jql: str = ""
    capture_fields: tuple[str, ...] = ()
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    profile: str = "default"
    log_dir: Path = Path("logs")
    database_url: str = field(default="", repr=False)
    db_pool_size: int = 8
    history_months: int = 6
    overlap_minutes: int = 15
    fetch_comments: bool = True
    fetch_changelog: bool = True
    fetch_attachments: bool = False
    issue_workers: int = 5
    http_concurrency: int = 8
    attachment_workers: int = 3
    page_size: int = 50
    attachment_max_bytes: int = 50 * 1024 * 1024
    timeout_seconds: int = 45
    max_retries: int = 4
    max_retry_wait_seconds: int = 120

    @property
    def fields(self) -> tuple[str, ...]:
        if not self.capture_fields:
            return ("*all",)
        return tuple(dict.fromkeys((*self.capture_fields, *REQUIRED_FIELDS)))

    @property
    def api_url(self) -> str:
        return self.search_url.split("?", 1)[0].removesuffix("/search")

    @property
    def site_url(self) -> str:
        return self.api_url.removesuffix("/rest/api/2")

    @property
    def site_id(self) -> str:
        return str(uuid5(NAMESPACE_URL, self.site_url))

    @property
    def scope_id(self) -> str:
        settings = [
            self.site_id, self.jql, sorted(self.capture_fields),
            "changelog" if self.fetch_changelog else "", self.history_months,
        ]
        return hashlib.sha256(json.dumps(settings).encode()).hexdigest()

    @classmethod
    def load(
        cls, path: Path, *, profile_file: Path | None = None, need_jira: bool = True,
    ) -> "Settings":
        path = path.resolve()
        values = dotenv_values(path, interpolate=False) if path.is_file() else {}
        if profile_file is not None:
            if not profile_file.is_file():
                raise ValueError("Jira collection settings file does not exist")
            overrides = dotenv_values(profile_file, interpolate=False)
            if not overrides.get("COLLECTOR_PROFILE"):
                raise ValueError("Set a unique COLLECTOR_PROFILE in the collection settings file")
            values.update(overrides)
        values.update(os.environ)

        def value(name: str, default: str = "") -> str:
            return (values.get(name) or default).strip()

        def words(name: str, default: str = "") -> tuple[str, ...]:
            return tuple(dict.fromkeys(item.strip() for item in value(name, default).split(",") if item.strip()))

        def integer(name: str, default: int, low: int, high: int) -> int:
            try:
                result = int(value(name, str(default)))
            except ValueError:
                raise ValueError(f"{name} must be an integer") from None
            if not low <= result <= high:
                raise ValueError(f"{name} must be between {low} and {high}")
            return result

        def flag(name: str, default: bool) -> bool:
            item = value(name, str(default)).lower()
            if item not in {"true", "false"}:
                raise ValueError(f"{name} must be true or false")
            return item == "true"

        database_url = value("COLLECTOR_DATABASE_URL")
        if not database_url:
            raise ValueError("Set COLLECTOR_DATABASE_URL in the process environment or a settings file")
        db_pool_size = integer("COLLECTOR_DB_POOL_SIZE", 8, 1, 64)
        profile = value("COLLECTOR_PROFILE", "default")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", profile):
            raise ValueError("COLLECTOR_PROFILE must use lowercase letters, digits, underscores or hyphens")
        log_dir = (path.parent / value("COLLECTOR_LOG_DIR", "./logs")).resolve()
        if not need_jira:
            return cls(
                profile=profile, log_dir=log_dir,
                database_url=database_url, db_pool_size=db_pool_size,
            )

        url = urlsplit(value("JIRA_SEARCH_URL"))
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or not url.path.endswith("/rest/api/2/search")
                or url.query not in {"", "jql="} or url.fragment):
            raise ValueError("Set JIRA_SEARCH_URL to the HTTPS /rest/api/2/search endpoint, optionally ending in ?jql=")
        search_url = urlunsplit((url.scheme, url.netloc.lower(), url.path, "", ""))
        jql = value("JIRA_JQL")
        if not jql:
            raise ValueError("Set JIRA_JQL to the Jira search expression")
        capture_fields = words("JIRA_FIELDS")
        if any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) for name in capture_fields):
            raise ValueError("Leave JIRA_FIELDS blank for all fields, or give a comma-separated list of Jira field IDs")
        username, password = value("JIRA_USERNAME"), values.get("JIRA_PASSWORD") or ""
        if not username or not password:
            raise ValueError("Set JIRA_USERNAME and JIRA_PASSWORD in the process environment or a settings file")

        return cls(
            search_url=search_url, jql=jql, capture_fields=capture_fields,
            database_url=database_url, db_pool_size=db_pool_size,
            profile=profile, log_dir=log_dir, username=username, password=password,
            history_months=integer("JIRA_HISTORY_MONTHS", 6, 1, 36),
            overlap_minutes=integer("JIRA_DELTA_OVERLAP_MINUTES", 15, 0, 1440),
            fetch_comments=flag("JIRA_FETCH_COMMENTS", True),
            fetch_changelog=flag("JIRA_FETCH_CHANGELOG", True),
            fetch_attachments=flag("JIRA_FETCH_ATTACHMENTS", False),
            issue_workers=integer("JIRA_ISSUE_WORKERS", 5, 1, 64),
            http_concurrency=integer("JIRA_HTTP_CONCURRENCY", 8, 1, 64),
            attachment_workers=integer("JIRA_ATTACHMENT_WORKERS", 3, 1, 32),
            page_size=integer("JIRA_PAGE_SIZE", 50, 1, 100),
            attachment_max_bytes=integer("JIRA_ATTACHMENT_MAX_MB", 50, 1, 256) * 1024 * 1024,
            timeout_seconds=integer("JIRA_REQUEST_TIMEOUT_SECONDS", 45, 1, 600),
            max_retries=integer("JIRA_MAX_RETRIES", 4, 0, 10),
            max_retry_wait_seconds=integer("JIRA_MAX_RETRY_WAIT_SECONDS", 120, 1, 3600),
        )

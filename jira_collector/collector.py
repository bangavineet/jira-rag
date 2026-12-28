"""Select a Jira update window, fetch evidence, and commit progress."""

import asyncio
import calendar
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any

from psycopg import AsyncConnection, Error as DatabaseError
from psycopg_pool import PoolTimeout

from .client import AttachmentTooLarge, JiraClient, JiraError, JiraStatusError
from .config import Settings
from .runlog import RunLog
from .storage import CollectionLocked, PostgresStorage


LOG = logging.getLogger(__name__)
UTC = timezone.utc
JQL_TOKENS = re.compile(r''' "(?:\\.|[^"\\])*" | '(?:\\.|[^'\\])*' | [()] | \border\s+by\b ''', re.I | re.X)


def split_jql(jql: str) -> tuple[str, str]:
    depth = 0
    for token in JQL_TOKENS.finditer(jql):
        word = token.group()
        if word == "(":
            depth += 1
        elif word == ")":
            depth -= 1
        elif depth == 0 and word[0] in ("o", "O"):
            return jql[:token.start()].strip(), jql[token.start():].strip()
    return jql.strip(), "ORDER BY updated ASC, key ASC"


def parse_time(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Expected an ISO timestamp with a time-zone offset")
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Expected an ISO timestamp with a time-zone offset") from None
    if result.tzinfo is None:
        raise ValueError("Expected an ISO timestamp with a time-zone offset")
    return result.astimezone(UTC)


def subtract_months(value: datetime, months: int) -> datetime:
    year, month = divmod(value.year * 12 + value.month - 1 - months, 12)
    month += 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def require_id(value: Any) -> str:
    if (isinstance(value, (str, int)) and type(value) is not bool
            and re.fullmatch(r"[0-9]+", str(value))):
        return str(value)
    raise JiraError("Jira returned an invalid numeric ID")


def issue_identity(issue: dict[str, Any]) -> tuple[str, str, dict[str, Any], datetime]:
    if not isinstance(issue, dict):
        raise JiraError("Jira returned an invalid issue")
    issue_id, key, fields = require_id(issue.get("id")), issue.get("key"), issue.get("fields")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", key) or not isinstance(fields, dict):
        raise JiraError("Jira returned a missing issue key or fields")
    for field, name in (("project", "key"), ("issuetype", "name")):
        value = fields.get(field)
        if not isinstance(value, dict) or not isinstance(value.get(name), str) or not value[name]:
            raise JiraError(f"Jira omitted the {field} field needed to store the issue")
    return issue_id, key, fields, parse_time(fields.get("updated"))


@dataclass(frozen=True)
class RunResult:
    mode: str
    profile: str
    search_matches: int | None
    selected: int
    issue_workers: int
    saved: int
    expired_or_out_of_scope: int
    attachments: dict[str, int]
    checkpoint: str | None


class Collector:
    def __init__(
        self, settings: Settings, jira: JiraClient, storage: PostgresStorage, log: RunLog | None = None,
    ):
        self.settings = settings
        self.jira = jira
        self.storage = storage
        self.log = log
        self._attachment_slots = asyncio.Semaphore(settings.attachment_workers)

    def _log(self, event: str, **data: object) -> None:
        if self.log is not None:
            self.log.write(event, **data)

    def _jql(self, lower: datetime, upper: datetime, key: str | None = None) -> str:
        base, order = split_jql(self.settings.jql)
        dates = [v.astimezone().strftime("%Y/%m/%d %H:%M") for v in (lower, upper)]
        conditions = [f'updated >= "{dates[0]}"', f'updated < "{dates[1]}"']
        if base:
            conditions.insert(0, f"({base})")
        if key:
            conditions.append(f"key = {json.dumps(key)}")
        return " AND ".join(conditions) + " " + order

    async def run(
        self, mode: str, *, now: datetime | None = None, issue_key: str | None = None,
    ) -> RunResult:
        now = (now or datetime.now(UTC)).astimezone(UTC)
        # JQL date literals have minute precision. Capture only completed minutes.
        upper = now.replace(second=0, microsecond=0)
        local_wall_time = upper.astimezone().replace(tzinfo=None)
        cutoff = subtract_months(local_wall_time, self.settings.history_months).astimezone(UTC)
        self._log(
            "run_started", mode=mode, worker_limit=self.settings.issue_workers,
            fetch_attachments=self.settings.fetch_attachments, issue_key=issue_key,
        )
        try:
            async with self.storage.run_lock() as db:
                result = await self._run(mode, upper, cutoff, now, issue_key, db)
        except (JiraError, DatabaseError, PoolTimeout, CollectionLocked, OSError, ValueError) as error:
            detail = str(error) if isinstance(error, (JiraError, CollectionLocked)) else type(error).__name__
            try:
                self._log("run_failed", mode=mode, outcome="failed", error=detail)
            except OSError:
                LOG.error("Could not write the run failure to the daily log")
            raise
        self._log("run_completed", outcome="completed", **asdict(result))
        return result

    async def _run(
        self, mode: str, upper: datetime, cutoff: datetime, now: datetime,
        issue_key: str | None, db: AsyncConnection,
    ) -> RunResult:
        if mode not in {"backfill", "delta", "issue"}:
            raise ValueError("Unknown collector mode")
        checkpoint = await self.storage.checkpoint(db)
        scope_id, last = checkpoint or (None, None)
        if last is not None:
            last = last.astimezone(UTC)
        if mode in {"delta", "issue"} and scope_id is not None and scope_id != self.settings.scope_id:
            raise JiraError("Jira collection scope changed. Run a backfill with the new settings.")
        if mode != "issue" and last is not None and last > upper:
            raise JiraError("The current clock is behind the saved checkpoint")

        search_matches = None
        if mode == "issue":
            if not issue_key or not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", issue_key):
                raise ValueError("Supply a Jira issue key such as PAY-241")
            matches = await self.jira.search(self._jql(cutoff, upper + timedelta(minutes=1), issue_key))
            selected = []
            for issue in matches:
                _, key, _, updated = issue_identity(issue)
                if key == issue_key and cutoff <= updated <= now:
                    selected.append((updated, issue))
            if not selected:
                raise JiraError("The requested issue is outside the configured scope or retention window")
            selected = [max(selected, key=lambda match: match[0])[1]]
        else:
            lower = cutoff
            if mode == "delta":
                if last is None:
                    raise JiraError("No successful checkpoint found. Run backfill first.")
                lower = max(cutoff, last - timedelta(minutes=self.settings.overlap_minutes))
            self._log("jira_search_started", updated_from=lower.isoformat(), updated_before=upper.isoformat())
            candidates = await self.jira.search(self._jql(lower, upper))
            search_matches = len(candidates)
            distinct: dict[str, tuple[datetime, dict[str, Any]]] = {}
            for issue in candidates:
                issue_id, _, _, updated = issue_identity(issue)
                if lower <= updated < upper:
                    previous = distinct.get(issue_id)
                    if previous is None or updated >= previous[0]:
                        distinct[issue_id] = updated, issue
            selected = [value[1] for value in distinct.values()]

        workers = min(self.settings.issue_workers, len(selected))
        if search_matches is not None:
            self._log("jira_search_completed", jira_matches=search_matches, selected=len(selected), workers=workers)
        LOG.info("Selected %d issue(s) using %d worker(s)", len(selected), workers)
        saved, attachment_counts = await self._save_parallel(selected, workers)
        removed = 0
        if mode != "issue":
            retain = (
                [require_id(issue["id"]) for issue in selected]
                if mode == "backfill" and scope_id is not None and scope_id != self.settings.scope_id
                else None
            )
            removed = await self.storage.finish_run(db, cutoff, upper, retain)
            last = upper
        return RunResult(
            mode, self.settings.profile, search_matches, len(selected), workers, saved, removed, dict(attachment_counts),
            last.isoformat() if last is not None else None,
        )

    async def _save_parallel(
        self, issues: list[dict[str, Any]], workers: int,
    ) -> tuple[int, Counter[str]]:
        pending = iter(issues)
        saved = 0
        attachment_counts: Counter[str] = Counter()
        failures: list[str] = []

        async def worker() -> None:
            nonlocal saved
            for issue in pending:
                try:
                    counts = await self._save_issue(issue)
                    if counts is not None:
                        saved += 1
                        attachment_counts.update(counts)
                except (JiraError, DatabaseError, PoolTimeout, OSError, ValueError) as error:
                    failures.append(issue["key"])
                    message = str(error) if isinstance(error, JiraError) else type(error).__name__
                    LOG.error("Could not stage %s (%s)", issue["key"], message)
                    try:
                        self._log(
                            "defect_failed", issue_key=issue["key"], outcome="failed", error=message,
                            jira_status=self._jira_status(issue["fields"]),
                        )
                    except OSError:
                        LOG.error("Could not write the defect failure to the daily log")

        async with asyncio.TaskGroup() as tasks:
            for _ in range(workers):
                tasks.create_task(worker())
        if failures:
            raise JiraError(f"{len(failures)} issue(s) failed. The checkpoint was kept for retry.")
        return saved, attachment_counts

    @staticmethod
    def _jira_status(fields: dict[str, Any]) -> str:
        status = fields.get("status")
        name = status.get("name") if isinstance(status, dict) else None
        return name if isinstance(name, str) and name else "Unknown"

    async def _save_issue(self, issue: dict[str, Any]) -> Counter[str] | None:
        issue_id, key, fields, updated = issue_identity(issue)
        details = {
            "issue_key": key, "jira_status": self._jira_status(fields),
            "jira_updated_at": updated.isoformat(), "project": fields["project"]["key"],
        }
        earlier = await self.storage.issue_updated(issue_id)
        if earlier is not None and earlier > updated:
            self._log("defect_skipped", outcome="skipped_older_snapshot", **details)
            return None
        raw_files = fields.get("attachment", [])
        if not isinstance(raw_files, list):
            raise JiraError("Jira returned invalid attachment metadata")
        live_ids: set[str] = set()
        for item in raw_files:
            if not isinstance(item, dict):
                raise JiraError("Jira returned invalid attachment metadata")
            attachment_id = require_id(item.get("id"))
            if attachment_id in live_ids:
                raise JiraError("Jira returned a duplicate attachment ID for one issue")
            live_ids.add(attachment_id)

        comments = await self.jira.comments(issue_id) if self.settings.fetch_comments else None
        changelog = issue.get("changelog") if self.settings.fetch_changelog else None
        histories = changelog.get("histories") if isinstance(changelog, dict) else None
        total = changelog.get("total") if isinstance(changelog, dict) else None
        history_complete = (
            changelog.get("startAt", 0) == 0 and len(histories) >= total
            if isinstance(histories, list) and type(total) is int else None
        )
        results = await asyncio.gather(
            *(self._stage_attachment(issue_id, item) for item in raw_files), return_exceptions=True,
        )
        attachments = []
        for result in results:
            if isinstance(result, BaseException):
                raise result
            attachments.append(result)

        capture = self.settings.capture_fields or fields
        payload = {
            "schema_version": 3, "site_id": self.settings.site_id, "profile": self.settings.profile,
            "id": issue_id, "key": key,
            "url": f"{self.settings.site_url}/browse/{key}",
            "requires_user_permission_check": True,
            "project_key": fields["project"]["key"], "issue_type": fields["issuetype"]["name"],
            "fields": {k: fields[k] for k in capture if k in fields and k not in {"attachment", "comment"}},
            "comments": comments,
            "changelog": changelog if isinstance(changelog, dict) else None,
            "changelog_complete": history_complete, "attachments": attachments,
        }
        # When disabled, keep current cached bytes for a future run without advertising them in output.
        retain = live_ids if not self.settings.fetch_attachments else {
            item["id"] for item in attachments if item["status"] in {"downloaded", "cached"}
        }
        if await self.storage.save_issue(payload, updated, retain):
            counts = Counter(item["status"] for item in attachments)
            outcome = "fetched_with_attachment_gaps" if counts["unavailable"] or counts["too_large"] else "fetched"
            self._log(
                "defect_fetched", outcome=outcome, **details,
                comments=len(comments) if comments is not None else None,
                changelog_entries=len(histories) if isinstance(histories, list) else None,
                changelog_complete=history_complete,
                attachments=len(attachments), attachment_statuses=dict(counts),
            )
            return counts
        self._log("defect_skipped", outcome="skipped_older_snapshot", **details)
        return None

    async def _stage_attachment(self, issue_id: str, item: dict[str, Any]) -> dict[str, Any]:
        attachment_id = require_id(item.get("id"))
        size = item.get("size")
        if size is not None and (type(size) is not int or size < 0):
            raise JiraError("Jira returned an invalid attachment size")
        result: dict[str, Any] = {
            "id": attachment_id, "filename": item.get("filename"), "media_type": item.get("mimeType"),
            "size": size, "created": item.get("created"), "requires_user_permission_check": True,
        }
        if not self.settings.fetch_attachments:
            return {**result, "status": "disabled"}
        if size is not None and size > self.settings.attachment_max_bytes:
            return {**result, "status": "too_large"}
        if size is not None and await self.storage.has_attachment(issue_id, attachment_id, size):
            return {**result, "status": "cached", "content_stored": True}
        content_url = item.get("content")
        if not isinstance(content_url, str) or not content_url:
            return {**result, "status": "unavailable"}
        async with self._attachment_slots:
            try:
                content = await self.jira.attachment(content_url, size)
                await self.storage.save_attachment(issue_id, attachment_id, content)
            except AttachmentTooLarge:
                return {**result, "status": "too_large"}
            except JiraStatusError as error:
                if error.status in {403, 404}:
                    return {**result, "status": "unavailable"}
                raise
        return {**result, "status": "downloaded", "content_stored": True}

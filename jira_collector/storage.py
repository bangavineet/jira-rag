"""PostgreSQL storage for collected evidence and the Jira update watermark."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from importlib.resources import files
from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .config import Settings


class CollectionLocked(RuntimeError):
    """Another session owns the collection lock for this Jira site."""


class PostgresStorage:
    def __init__(self, settings: Settings, pool: AsyncConnectionPool):
        self.settings = settings
        self.pool = pool
        self.partition = settings.site_id, settings.profile

    async def initialize(self) -> None:
        schema = files("jira_collector").joinpath("schema.sql").read_text(encoding="utf-8")
        async with self.pool.connection() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended('defect-watchdog/jira/schema', 0))")
            await db.execute(schema, prepare=False)

    @asynccontextmanager
    async def run_lock(self) -> AsyncIterator[AsyncConnection]:
        # This dedicated session keeps the lock until the run (including its final commit) ends.
        async with await AsyncConnection.connect(self.settings.database_url, autocommit=True) as db:
            key = f"defect-watchdog/jira/{self.settings.site_id}/{self.settings.profile}"
            cursor = await db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (key,))
            row = await cursor.fetchone()
            if row is None or not row[0]:
                raise CollectionLocked("Another run is already active for this Jira site and collection")
            yield db

    async def checkpoint(self, db: AsyncConnection) -> tuple[str, datetime] | None:
        cursor = await db.execute(
            "SELECT scope_id, through_at FROM jira_ingest.checkpoints WHERE cloud_id = %s AND profile = %s",
            self.partition,
        )
        return await cursor.fetchone()

    async def issue_updated(self, issue_id: str) -> datetime | None:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """SELECT updated_at FROM jira_ingest.issues
                   WHERE cloud_id = %s AND profile = %s AND issue_id = %s""",
                (*self.partition, issue_id),
            )
            row = await cursor.fetchone()
        return row[0] if row else None

    async def has_attachment(self, issue_id: str, attachment_id: str, size: int) -> bool:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """SELECT 1 FROM jira_ingest.attachment_content
                   WHERE cloud_id = %s AND profile = %s AND issue_id = %s AND attachment_id = %s
                       AND octet_length(content) = %s""",
                (*self.partition, issue_id, attachment_id, size),
            )
            return await cursor.fetchone() is not None

    async def save_attachment(self, issue_id: str, attachment_id: str, content: bytes) -> None:
        # Cache a complete download immediately so a failed issue can reuse it on retry.
        async with self.pool.connection() as db:
            await db.execute(
                """INSERT INTO jira_ingest.attachment_content (cloud_id, profile, issue_id, attachment_id, content)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (cloud_id, profile, issue_id, attachment_id)
                   DO UPDATE SET content = EXCLUDED.content""",
                (*self.partition, issue_id, attachment_id, content),
            )

    async def save_issue(
        self, payload: dict[str, Any], updated: datetime, retained_attachments: set[str],
    ) -> bool:
        issue_id = payload["id"]
        async with self.pool.connection() as db, db.transaction():
            saved = await db.execute(
                """INSERT INTO jira_ingest.issues AS current_issue
                     (cloud_id, profile, issue_id, issue_key, project_key, issue_type, updated_at, payload)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (cloud_id, profile, issue_id) DO UPDATE SET
                       issue_key = EXCLUDED.issue_key,
                       project_key = EXCLUDED.project_key,
                       issue_type = EXCLUDED.issue_type,
                       updated_at = EXCLUDED.updated_at,
                       payload = EXCLUDED.payload,
                       staged_at = CURRENT_TIMESTAMP
                   WHERE current_issue.updated_at <= EXCLUDED.updated_at""",
                (*self.partition, issue_id, payload["key"], payload["project_key"],
                 payload["issue_type"], updated, Jsonb(payload)),
            )
            if not saved.rowcount:
                return False
            await db.execute(
                """DELETE FROM jira_ingest.attachment_content
                   WHERE cloud_id = %s AND profile = %s AND issue_id = %s
                       AND attachment_id <> ALL(%s::text[])""",
                (*self.partition, issue_id, sorted(retained_attachments)),
            )
        return True

    async def finish_run(
        self, db: AsyncConnection, cutoff: datetime, upper: datetime, retained_ids: list[str] | None = None,
    ) -> int:
        async with db.transaction():
            expired = await db.execute(
                """DELETE FROM jira_ingest.issues
                   WHERE cloud_id = %s AND profile = %s
                     AND (updated_at < %s OR (updated_at < %s AND issue_id <> ALL(%s::text[])))""",
                (*self.partition, cutoff, upper, retained_ids),
            )
            await db.execute(
                """DELETE FROM jira_ingest.attachment_content AS attachment
                   WHERE cloud_id = %s AND profile = %s AND NOT EXISTS (
                     SELECT 1 FROM jira_ingest.issues AS issue
                     WHERE issue.cloud_id = attachment.cloud_id AND issue.profile = attachment.profile
                         AND issue.issue_id = attachment.issue_id
                   )""",
                self.partition,
            )
            await db.execute(
                """INSERT INTO jira_ingest.checkpoints AS prior (cloud_id, profile, scope_id, through_at)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (cloud_id, profile) DO UPDATE SET
                       scope_id = EXCLUDED.scope_id,
                       through_at = EXCLUDED.through_at
                   WHERE prior.through_at <= EXCLUDED.through_at""",
                (*self.partition, self.settings.scope_id, upper),
            )
        return expired.rowcount

"""Read the current indexed passages for one Jira issue."""

from typing import Literal

import psycopg
from psycopg.rows import dict_row

from .service import ISSUE_KEY, Settings, jira_url as valid_jira_url


SourceType = Literal["field", "comment", "history", "attachment"]
SOURCE_GROUPS = {"field": "fields", "comment": "comments", "history": "history", "attachment": "attachments"}


def issue_detail(
    settings: Settings,
    issue_key: str,
    *,
    jira_url: str | None = None,
    source_type: SourceType | None = None,
    source_id: str | None = None,
    limit: int = 12,
    offset: int = 0,
) -> dict:
    issue_key = issue_key.strip().upper()
    if len(issue_key) > 128 or not ISSUE_KEY.fullmatch(issue_key):
        raise ValueError("Use an exact Jira issue key such as PAY-241")
    if jira_url is not None and (len(jira_url) > 2048 or not valid_jira_url(jira_url, issue_key)):
        raise ValueError("Use the Jira issue URL returned by search for this key")
    if source_type is not None and source_type not in SOURCE_GROUPS:
        raise ValueError("Choose field, comment, history or attachment as the source type")
    if source_id is not None and (source_type is None or not 1 <= len(source_id) <= 240):
        raise ValueError("Pass the source type and its source ID from the tool result")
    if not 1 <= limit <= 24 or not 0 <= offset <= 2000:
        raise ValueError("Use a limit from 1 to 24 and an offset from 0 to 2000")

    result = {
        "profile": settings.profile, "jira_key": issue_key, "found": False, "jira_url": None,
        "project": None, "issue_type": None, "next_offset": None,
        **{group: [] for group in SOURCE_GROUPS.values()},
    }
    with psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row) as db:
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            issues = db.execute(
                """
                SELECT DISTINCT cloud_id, issue_id, issue_url, project_key, issue_type
                FROM jira_index.current_passages
                WHERE profile = %s AND issue_key = %s AND (%s::text IS NULL OR issue_url = %s)
                LIMIT 2
                """,
                (settings.profile, issue_key, jira_url, jira_url),
            ).fetchall()
            if not issues:
                return result
            if len(issues) > 1:
                raise ValueError("This key matches more than one Jira issue. Pass the Jira URL returned by search.")
            issue = issues[0]
            rows = db.execute(
                """
                SELECT source_kind, source_id, locator, body
                FROM jira_index.current_passages
                WHERE profile = %s AND cloud_id = %s AND issue_id = %s
                  AND source_kind IN ('field', 'comment', 'history', 'attachment')
                  AND (%s::text IS NULL OR source_kind = %s)
                  AND (%s::text IS NULL OR source_id = %s)
                ORDER BY row_number() OVER (
                    PARTITION BY source_kind
                    ORDER BY CASE WHEN source_kind = 'field' AND source_id = 'summary' THEN 0
                                  WHEN source_kind = 'field' AND source_id = 'description' THEN 1
                                  ELSE 2 END, ordinal
                ), CASE source_kind WHEN 'field' THEN 0 WHEN 'comment' THEN 1 WHEN 'history' THEN 2 ELSE 3 END
                LIMIT %s OFFSET %s
                """,
                (settings.profile, issue["cloud_id"], issue["issue_id"],
                 source_type, source_type, source_id, source_id, limit + 1, offset),
            ).fetchall()

    result.update(
        found=True, jira_url=valid_jira_url(issue["issue_url"], issue_key),
        project=issue["project_key"], issue_type=issue["issue_type"],
        next_offset=offset + limit if len(rows) > limit else None,
    )
    for row in rows[:limit]:
        result[SOURCE_GROUPS[row["source_kind"]]].append({
            "source_id": row["source_id"], "locator": row["locator"], "text": row["body"],
        })
    return result

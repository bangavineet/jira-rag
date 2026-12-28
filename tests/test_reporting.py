from datetime import date
from hashlib import sha256
from importlib.resources import files
import os
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from jira_indexing.pipeline import Settings as IndexSettings, index, initialize as init_index
from jira_processing.pipeline import Settings as ProcessingSettings, initialize as init_processing
from jira_search.report import issue_report, report_dates, trend_periods
from jira_search.service import Settings


class FixtureEncoder:
    fingerprint = "report-fixture"
    dimensions = 3

    def encode(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]


def test_reporting_calendar_validates_dates_and_uses_monday_weeks():
    first, last = report_dates("2026-05-31", "2026-06-02")
    assert trend_periods(first, last, "week") == [date(2026, 5, 25), date(2026, 6, 1)]
    assert trend_periods(first, last, "month") == [date(2026, 5, 1), date(2026, 6, 1)]
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        report_dates("20260601", "2026-06-02")
    with pytest.raises(ValueError, match="End date must be on or after"):
        report_dates("2026-06-03", "2025-06-01")
    with pytest.raises(ValueError, match="Too many trend periods"):
        trend_periods(date(2020, 1, 1), last, "day")


def test_reports_are_exact_with_overlapping_apps_unindexed_issues_and_local_dates():
    dsn = os.getenv("JIRA_INDEX_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set JIRA_INDEX_TEST_DATABASE_URL to test Jira reporting with PostgreSQL")
    site, profile = uuid4(), f"report_{uuid4().hex[:12]}"
    settings = Settings(dsn, profile=profile)
    application_rules = {
        "payments": [{"projects": ["PAY"], "fields": {}},
                     {"projects": ["PAY"], "fields": {"components": ["Checkout"]}}],
        "checkout": [{"projects": [], "fields": {"components": ["checkout"]}}],
    }
    with psycopg.connect(dsn, autocommit=True, prepare_threshold=None) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute(files("jira_collector").joinpath("schema.sql").read_text(encoding="utf-8"), prepare=False)
        init_processing(ProcessingSettings(dsn, profile=profile))
        init_index(IndexSettings(dsn, profile=profile))
        try:
            for collection, number, project, kind, status, priority, created, updated in (
                (profile, "1", "PAY", "Bug", "Open", "High", "2026-06-01T00:00:00.000+0530", "2026-06-02T00:15:00+05:30"),
                (profile, "2", "PAY", "Bug", "Closed", "Low", "2026-02-31T09:00:00Z", "2026-06-02T14:00:00Z"),
                (profile, "3", "ORDERS", "Task", "Closed", "High", "2026-06-02T12:00:00Z", "2026-06-03T14:00:00Z"),
                ("other_" + profile, "1", "PAY", "Bug", "Open", "High", "2026-06-01T09:00:00Z", "2026-06-02T14:00:00Z"),
            ):
                fields = {
                    "summary": "Sample defect", "status": {"name": status}, "priority": {"name": priority},
                    "created": created, "components": [{"name": "Checkout"}],
                }
                conn.execute(
                    """INSERT INTO jira_ingest.issues
                    (cloud_id, profile, issue_id, issue_key, project_key, issue_type, updated_at, payload)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                    (site, collection, number, f"{project}-{number}", project, kind, updated, Jsonb({"fields": fields})),
                )
            conn.execute(
                """INSERT INTO jira_extract.runs
                (cloud_id, profile, issue_id, source_staged_at, processor_version, state, attachment_outcomes)
                SELECT cloud_id, profile, issue_id, staged_at, 'fixture', 'ready', '[]'::jsonb
                FROM jira_ingest.issues WHERE cloud_id = %s AND profile = %s AND issue_id = '1'""",
                (site, profile),
            )
            conn.execute(
                """INSERT INTO jira_extract.passages
                (cloud_id, profile, issue_id, ordinal, source_kind, source_id, locator, body, text_hash)
                VALUES (%s, %s, '1', 0, 'field', 'components', 'Jira field components', 'Checkout', %s)""",
                (site, profile, sha256(b"Checkout").hexdigest()),
            )
            assert index(IndexSettings(dsn, profile=profile), 10, "PAY-1", model=FixtureEncoder())["indexed"] == 1

            by_app = issue_report(
                settings, "2026-06-01", "2026-06-04", time_zone="Asia/Kolkata", interval="day",
                application_rules=application_rules, group_by=("application", "status"),
            )
            assert by_app["total_count"] == 3
            assert [row["count"] for row in by_app["trend"]] == [0, 2, 1, 0]
            assert {(row["group"]["application"], row["group"]["status"], row["count"]) for row in by_app["breakdown"]} == {
                ("payments", "Open", 1), ("payments", "Closed", 1), ("checkout", "Open", 1), (None, "Closed", 1),
            }
            assert len(by_app["breakdown_trend"]) == 4
            assert all(row["period_start"] in {"2026-06-02", "2026-06-03"} for row in by_app["breakdown_trend"])

            filtered = issue_report(
                settings, "2026-06-01", "2026-06-01", projects=("pay",), statuses=("OPEN",), priorities=("high",),
                issue_types=("bug",), application_rules=application_rules, filter_applications=True,
                group_by=("project", "priority"),
            )
            assert filtered["total_count"] == 1
            assert filtered["breakdown"] == [{"group": {"project": "PAY", "priority": "High"}, "count": 1}]
            assert not filtered["trend"]

            created = issue_report(
                settings, "2026-06-01", "2026-06-02", date_basis="created", time_zone="Asia/Kolkata", interval="day",
            )
            assert created["total_count"] == 2 and created["excluded_missing_date"] == 1
            assert [row["count"] for row in created["trend"]] == [1, 1]
            assert issue_report(settings, "2026-06-01", "2026-06-02", date_basis="created")["total_count"] == 1
            with pytest.raises(ValueError, match="database time zone name"):
                issue_report(settings, "2026-06-01", "2026-06-02", time_zone="Unknown/City")
        finally:
            conn.execute("DELETE FROM jira_ingest.issues WHERE cloud_id=%s", (site,))
            conn.execute("DELETE FROM jira_index.collections WHERE profile=%s", (profile,))

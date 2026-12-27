"""Aggregate one row per Jira issue from the collected metadata."""

from datetime import date, timedelta
from typing import Literal

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .service import Settings, scoped_query


DateBasis = Literal["updated", "created"]
GroupBy = Literal["application", "project", "status", "priority"]
Interval = Literal["day", "week", "month"]
GROUPS = ("application", "project", "status", "priority")
MAX_REPORT_ROWS = 1000


def report_dates(start_date: str, end_date: str) -> tuple[date, date]:
    try:
        first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except ValueError:
        raise ValueError("Use start_date and end_date in YYYY-MM-DD format") from None
    if first.isoformat() != start_date or last.isoformat() != end_date:
        raise ValueError("Use start_date and end_date in YYYY-MM-DD format")
    if last < first:
        raise ValueError("End date must be on or after the start date")
    return first, last


def trend_periods(first: date, last: date, interval: Interval) -> list[date]:
    if interval == "week":
        first -= timedelta(days=first.weekday())
        last -= timedelta(days=last.weekday())
    elif interval == "month":
        first, last = first.replace(day=1), last.replace(day=1)

    dates = [first]
    current = first
    step = timedelta(days={"day": 1, "week": 7, "month": 31}[interval])
    while current < last:
        if len(dates) == MAX_REPORT_ROWS:
            raise ValueError("Too many trend periods. Use a coarser interval or a narrower range.")
        current += step
        if interval == "month":
            current = current.replace(day=1)
        dates.append(current)
    return dates


def issue_report(
    settings: Settings,
    start_date: str,
    end_date: str,
    *,
    date_basis: DateBasis = "updated",
    time_zone: str = "UTC",
    projects: tuple[str, ...] = (),
    statuses: tuple[str, ...] = (),
    priorities: tuple[str, ...] = (),
    issue_types: tuple[str, ...] = (),
    application_rules: dict[str, list[dict]] | None = None,
    filter_applications: bool = False,
    group_by: tuple[GroupBy, ...] = (),
    interval: Interval | None = None,
) -> dict:
    first, last = report_dates(start_date, end_date)
    if len(group_by) != len(set(group_by)) or any(group not in GROUPS for group in group_by):
        raise ValueError("Choose distinct groups from application, project, status and priority")
    periods = trend_periods(first, last, interval) if interval else []

    with psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row) as db:
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if db.execute("SELECT 1 FROM pg_timezone_names WHERE name = %s", (time_zone,)).fetchone() is None:
                raise ValueError("Use a database time zone name such as UTC or Asia/Kolkata")
            rows = db.execute(
                scoped_query("report.sql"),
                {
                    "profile": settings.profile, "date_basis": date_basis, "time_zone": time_zone,
                    "start_date": first, "end_date": last, "interval": interval,
                    "projects": [value.strip().upper() for value in projects],
                    "statuses": [value.strip().lower() for value in statuses],
                    "priorities": [value.strip().lower() for value in priorities],
                    "issue_types": [value.strip().lower() for value in issue_types],
                    "applications": Jsonb(application_rules or {}), "filter_applications": filter_applications,
                    "has_groups": bool(group_by), "group_application": "application" in group_by,
                    "omitted_groups": [group for group in GROUPS if group not in group_by],
                    "row_limit": MAX_REPORT_ROWS + 1,
                },
            ).fetchall()

    if len(rows) > MAX_REPORT_ROWS:
        raise ValueError("Too many report rows. Use fewer group dimensions, a coarser interval or a narrower range.")
    result = {
        "profile": settings.profile, "start_date": start_date, "end_date": end_date,
        "date_basis": date_basis, "time_zone": time_zone, "interval": interval, "group_by": list(group_by),
        "filters": {"applications": list(application_rules or {}) if filter_applications else [],
                    "projects": list(projects), "statuses": list(statuses),
                    "priorities": list(priorities), "issue_types": list(issue_types)},
        "total_count": 0, "excluded_missing_date": 0, "breakdown": [], "trend": [], "breakdown_trend": [],
    }
    period_counts = {}
    for row in rows:
        match row["row_kind"]:
            case "total":
                result["total_count"] = row["count"]
            case "undated":
                result["excluded_missing_date"] = row["count"]
            case "group":
                result["breakdown"].append({"group": row["dimensions"], "count": row["count"]})
            case "trend":
                period_counts[row["period_start"]] = row["count"]
            case "group_trend":
                result["breakdown_trend"].append({
                    "period_start": row["period_start"].isoformat(),
                    "group": row["dimensions"], "count": row["count"],
                })
    result["trend"] = [
        {"period_start": period.isoformat(), "count": period_counts.get(period, 0)} for period in periods
    ]
    return result

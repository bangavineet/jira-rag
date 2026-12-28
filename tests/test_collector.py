import asyncio
from base64 import b64decode
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib.resources import files
import json
import os
import sys
from uuid import uuid4

import httpx
import psycopg
from psycopg_pool import AsyncConnectionPool
import pytest

from jira_collector.client import JiraClient, JiraError
from jira_collector.collector import Collector, split_jql, subtract_months
from jira_collector.config import Settings
from jira_collector.runlog import RunLog
from jira_collector.storage import CollectionLocked, PostgresStorage



NOW = datetime(2026, 12, 19, 2, 30, 35, tzinfo=timezone.utc)
UPDATED = "2026-12-18T09:00:00.000+0000"


@pytest.fixture(scope="session")
def database_url():
    dsn = os.getenv("JIRA_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set JIRA_TEST_DATABASE_URL to run the collector against a test PostgreSQL database")
    with psycopg.connect(dsn) as db:
        db.execute(files("jira_collector").joinpath("schema.sql").read_text(encoding="utf-8"), prepare=False)
    return dsn


@pytest.fixture
def config(database_url):
    config = Settings(
        search_url=f"https://{uuid4().hex}.example.test/rest/api/2/search",
        jql="project in (PAY, ORDERS) AND issueType = 'Bug'",
        capture_fields=("summary", "updated"), database_url=database_url,
        username="mock-user", password="mock-password", max_retries=0,
    )
    yield config
    with psycopg.connect(database_url) as db:
        db.execute("DELETE FROM jira_ingest.attachment_content WHERE cloud_id = %s", (config.site_id,))
        db.execute("DELETE FROM jira_ingest.issues WHERE cloud_id = %s", (config.site_id,))
        db.execute("DELETE FROM jira_ingest.checkpoints WHERE cloud_id = %s", (config.site_id,))


def issue(number: int, *, updated: str = UPDATED, file_ids: tuple[int, ...] = ()) -> dict:
    return {
        "id": str(number), "key": f"PAY-{number}",
        "fields": {
            "project": {"key": "PAY"}, "issuetype": {"name": "Bug"},
            "created": "2024-05-01T00:00:00.000+0000", "updated": updated,
            "summary": "Checkout timeout", "status": {"name": "Open"},
            "attachment": [
                {"id": str(i), "filename": "../../retry.log", "size": 3, "mimeType": "text/plain",
                 "content": f"/secure/attachment/{i}"}
                for i in file_ids
            ],
        },
    }


def page(rows, start=0, total=None):
    return httpx.Response(200, json={"issues": rows, "startAt": start, "total": len(rows) if total is None else total})


def date_condition(operator, date):
    return f'updated {operator}"{date:%Y/%m/%d %H:%M}"'


def route(req: httpx.Request) -> str:
    return req.url.path.partition("/rest/api/2/")[2] or req.url.path.lstrip("/")


def run(config: Settings, handler, mode="backfill", *, now=NOW, issue_key=None, log=None):
    async def scenario():
        async with (
            AsyncConnectionPool(config.database_url, open=False, min_size=0, max_size=config.db_pool_size,
                                kwargs={"autocommit": True}) as pool,
            httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http,
        ):
            collector = Collector(config, JiraClient(config, http), PostgresStorage(config, pool), log)
            return await collector.run(mode, now=now, issue_key=issue_key)

    loop = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop) as runner:
        return runner.run(scenario())


def db_rows(config: Settings, query: str, *params):
    with psycopg.connect(config.database_url) as db:
        return db.execute(query, (config.site_id, *params)).fetchall()


def payload(config, issue_id):
    (row,) = db_rows(
        config, "SELECT payload FROM jira_ingest.issues WHERE cloud_id = %s AND profile = %s AND issue_id = %s",
        config.profile, issue_id,
    )
    return row[0]


def checkpoint(config):
    matches = db_rows(
        config, "SELECT through_at FROM jira_ingest.checkpoints WHERE cloud_id = %s AND profile = %s", config.profile,
    )
    return matches[0][0].astimezone(timezone.utc).isoformat() if matches else None


def downloaded(config):
    return db_rows(
        config, """SELECT issue_id, attachment_id, content FROM jira_ingest.attachment_content
                   WHERE cloud_id = %s AND profile = %s ORDER BY issue_id, attachment_id""",
        config.profile,
    )


def test_backfill_uses_updated_only_pages_comments_and_leaves_files_disabled(config):
    config = replace(config, page_size=1, jql='project in (PAY, ORDERS) OR summary ~ "order by" ORDER BY priority DESC')

    def handler(req):
        assert req.method == "GET"
        scheme, value = req.headers["Authorization"].split()
        assert scheme == "Basic" and b64decode(value).decode() == "mock-user:mock-password"
        name = route(req)
        if name == "search":
            data = req.url.params
            local_upper = NOW.replace(second=0).astimezone()
            local_lower = subtract_months(local_upper.replace(tzinfo=None), 6)
            assert date_condition(">= ", local_lower) in data["jql"]
            assert date_condition("< ", local_upper) in data["jql"]
            assert data["jql"].startswith('(project in (PAY, ORDERS) OR summary ~ "order by") AND')
            assert data["jql"].endswith("ORDER BY priority DESC")
            assert data["expand"] == "changelog"
            assert data["fields"] == "summary,updated,project,issuetype,status,attachment"
            assert "created" not in data["jql"]
            if data["startAt"] == "1":
                cutoff = local_lower.astimezone(timezone.utc)
                rows = [
                    issue(2, updated=cutoff.isoformat()),
                    issue(3, updated=(cutoff - timedelta(seconds=1)).isoformat()),
                    issue(4, updated="2026-12-19T02:30:00Z"),
                    issue(1, file_ids=(10,)),
                ]
                rows[-1]["changelog"] = {"startAt": 0, "total": 2, "histories": [{"id": "99"}]}
                return page(rows, start=1, total=5)
            first = issue(1, file_ids=(10,))
            return page([first], total=5)
        if name.endswith("/comment"):
            start = int(req.url.params["startAt"])
            row = {"id": str(start + 1), "body": {"type": "doc"}, "visibility": {"type": "role", "value": "QE"}}
            return httpx.Response(200, json={"comments": [row], "startAt": start, "total": 2})
        pytest.fail("Download was attempted while disabled")

    result = run(config, handler)
    assert (result.selected, result.issue_workers, result.saved) == (2, 2, 2)
    assert result.attachments == {"disabled": 1}
    assert db_rows(config, "SELECT issue_id FROM jira_ingest.issues WHERE cloud_id = %s ORDER BY issue_id") == [
        ("1",), ("2",),
    ]
    defect = payload(config, "1")
    assert [row["id"] for row in defect["comments"]] == ["1", "2"]
    assert defect["comments"][0]["visibility"]["value"] == "QE"
    assert defect["changelog"]["histories"] == [{"id": "99"}]
    assert defect["changelog_complete"] is False
    assert set(defect["fields"]) == {"updated", "summary"}
    assert defect["attachments"][0]["status"] == "disabled"
    assert "content_stored" not in defect["attachments"][0]
    assert downloaded(config) == []
    assert result.checkpoint == "2026-12-19T02:30:00+00:00"


def test_parallel_downloads_are_bounded_and_reused(config):
    config = replace(config, fetch_attachments=True, fetch_comments=False, fetch_changelog=False,
                      issue_workers=3, attachment_workers=2, http_concurrency=3)
    active = peak = downloads = 0

    async def handler(req):
        nonlocal active, peak, downloads
        if route(req) == "search":
            return page([issue(i, file_ids=(10 * i, 10 * i + 1)) for i in range(1, 6)])
        assert route(req).startswith("secure/attachment/")
        downloads += 1
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.015)
        active -= 1
        return httpx.Response(200, content=b"log")

    result = run(config, handler)
    assert (result.issue_workers, peak, downloads) == (3, 2, 10)
    assert result.attachments == {"downloaded": 10}
    defect = payload(config, "1")
    assert downloaded(config)[0] == ("1", "10", b"log")
    assert defect["attachments"][0]["filename"] == "../../retry.log"
    assert defect["attachments"][0]["content_stored"] is True
    assert run(config, handler).attachments == {"cached": 10}
    assert downloads == 10


def test_missed_run_delta_and_attachment_failure_keep_checkpoint(config, tmp_path):
    config = replace(config, fetch_attachments=True, fetch_comments=False, fetch_changelog=False, log_dir=tmp_path)
    failure = True

    def seed(req):
        assert route(req) == "search"
        return page([])

    first = run(config, seed)
    next_run = NOW.replace(day=22)

    def delta(req):
        if route(req) == "search":
            statement = req.url.params["jql"]
            assert date_condition(">= ", NOW.replace(second=0, minute=15).astimezone()) in statement
            assert date_condition("< ", next_run.replace(second=0).astimezone()) in statement
            return page([issue(1, updated="2026-12-20T02:30:00Z", file_ids=(10, 11))])
        if route(req).endswith("/11") and failure:
            return httpx.Response(503)
        return httpx.Response(200, content=b"log")

    with pytest.raises(JiraError, match="checkpoint was kept"):
        run(config, delta, "delta", now=next_run, log=RunLog(config, clock=lambda: next_run))
    date = next_run.astimezone().date().isoformat()
    failed = [json.loads(line) for line in (tmp_path / f"default-{date}.log").read_text().splitlines()]
    assert failed[-2]["event"] == "defect_failed"
    assert failed[-2]["issue_key"] == "PAY-1"
    assert failed[-2]["jira_status"] == "Open"
    assert failed[-1]["event"] == "run_failed"
    assert checkpoint(config) == first.checkpoint
    assert downloaded(config) == [("1", "10", b"log")]
    assert not db_rows(config, "SELECT 1 FROM jira_ingest.issues WHERE cloud_id = %s")
    failure = False
    recovered = run(config, delta, "delta", now=next_run)
    assert recovered.attachments == {"cached": 1, "downloaded": 1}
    assert recovered.checkpoint == "2026-12-22T02:30:00+00:00"


def test_targeted_rerun_and_rolling_expiry(config):
    config = replace(config, fetch_attachments=True, fetch_comments=False, fetch_changelog=False)
    original = issue(1, updated="2026-06-19T14:00:00Z", file_ids=(10,))
    rows = [original]

    def handler(req):
        if route(req) == "search":
            if 'key = "' in req.url.params["jql"]:
                assert 'key = "PAY-1"' in req.url.params["jql"]
            return page(rows)
        return httpx.Response(200, content=b"log")

    checkpoint = run(config, handler).checkpoint
    repaired = run(config, handler, "issue", issue_key="PAY-1")
    assert repaired.attachments == {"cached": 1}
    assert repaired.checkpoint == checkpoint
    rows.clear()
    later = run(config, handler, "delta", now=NOW.replace(day=20))
    assert later.expired_or_out_of_scope == 1
    assert not downloaded(config)
    assert not db_rows(config, "SELECT 1 FROM jira_ingest.issues WHERE cloud_id = %s")


def test_changed_attachment_manifest_removes_old_bytes(config):
    config = replace(config, fetch_attachments=True, fetch_comments=False, fetch_changelog=False)
    current = issue(1, file_ids=(10, 11))

    def handler(req):
        if route(req) == "search":
            return page([current])
        return httpx.Response(200, content=b"log")

    run(config, handler)
    assert downloaded(config) == [("1", "10", b"log"), ("1", "11", b"log")]
    current = issue(1, updated="2026-12-19T02:29:00Z", file_ids=(11,))
    run(config, handler, "issue", issue_key="PAY-1")
    assert downloaded(config) == [("1", "11", b"log")]
    assert [item["id"] for item in payload(config, "1")["attachments"]] == ["11"]


def test_retry_wait_over_limit_keeps_checkpoint(config):
    config = replace(config, max_retries=2, max_retry_wait_seconds=1)
    calls = 0

    def handler(req):
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "600"})

    with pytest.raises(JiraError, match="HTTP 429"):
        run(config, handler)
    assert calls == 1
    assert checkpoint(config) is None


def test_attachment_limits_and_global_request_cap(config):
    config = replace(config, fetch_attachments=True, fetch_comments=False, fetch_changelog=False,
                      issue_workers=4, attachment_workers=4, http_concurrency=2,
                      attachment_max_bytes=8)
    rows = [issue(i, file_ids=(i,)) for i in range(1, 5)]
    rows[0]["fields"]["attachment"][0]["size"] = 100
    rows[1]["fields"]["attachment"][0].pop("size")
    active = peak = 0

    async def handler(req):
        nonlocal active, peak
        if route(req) == "search":
            return page(rows)
        attachment_id = route(req).split("/")[-1]
        assert attachment_id != "1"
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        if attachment_id == "2":
            return httpx.Response(200, content=b"long attachment")
        if attachment_id == "3":
            return httpx.Response(403)
        return httpx.Response(200, content=b"log")

    result = run(config, handler)
    assert peak == 2
    assert result.attachments == {"too_large": 2, "unavailable": 1, "downloaded": 1}
    assert downloaded(config) == [("4", "4", b"log")]


def test_a_search_page_failure_cannot_advance_the_checkpoint(config):
    baseline = run(config, lambda req: page([]))

    def handler(req):
        if req.url.params["startAt"] == "1":
            return httpx.Response(503)
        return page([issue(1)], total=2)

    with pytest.raises(JiraError, match="HTTP 503"):
        run(config, handler, "delta", now=NOW.replace(day=20))
    assert checkpoint(config) == baseline.checkpoint
    assert not db_rows(config, "SELECT 1 FROM jira_ingest.issues WHERE cloud_id = %s")


def test_attachment_redirect_rejects_a_different_server(config):
    config = replace(config, fetch_attachments=True, fetch_comments=False)
    requests = []

    def handler(req):
        requests.append(req)
        if route(req) == "search":
            return page([issue(1, file_ids=(10,))])
        return httpx.Response(302, headers={"Location": "https://other.example.test/file"})

    with pytest.raises(JiraError, match="checkpoint was kept"):
        run(config, handler)
    assert len(requests) == 2
    assert all(request.url.host == httpx.URL(config.site_url).host for request in requests)
    assert checkpoint(config) is None

def test_two_runs_cannot_share_the_same_site_checkpoint(config):
    with psycopg.connect(config.database_url, autocommit=True) as db:
        key = f"defect-watchdog/jira/{config.site_id}/{config.profile}"
        db.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
        with pytest.raises(CollectionLocked, match="already active"):
            run(config, lambda req: pytest.fail("An overlapping run made an HTTP request"))


def test_collections_on_one_site_have_isolated_checkpoints_and_rows(config):
    first = replace(config, profile="payments", fetch_comments=False, fetch_changelog=False)
    second = replace(first, profile="orders")
    original = issue(1, updated="2026-06-19T14:00:00Z")

    def seed(req):
        assert route(req) == "search"
        return page([original])

    first_checkpoint = run(first, seed).checkpoint
    assert checkpoint(second) is None
    assert run(second, seed).checkpoint == first_checkpoint
    assert payload(first, "1")["profile"] == "payments"
    assert payload(second, "1")["profile"] == "orders"

    later = NOW.replace(day=20)
    result = run(first, lambda req: page([]), "delta", now=later)
    assert result.expired_or_out_of_scope == 1
    assert checkpoint(first) == result.checkpoint
    assert checkpoint(second) == first_checkpoint
    assert payload(second, "1")["key"] == "PAY-1"


def test_one_hundred_defects_use_five_workers_and_log_each_status(config, tmp_path):
    config = replace(config, profile="payments", issue_workers=5, log_dir=tmp_path, fetch_changelog=False)
    run(config, lambda req: page([]), now=NOW.replace(day=18))
    parallel_requests = 0
    peak = 0
    first_wave = None

    async def handler(req):
        nonlocal parallel_requests, peak, first_wave
        if route(req) == "search":
            data = req.url.params
            if data["startAt"] == "50":
                return page([issue(i) for i in range(51, 101)], start=50, total=100)
            return page([issue(i) for i in range(1, 51)], total=100)
        assert route(req).endswith("/comment")
        if first_wave is None:
            first_wave = asyncio.Event()
        parallel_requests += 1
        peak = max(peak, parallel_requests)
        if parallel_requests == 5:
            first_wave.set()
        await asyncio.wait_for(first_wave.wait(), timeout=8)
        await asyncio.sleep(0.003)
        parallel_requests -= 1
        return httpx.Response(200, json={"comments": [{"id": "1", "body": "private body"}], "total": 1})

    result = run(config, handler, "delta", log=RunLog(config, clock=lambda: NOW))
    assert (result.search_matches, result.selected, result.issue_workers, result.saved, peak) == (100, 100, 5, 100, 5)
    date = NOW.astimezone().date().isoformat()
    raw_log = (tmp_path / f"payments-{date}.log").read_text(encoding="utf-8")
    assert "private body" not in raw_log and "mock-password" not in raw_log
    events = [json.loads(line) for line in raw_log.splitlines()]
    assert len({event["run_id"] for event in events}) == 1
    assert events[2]["event"] == "jira_search_completed"
    assert events[2]["jira_matches"] == 100 and events[2]["workers"] == 5
    fetched = [event for event in events if event["event"] == "defect_fetched"]
    assert {event["issue_key"] for event in fetched} == {f"PAY-{n}" for n in range(1, 101)}
    assert all(event["outcome"] == "fetched" and event["jira_status"] == "Open" for event in fetched)
    assert events[-1]["event"] == "run_completed" and events[-1]["saved"] == 100


def test_config_and_profile_overrides(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "JIRA_SEARCH_URL=https://example.test/rest/api/2/search?jql=\n"
        'JIRA_JQL="project in (PAY, ORDERS) AND issueType = \'Task\'"\n'
        "JIRA_FIELDS=project,summary,customfield_21807\n"
        "JIRA_USERNAME=demo\nJIRA_PASSWORD='example # password'\nJIRA_FETCH_ATTACHMENTS=true\n"
        "JIRA_ISSUE_WORKERS=5\nCOLLECTOR_DATABASE_URL=postgresql://example/staging\n",
        encoding="utf-8",
    )
    config = Settings.load(env)
    assert config.search_url == "https://example.test/rest/api/2/search"
    assert config.capture_fields == ("project", "summary", "customfield_21807")
    assert config.password == "example # password"
    assert config.fetch_attachments and config.issue_workers == 5
    assert "example # password" not in repr(config)
    assert "postgresql://" not in repr(config)
    profile = tmp_path / ".env.orders"
    profile.write_text("COLLECTOR_PROFILE=orders\nJIRA_JQL=project = ORDERS\nJIRA_ISSUE_WORKERS=3\n", encoding="utf-8")
    override = Settings.load(env, profile_file=profile)
    assert (override.profile, override.jql, override.issue_workers) == ("orders", "project = ORDERS", 3)
    assert override.password == config.password


def test_log_uses_the_host_local_day(tmp_path):
    config = Settings(search_url="https://example.test/rest/api/2/search", profile="payments", log_dir=tmp_path)
    local_end = datetime(2026, 12, 19, 23, 59).astimezone(timezone.utc)
    local_start = datetime(2026, 12, 20, 0, 0).astimezone(timezone.utc)
    RunLog(config, clock=lambda: local_end).write("run_started")
    RunLog(config, clock=lambda: local_end).write("run_completed")
    RunLog(config, clock=lambda: local_start).write("run_started")
    assert len((tmp_path / "payments-2026-12-19.log").read_text().splitlines()) == 2
    row = json.loads((tmp_path / "payments-2026-12-20.log").read_text())
    assert datetime.fromisoformat(row["timestamp"]) == local_start


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ("", True),
        ("JIRA_FETCH_CHANGELOG=false\n", False),
        ("JIRA_FETCH_CHANGELOG=true\n", True),
    ],
)
def test_refresh_settings_and_changelog_flag(tmp_path, extra, expected):
    env = tmp_path / ".env"
    env.write_text(
        "JIRA_SEARCH_URL=https://example.test/rest/api/2/search?jql=\n"
        "JIRA_JQL=project = PAY\nJIRA_FIELDS=summary\n"
        "JIRA_USERNAME=demo\nJIRA_PASSWORD=fake\n"
        "COLLECTOR_DATABASE_URL=postgresql://example/test\n"
        "JIRA_HISTORY_MONTHS=4\nJIRA_DELTA_OVERLAP_MINUTES=30\nJIRA_FETCH_COMMENTS=false\n"
        "JIRA_ATTACHMENT_WORKERS=2\nJIRA_PAGE_SIZE=25\nJIRA_ATTACHMENT_MAX_MB=10\n"
        "JIRA_REQUEST_TIMEOUT_SECONDS=20\n"
        + extra,
        encoding="utf-8",
    )
    config = Settings.load(env)
    assert (config.history_months, config.overlap_minutes, config.fetch_comments, config.fetch_changelog) == (
        4, 30, False, expected,
    )
    assert (config.attachment_workers, config.page_size, config.attachment_max_bytes, config.timeout_seconds) == (
        2, 25, 10 * 1024 * 1024, 20,
    )

def test_init_db_config_requires_only_a_postgres_connection(tmp_path):
    env = tmp_path / "database.env"
    env.write_text("COLLECTOR_DATABASE_URL=postgresql://example/staging\n", encoding="utf-8")
    config = Settings.load(env, need_jira=False)
    assert config.database_url == "postgresql://example/staging"
    assert config.search_url == ""


def test_calendar_month_subtraction_handles_end_of_month():
    assert subtract_months(datetime(2026, 8, 31, tzinfo=timezone.utc), 6).day == 28



def test_split_jql_ignores_order_by_inside_text_values():
    assert split_jql("summary ~ 'order by' OR project = PAY ORDER BY priority DESC") == (
        "summary ~ 'order by' OR project = PAY", "ORDER BY priority DESC",
    )


def test_blank_fields_setting_requests_all(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "JIRA_SEARCH_URL=https://example.test/rest/api/2/search\n"
        "JIRA_JQL=project = PAY\nJIRA_FIELDS=\n"
        "JIRA_USERNAME=demo\nJIRA_PASSWORD=fake\n"
        "COLLECTOR_DATABASE_URL=postgresql://example/test\n",
        encoding="utf-8",
    )
    config = Settings.load(env)
    assert config.capture_fields == ()
    assert config.fields == ("*all",)


def test_all_fields_and_multiple_issue_types_share_one_search_page(config):
    config = replace(
        config, jql="project = PAY AND issuetype in ('Bug', 'Task')", capture_fields=(),
        fetch_comments=False, fetch_changelog=False,
    )
    bug, task = issue(1, file_ids=(11,)), issue(2)
    bug["fields"]["comment"] = {"comments": [{"id": "5", "body": "Example inline comment"}]}
    task["fields"]["issuetype"]["name"] = "Task"
    task["fields"]["customfield_21807"] = {"value": "Example"}
    calls = []

    def handler(req):
        calls.append(req)
        assert route(req) == "search"
        assert req.url.params["fields"] == "*all"
        assert "issuetype in ('Bug', 'Task')" in req.url.params["jql"]
        return page([bug, task])

    result = run(config, handler)
    assert (result.selected, result.saved, len(calls)) == (2, 2, 1)
    assert db_rows(config, "SELECT issue_type FROM jira_ingest.issues WHERE cloud_id = %s ORDER BY issue_id") == [
        ("Bug",), ("Task",),
    ]
    saved_bug, saved_task = payload(config, "1"), payload(config, "2")
    assert "comment" not in saved_bug["fields"] and saved_bug["comments"] is None
    assert saved_bug["attachments"][0]["status"] == "disabled"
    assert saved_task["fields"]["customfield_21807"] == {"value": "Example"}


def test_backfill_uses_new_jql_scope_and_requested_custom_fields(config):
    config = replace(config, fetch_comments=False, fetch_changelog=False, capture_fields=("summary", "customfield_21807"))
    run(config, lambda req: page([issue(1), issue(2)]))
    narrower = replace(config, jql="project = PAY AND priority = High")
    row = issue(2)
    row["fields"]["customfield_21807"] = {"value": "Example"}
    row["changelog"] = {"startAt": 0, "total": 1, "histories": [{"id": "9"}]}

    def handler(req):
        assert "(project = PAY AND priority = High) AND" in req.url.params["jql"]
        assert "expand" not in req.url.params
        return page([row])

    result = run(narrower, handler)
    assert result.expired_or_out_of_scope == 1
    assert db_rows(config, "SELECT issue_id FROM jira_ingest.issues WHERE cloud_id = %s") == [("2",)]
    saved = payload(narrower, "2")
    assert saved["fields"] == {"summary": "Checkout timeout", "customfield_21807": {"value": "Example"}}
    assert saved["changelog"] is None

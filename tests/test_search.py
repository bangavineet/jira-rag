from hashlib import sha256
from importlib.resources import files
import os
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from jira_indexing.pipeline import Settings as IndexSettings
from jira_indexing.pipeline import index, initialize as init_index
from jira_processing.pipeline import Settings as ExtractionSettings
from jira_processing.pipeline import initialize as init_extraction
from jira_search.detail import issue_detail
from jira_search.service import Settings, excerpt, jira_url, keyword_terms, search


class TestEncoder:
    __test__ = False
    fingerprint = "test-hybrid"
    dimensions = 3

    def encode(self, texts):
        return [
            [0.6, 0.8, 0.0] if "ERR-718, bank" in text else
            [0.0, 0.0, 1.0] if "Job summary" in text else
            [1.0, 0.0, 0.0]
            for text in texts
        ]


def test_query_terms_keep_error_codes_and_excerpt_is_bounded():
    words = keyword_terms("Did we see ERR-718 or 401 in Jira? ERR-718")
    assert "err-718" in words and "401" in words and words.count("err-718") == 1
    snippet = excerpt("before " * 70 + "ERR-718 returned" + " after" * 70, words, 100)
    assert len(snippet) <= 100 and "ERR-718" in snippet and snippet.startswith("…")


def test_issue_links_use_the_source_jira_url():
    assert jira_url("https://jira.example/browse/PAY-1", "PAY-1") == "https://jira.example/browse/PAY-1"
    assert jira_url("https://user:secret@jira.example/browse/PAY-1", "PAY-1") is None
    assert jira_url("https://jira.example/browse/PAY-2", "PAY-1") is None
    assert jira_url("https://jira.example/\nbrowse/PAY-1", "PAY-1") is None


def test_search_settings_reuse_model_and_allow_read_only_connection(tmp_path):
    common = tmp_path / ".env"
    common.write_text(
        "COLLECTOR_DATABASE_URL=postgresql://example/ingest\n"
        "JIRA_SEARCH_DATABASE_URL=postgresql://example/search\n"
        "JIRA_INDEX_MODEL_DIR=./model\nJIRA_SEARCH_QUERY_PREFIX=\nJIRA_SEARCH_LIMIT=4\n",
        encoding="utf-8",
    )
    profile = tmp_path / ".env.qa"
    profile.write_text("COLLECTOR_PROFILE=qa\nJIRA_SEARCH_SOURCES_PER_ISSUE=2\n", encoding="utf-8")
    settings = Settings.load(common, profile)
    assert settings.database_url == "postgresql://example/search"
    assert "postgresql" not in repr(settings)
    assert settings.model_dir == tmp_path / "model"
    assert (settings.profile, settings.query_prefix, settings.issue_limit, settings.source_limit) == ("qa", "", 4, 2)


def test_hybrid_ranking_links_source_references_and_filters():
    dsn = os.getenv("JIRA_INDEX_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set JIRA_INDEX_TEST_DATABASE_URL to test the hybrid SQL with pgvector")
    site, profile = uuid4(), "search_" + uuid4().hex[:12]
    settings = Settings(dsn, profile=profile, source_limit=2)
    model = TestEncoder()
    with psycopg.connect(dsn, autocommit=True, prepare_threshold=None) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute(files("jira_collector").joinpath("schema.sql").read_text(encoding="utf-8"), prepare=False)
        init_extraction(ExtractionSettings(dsn, profile=profile))
        init_index(IndexSettings(dsn, profile=profile))
        try:
            for number, project, kind, passages in (
                ("10", "PAY", "Bug", [
                    ("field", "summary", "Jira field summary, lines 1–1", "Intermittent checkout stalls"),
                ]),
                ("20", "PAY", "Task", [
                    ("field", "summary", "Jira field summary, lines 1–1", "Housekeeping"),
                    ("field", "components", "Jira field components, lines 1–2", "Checkout\nCard Payments"),
                    ("field", "labels", "Jira field labels, lines 1–1", "regression"),
                    ("comment", "91", "Jira comment 91, lines 1–1", "ERR-718, bank confirmed the retry timeout."),
                    ("history", "75", "Jira change 75, lines 1–1", "status: Open → In Progress"),
                    ("attachment", "55", "gateway.log, lines 1–2", "Waiting for response\nERR-718, bank timeout"),
                ]),
                ("30", "ORDERS", "Bug", [
                    ("field", "summary", "Jira field summary, lines 1–1", "Job summary"),
                    ("field", "customfield_21807", "Jira field customfield_21807, lines 1–1", "Payments"),
                ]),
            ):
                key = (site, profile, number)
                staged_at = conn.execute(
                    """INSERT INTO jira_ingest.issues
                          (cloud_id, profile, issue_id, issue_key, project_key, issue_type, updated_at, payload)
                       VALUES (%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,%s) RETURNING staged_at""",
                    (*key, f"{project}-{number}", project, kind, Jsonb({"url": f"https://jira.example/browse/{project}-{number}"})),
                ).fetchone()[0]
                conn.execute(
                    """INSERT INTO jira_extract.runs
                           (cloud_id, profile, issue_id, source_staged_at, processor_version, state, attachment_outcomes)
                       VALUES (%s,%s,%s,%s,'synthetic','ready','[]'::jsonb)""", (*key, staged_at),
                )
                for ordinal, (source_kind, source_id, locator, body) in enumerate(passages):
                    conn.execute(
                        """INSERT INTO jira_extract.passages
                               (cloud_id, profile, issue_id, ordinal, source_kind, source_id, locator, body, text_hash)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (*key, ordinal, source_kind, source_id, locator, body, sha256(body.encode()).hexdigest()),
                    )
            assert index(IndexSettings(dsn, profile=profile), 20, model=model)["indexed"] == 9

            result = search(settings, "What was ERR-718 at the bank?", model=model)
            first = result["issues"][0]
            assert first["jira_key"] == "PAY-20"
            assert first["jira_url"] == "https://jira.example/browse/PAY-20"
            refs = first["references"]
            assert {ref["source_id"] for ref in refs} == {"91", "55"}
            assert all(set(ref["matched_by"]) == {"semantic", "keyword"} for ref in refs)
            assert any("gateway.log, lines 1–2" in ref["locator"] for ref in refs)
            assert search(settings, "PAY-10 ERR-718", model=model)["issues"][0]["jira_key"] == "PAY-10"

            only_task = search(settings, "checkout retry", projects=("pay",), issue_types=("TASK",), model=model)
            assert [item["jira_key"] for item in only_task["issues"]] == ["PAY-20"]
            application = [
                {"projects": ["PAY"], "fields": {"components": ["card payments"], "labels": ["regression"]}},
                {"projects": ["ORDERS"], "fields": {"customfield_21807": ["Payments"]}},
            ]
            scoped = search(settings, "checkout retry", application_rules=application, model=model)
            assert {item["jira_key"] for item in scoped["issues"]} == {"PAY-20", "ORDERS-30"}
            application[0]["fields"]["labels"] = ["unrelated"]
            scoped = search(settings, "checkout retry", application_rules=application, model=model)
            assert [item["jira_key"] for item in scoped["issues"]] == ["ORDERS-30"]

            details = issue_detail(settings, " pay-20 ", jira_url=first["jira_url"], limit=4)
            assert details["found"] and details["jira_key"] == "PAY-20" and details["jira_url"] == first["jira_url"]
            assert details["project"] == "PAY" and details["issue_type"] == "Task"
            assert details["fields"][0]["source_id"] == "summary"
            assert "bank confirmed" in details["comments"][0]["text"]
            assert details["history"][0]["text"] == "status: Open → In Progress"
            assert details["attachments"][0]["locator"] == "gateway.log, lines 1–2"
            assert details["next_offset"] == 4
            remaining = issue_detail(settings, "PAY-20", limit=4, offset=details["next_offset"])
            assert [item["source_id"] for item in remaining["fields"]] == ["components", "labels"]
            assert remaining["next_offset"] is None and not remaining["attachments"]
            attachment = issue_detail(settings, "PAY-20", source_type="attachment", source_id="55")
            assert attachment["attachments"] == details["attachments"]
            assert not attachment["fields"] and not attachment["comments"]
            missing_source = issue_detail(settings, "PAY-20", source_type="attachment", source_id="999")
            assert missing_source["found"] and not missing_source["attachments"]
            assert not issue_detail(Settings(dsn, profile="other_" + profile), "PAY-20")["found"]
            assert not issue_detail(settings, "PAY-999")["found"]

            conn.execute(
                "UPDATE jira_ingest.issues SET staged_at=staged_at + interval '1 second' WHERE cloud_id=%s AND issue_id='20'",
                (site,),
            )
            assert search(settings, "ERR-718", issue_keys=("PAY-20",), model=model)["count"] == 0
            assert not issue_detail(settings, "PAY-20")["found"]
        finally:
            conn.execute("DELETE FROM jira_ingest.issues WHERE cloud_id=%s", (site,))
            conn.execute("DELETE FROM jira_index.collections WHERE profile=%s", (profile,))

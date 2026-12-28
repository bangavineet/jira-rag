import asyncio
from datetime import timedelta
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
import pytest

from jira_mcp.server import EvidenceTools, Settings, application_rules, merge_scenarios
from jira_search.service import Settings as SearchSettings


def test_named_application_rules_are_normalized_and_require_selectors():
    rules = application_rules(
        '{"Payments":[{"projects":["pay"]},{"projects":["shared"],"fields":{"components":["Checkout"]}}]}',
    )
    assert rules["payments"] == [
        {"projects": ["PAY"], "fields": {}},
        {"projects": ["SHARED"], "fields": {"components": ["Checkout"]}},
    ]
    with pytest.raises(ValueError, match="needs a project or a field"):
        application_rules('{"Payments":[{}]}')
    with pytest.raises(ValueError, match="custom field IDs"):
        application_rules('{"Payments":[{"fields":{"description":["any match"]}}]}')


def issue(key, source):
    return {"jira_key": key, "jira_url": f"https://jira.example/browse/{key}", "references": [
        {"source_id": source, "source_type": "comment", "locator": f"Comment {source}"},
    ]}


def test_regression_deduplicates_and_prioritizes_coverage():
    result = merge_scenarios(
        "Payments", "Checkout retry",
        [("Timeout", [issue("PAY-1", "10"), issue("PAY-2", "21")]),
         ("Duplicate charge", [issue("PAY-3", "30"), issue("PAY-1", "11")])],
        2, 3,
    )
    assert [item["jira_key"] for item in result["issues"]] == ["PAY-1", "PAY-3"]
    assert [ref["source_id"] for ref in result["issues"][0]["references"]] == ["10", "11"]
    assert result["scenarios"][1]["matches"][0]["jira_key"] == "PAY-3"


def test_regression_calls_search_in_shared_scope_for_every_scenario(monkeypatch):
    rules = {"payments": [{"projects": ["PAY"], "fields": {}}]}
    tools = EvidenceTools(Settings(True, SearchSettings("example", issue_limit=50), rules))
    seen = []

    def mock_search(query, mapping, **filters):
        seen.append((query, mapping, filters))
        return {"issues": [issue("PAY-1", "10")]}

    monkeypatch.setattr(tools, "run_search", mock_search)
    result = tools.regression("Payments", "Checkout retry", ["Gateway timeout", "Duplicate charge"])
    assert [row[0] for row in seen] == ["Checkout retry\nGateway timeout", "Checkout retry\nDuplicate charge"]
    assert all(row[1] == rules["payments"] and row[2]["limit"] == 4 for row in seen)
    assert len(result["issues"]) == 1
    tools.focused("Checkout retry", application="Payments")
    assert seen[-1][2]["limit"] == 12
    with pytest.raises(ToolError, match="Unknown application"):
        tools.regression("Unknown", "Checkout retry")


def test_windows_mcp_stdio_discovers_tools_and_respects_disabled_setting(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("JIRA_MCP_ENABLED=false\n", encoding="utf-8")
    workspace = Path(__file__).resolve().parents[1]

    async def check():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "jira_mcp", "--env-file", str(env_file)], cwd=workspace,
        )
        timeout = timedelta(seconds=15)
        async with stdio_client(params) as (read, write), ClientSession(read, write, read_timeout_seconds=timeout) as client:
            await client.initialize()
            tools = await client.list_tools()
            assert {tool.name for tool in tools.tools} == {
                "jira_evidence_status", "search_jira_defects", "find_jira_regression_evidence",
                "get_jira_issue_detail", "report_jira_defects",
            }
            assert all(tool.annotations.readOnlyHint for tool in tools.tools)
            assert all(tool.outputSchema for tool in tools.tools)
            result = await client.call_tool("jira_evidence_status", {})
            assert result.structuredContent["enabled"] is False
            blocked = await client.call_tool("search_jira_defects", {"query": "Payment retry"})
            assert blocked.isError and "disabled" in blocked.content[0].text
            blocked = await client.call_tool("get_jira_issue_detail", {"issue_key": "PAY-241"})
            assert blocked.isError and "disabled" in blocked.content[0].text
            blocked = await client.call_tool("report_jira_defects", {
                "start_date": "2026-06-01", "end_date": "2026-06-30",
            })
            assert blocked.isError and "disabled" in blocked.content[0].text

    asyncio.run(check())

# Windows runbook 3 · Copilot Agent and Jira MCP

Use VS Code on the **Windows client** with the JiraRAG project open. Finish the [one-time setup](WINDOWS_RUNBOOK.md) and keep one searchable Jira key for testing. You can test one issue before running a full backfill.

Use the **Jira Defects** agent for normal questions. The [workspace configuration](.vscode/mcp.json) tells VS Code to start `.venv\Scripts\python.exe -m jira_mcp --env-file .env` from the project folder. When the agent calls a Jira tool, that server reads PostgreSQL and returns the result to Copilot. Paste prompts into **Copilot Chat** and run PowerShell commands in the **Terminal**.

## 1. Connect the MCP server

1. Sign in to GitHub Copilot in VS Code with your enterprise account. Check that your enterprise allows this MCP server. The project already includes `.vscode\mcp.json`. [Enterprise MCP policy](https://docs.github.com/en/copilot/concepts/enterprise/mcp-management)
2. In the shared `.env`, use the read-only `JIRA_SEARCH_DATABASE_URL` from setup. Replace the example application name and Jira project key below. Start with evidence disabled.

```dotenv
JIRA_MCP_ENABLED=false
JIRA_MCP_APPLICATIONS='{"Payments":[{"projects":["PAY"]}]}'
```

3. Press **Ctrl+Shift+P**, choose **MCP: List Servers → jira-defect-watchdog → Start Server**, and accept the trust prompt for this workspace if shown. In Copilot Chat, select **Agent** and enable the Jira tools under **Configure Tools**. [VS Code MCP controls](https://code.visualstudio.com/docs/agents/run/manage-mcp-servers)
4. Ask **“Call `jira_evidence_status` and show the result.”** You should see `enabled: false`. For an approved shared collection, change `JIRA_MCP_ENABLED` to `true`, restart the MCP server, and call the status tool again.

**Check** — `enabled: true`, the expected profile, and the application name in lowercase. The collector uses the Jira service ID. Copilot users sign in with their enterprise GitHub accounts.

## 2. Ask the Jira Defects agent a question

1. On the Windows client, update your checkout or copy the [agent profile](.github/agents/jira-defects.agent.md) to `.github\agents\jira-defects.agent.md` under the same project folder that contains `.vscode\mcp.json`.
2. Complete the MCP connection check above. Start a new VS Code Copilot chat in the project and select **Jira Defects** from the agent dropdown. If it is missing, confirm the file appears under **Agent Customizations → Agents** and reopen the project. [VS Code custom agents](https://code.visualstudio.com/docs/agent-customization/custom-agents)
3. Replace `PAY-241` with a Jira key you have already indexed and paste this question into chat.

   > What happened in PAY-241? Show me the Jira link and one comment or other source that explains the defect.

**Check** — Expand the tool call. The agent should select `get_jira_issue_detail`, return `found: true`, and cite the expected key and source. Try these prompts with your own application and dates to check search and reporting.

- “Have we seen checkout timeouts after a retry in Payments?”
- “How many Payments defects were updated each week in June 2026? Break the counts down by priority.”

### Regression example and the JSON Copilot sends

Select **Jira Defects** and paste this prompt. Replace `Payments` with an application configured in `.env`.

> I’m writing regression tests for Payments checkout retries after a gateway timeout. Use past Jira defects to suggest tests for duplicate charges, lost gateway responses, and timeouts after order creation. Cite the defects behind each test.

Copilot learns the argument format from the input schema that the MCP server publishes through `tools/list`. For `find_jira_regression_evidence`, FastMCP builds the schema from the Python type hints. `application` and `feature` are required strings. `scenarios` is an optional list of strings. Copilot converts the question into arguments like these internally.

```json
{
  "application": "Payments",
  "feature": "Retry checkout after a gateway timeout",
  "scenarios": [
    "Duplicate charges after retry",
    "Lost gateway response",
    "Timeout after order creation"
  ]
}
```

**Check** — Expand the tool call in chat to see the arguments and scenario results. The tool searches each scenario and merges duplicate issues. Copilot uses the returned Jira references to draft tests and can flag scenarios with little supporting evidence.

## 3. Check the tools directly

### Working example with one Jira defect

1. In the VS Code PowerShell terminal, run this from the project folder. Replace `PAY-241` with a Jira key you collected and indexed during setup.

```powershell
$jiraKey = 'PAY-241'
.\.venv\Scripts\python.exe -m jira_search $jiraKey --issue-key $jiraKey --limit 1 --json
```

   Expect `count: 1` and the key and Jira URL. Keep that result for comparison. If the count is zero, complete [the one-issue setup check](WINDOWS_RUNBOOK.md#5-put-the-model-on-the-client-and-test-one-jira-issue) first.

2. Paste the following into **Copilot Chat → Agent**. Replace `PAY-241` in both places. Approve the Jira tool call if VS Code prompts you.

```text
Use the tools from jira-defect-watchdog for this test.

1. Call search_jira_defects with {"query":"PAY-241","issue_keys":["PAY-241"],"limit":1}.
2. If it returns an issue, call get_jira_issue_detail with that issue's jira_key as issue_key. Pass its jira_url if available.
3. Show the Jira key, the link, and one source ID and locator from the detail result. If the search is empty, say that the issue was not found in the index.
```

3. Expand both tool calls in the chat. `search_jira_defects` should return `count: 1`. `get_jira_issue_detail` should return `found: true` and the same Jira key and URL as the terminal check. Open the link and check the cited source. If Copilot replies without a tool call, enable the two Jira tools under **Configure Tools**. You can also type `#` in the chat input to pick a specific tool. [VS Code tool selection](https://code.visualstudio.com/learn/agents/1-using-tools-with-agents)

### Other tool examples

Replace the example Jira key, application and dates with your own. Ask Copilot to call the tool using the arguments shown.

| MCP tool | Purpose | Example arguments |
| --- | --- | --- |
| `jira_evidence_status` | Check the connection, profile, and application names. | `{}` |
| `search_jira_defects` | Find similar defects using keywords and vectors. | `{"query":"checkout timeout after retry","application":"Payments"}` |
| `get_jira_issue_detail` | Read indexed fields, comments, history, and attachment references for one Jira key. | `{"issue_key":"PAY-241"}` |
| `find_jira_regression_evidence` | Find and combine prior defects across test scenarios. | `{"application":"Payments","feature":"Retry checkout after timeout","scenarios":["Duplicate charge","Lost response"]}` |
| `report_jira_defects` | Count collected defects and return trends. Filter or group by application, project, status and priority. | `{"start_date":"2026-06-01","end_date":"2026-06-30","applications":["Payments"],"group_by":["status","priority"],"interval":"week","time_zone":"Asia/Kolkata"}` |

For more issue detail, pass the returned `next_offset` as `offset` with the same filters.

For the report example, compare `total_count` with this query in **pgAdmin Query Tool** on the Windows client, connected to the JiraRAG database. It matches the example when Payments maps to `PAY`. Use the same project, dates, and time zone in both checks.

```sql
SELECT count(*) FROM jira_index.reporting_issues
WHERE profile = 'default' AND project_key = 'PAY'
  AND updated_at >= TIMESTAMPTZ '2026-06-01 00:00:00+05:30'
  AND updated_at <  TIMESTAMPTZ '2026-07-01 00:00:00+05:30';
```

Reports default to updated date in UTC. Pass `"date_basis":"created"` to count by creation date. Status and priority come from the latest collected snapshot. For an older install, use [setup step 3](WINDOWS_RUNBOOK.md#3-create-the-jirarag-tables-and-grant-access) if the reporting view needs setting up.

## 4. Check a root cause before raising a defect

Try this prompt in Copilot Agent.

> Find earlier Payments defects with checkout timeouts and duplicate charges. Use issue detail for the best matches. Cite the Jira key and source for each documented cause. Label suspected causes and tell me what to verify in the new defect.

**Check** — The answer cites a comment, resolution field, attachment reference, or indexed Root Cause field that supports the historical cause. If your team stores root cause in a Jira custom field, include its `customfield_...` ID in `JIRA_FIELDS` and refresh the issue through collection, extraction, and indexing.

If the tools are missing or the server fails to start, open **MCP: List Servers → jira-defect-watchdog → Show Output**. Check that the latest `jira_mcp` and `jira_search` source folders are present, `.env` is saved, and the correct project folder is open.

# JiraRAG · Defect Watchdog

JiraRAG helps QA engineers and developers find evidence in past Jira defects. It collects issue fields, comments, history, and optional attachments on a Windows client, then stores and indexes the data in PostgreSQL with pgvector. GitHub Copilot Agent uses the Jira MCP server to find similar defects, inspect their sources, gather regression evidence, and report defect counts and trends.

## Windows runbooks

1. [One-time setup](WINDOWS_RUNBOOK.md) — configure PostgreSQL and Python, then verify one Jira issue end to end.
2. [Daily operation](WINDOWS_DAILY_RUN.md) — load the initial history, schedule the refresh, and check the results.
3. [Copilot Agent and Jira MCP](WINDOWS_COPILOT_MCP.md) — connect VS Code and try the tools with examples.

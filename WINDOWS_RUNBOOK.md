# Enterprise Windows runbook

This runbook uses `C:\Apps\DefectWatchdog` on the Windows VM, PostgreSQL 17 on the same host, and one `default` collection. Open VS Code on that VM for the pilot. If you already have PostgreSQL and current Jira data, reuse them and start with the one-issue test in step 5 after confirming the extraction and index schemas exist.

## 1. Install the project

Install the enterprise-approved Python 3.11 or newer, PostgreSQL, and VS Code with GitHub Copilot. Sign in to Copilot with your enterprise GitHub account. The VM needs network access to Jira and PostgreSQL, and your Copilot policy must allow the workspace MCP server. [Enterprise Copilot MCP policy](https://docs.github.com/en/copilot/concepts/enterprise/mcp-management)

Copy `jira_collector`, `jira_processing`, `jira_indexing`, `jira_search`, `jira_mcp`, `.vscode\mcp.json`, `requirements.txt` and `.env.example` to the project directory. Create the virtual environment on the VM. The development `.venv`, test caches, and build artifacts are unnecessary for deployment. Keep the project credentials and logs in folders accessible only to the authorized Windows accounts.

In PowerShell on the VM, run:

```powershell
Set-Location -LiteralPath 'C:\Apps\DefectWatchdog'
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
```

## 2. Prepare PostgreSQL

Install pgvector on the database server using a build matching your PostgreSQL major version and architecture. The repository also includes [Windows source-build instructions](README.md#install-pgvector-and-initialize-the-schema). [Official pgvector Windows instructions](https://github.com/pgvector/pgvector#windows)

For a new database, open `psql` as its administrator. Replace `127.0.0.1` and the installation path if needed.

```powershell
$psql = Join-Path $env:ProgramFiles 'PostgreSQL\17\bin\psql.exe'
& $psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -W
```

Run this once in `psql`. `\password` prompts for each password interactively. On an existing deployment, reuse the owner and pipeline accounts and only create the role, database or extension that is missing. If PostgreSQL is managed remotely, have the database administrator apply the corresponding commands.

```sql
CREATE ROLE jira_owner LOGIN;
CREATE ROLE jira_collector LOGIN;
CREATE ROLE jira_search_reader LOGIN;
\password jira_owner
\password jira_collector
\password jira_search_reader
CREATE DATABASE defect_watchdog OWNER jira_owner;
REVOKE CONNECT, TEMPORARY ON DATABASE defect_watchdog FROM PUBLIC;
GRANT CONNECT ON DATABASE defect_watchdog TO jira_collector, jira_search_reader;
\connect defect_watchdog
CREATE EXTENSION IF NOT EXISTS vector;
SELECT extversion FROM pg_extension WHERE extname = 'vector';
\q
```

In the project directory, create a private `.env.db-admin` containing the schema owner's URL. Replace the placeholder. Use URL percent-encoding for reserved characters in passwords. For a remote database use its real hostname and the enterprise TLS settings. [PostgreSQL connection URLs](https://www.postgresql.org/docs/17/libpq-connect.html#LIBPQ-CONNSTRING) · [PostgreSQL TLS](https://www.postgresql.org/docs/17/libpq-ssl.html)

```dotenv
COLLECTOR_DATABASE_URL=postgresql://jira_owner:OWNER_PASSWORD@127.0.0.1:5432/defect_watchdog
```

From PowerShell, create or update the three schemas in order. Run schema updates while collection jobs are idle.

```powershell
.\.venv\Scripts\python.exe -m jira_collector --env-file .env.db-admin init-db
.\.venv\Scripts\python.exe -m jira_processing --env-file .env.db-admin init-db
.\.venv\Scripts\python.exe -m jira_indexing --env-file .env.db-admin init-db
& $psql -h 127.0.0.1 -p 5432 -U jira_owner -d defect_watchdog -W
```

In that owner session, grant the pipeline and reader roles access:

```sql
GRANT USAGE ON SCHEMA jira_ingest, jira_extract, jira_index TO jira_collector;
GRANT SELECT, INSERT, UPDATE, DELETE ON
    jira_ingest.issues, jira_ingest.attachment_content, jira_ingest.checkpoints,
    jira_extract.runs, jira_extract.passages,
    jira_index.collections, jira_index.embeddings TO jira_collector;
GRANT SELECT ON jira_extract.current_passages, jira_index.current_passages TO jira_collector;
GRANT USAGE ON SCHEMA jira_index TO jira_search_reader;
GRANT SELECT ON jira_index.current_passages, jira_index.collections TO jira_search_reader;
\q
```

## 3. Set the common `.env`

Edit `.env` in the project root. `PAY`, `ORDERS`, and `Payments` are examples. Use your actual Jira project keys and application name. The example JQL collects `Task`. Add `Bug` to `issuetype in ('Task', 'Bug')` if you want both. The collector applies the six-month rolling `updated` window to your JQL. Include any fields already in your existing capture list that you need to retain. An empty `JIRA_FIELDS=` requests all fields visible to the service account.

```dotenv
JIRA_SEARCH_URL=https://reqcentral.com/rest/api/2/search?jql=
JIRA_JQL="project in (PAY, ORDERS) AND issuetype = 'Task'"
JIRA_FIELDS=project,issuetype,summary,description,environment,status,priority,labels,components,customfield_21807,customfield_13660,customfield_21814,customfield_23710,resolution,resolutiondate,created,updated,assignee,customfield_39600,customfield_10778,customfield_10002,customfield_12160,customfield_10362
JIRA_USERNAME='JIRA_SERVICE_ID'
JIRA_PASSWORD='JIRA_SERVICE_PASSWORD'

COLLECTOR_DATABASE_URL=postgresql://jira_collector:COLLECTOR_PASSWORD@127.0.0.1:5432/defect_watchdog
JIRA_SEARCH_DATABASE_URL=postgresql://jira_search_reader:READER_PASSWORD@127.0.0.1:5432/defect_watchdog
COLLECTOR_PROFILE=default

JIRA_HISTORY_MONTHS=6
JIRA_DELTA_OVERLAP_MINUTES=15
JIRA_FETCH_COMMENTS=true
JIRA_FETCH_CHANGELOG=true
JIRA_FETCH_ATTACHMENTS=false
JIRA_ISSUE_WORKERS=5
JIRA_ATTACHMENT_WORKERS=3
JIRA_PAGE_SIZE=50
JIRA_ATTACHMENT_MAX_MB=50
JIRA_REQUEST_TIMEOUT_SECONDS=45
COLLECTOR_LOG_DIR=./logs

JIRA_INDEX_MODEL_DIR=./models/bge-small-en-v1.5
JIRA_INDEX_BATCH_SIZE=32
JIRA_INDEX_CPU_THREADS=4

JIRA_MCP_ENABLED=false
JIRA_MCP_APPLICATIONS='{"Payments":[{"projects":["PAY"]}]}'
```

Use only one entry for each setting. Pipeline writes use `COLLECTOR_DATABASE_URL` by default. The search command and MCP use `JIRA_SEARCH_DATABASE_URL` when set. The Jira credentials are for the collector's Basic Auth requests. Copilot users use their enterprise GitHub sign-in and the configured shared Jira collection. Keep live MCP evidence disabled until the collection and audience are approved for sharing excerpts with Copilot.

## 4. Put the local model on the VM

Keep model files on the VM or in an approved internal artifact store. The project `.gitignore` excludes `/models/`. For a GitHub checkout, commit the source, `.gitignore`, and `.env.example`, then provision the model separately on the VM. The VS Code pilot also works from a local project folder with `.vscode\mcp.json`. [VS Code local MCP setup](https://code.visualstudio.com/docs/agent-customization/mcp-servers)

Copy the approved model folder to `models\bge-small-en-v1.5` in the project, preserving its subdirectories. To store it outside the checkout, set `JIRA_INDEX_MODEL_DIR='C:\Apps\DefectWatchdogModels\bge-small-en-v1.5'` to the actual folder in `.env`. If the model is missing, use the [pinned download command](README.md#copy-the-model-and-run-the-indexer) on a machine approved to obtain the model, then copy the files to the VM. Indexing and query embeddings use those same files on the local CPU. Copilot is used for the agent conversation. [BGE small model](https://huggingface.co/BAAI/bge-small-en-v1.5/tree/5c38ec7c405ec4b44b94cc5a9bb96e735b38267a)

## 5. Verify one Jira issue locally

Choose a Jira key you can open in the browser. It must match your JQL and have an `updated` date within six months. Replace `PAY-241` below. Run each command in order and correct any failed stage before moving on.

```powershell
$jiraKey = 'PAY-241'
.\.venv\Scripts\python.exe -m jira_collector issue $jiraKey
.\.venv\Scripts\python.exe -m jira_processing run --issue $jiraKey
.\.venv\Scripts\python.exe -m jira_indexing run --issue $jiraKey
.\.venv\Scripts\python.exe -m jira_search $jiraKey --issue-key $jiraKey --json
```

The collector should report one selected issue. The processor should report passages, and the indexer should report 384 dimensions for this model. `indexed` can be `0` on a repeat run when the passages are already current. The last command should return `count: 1` with the requested `jira_key`, its `jira_url`, and `references` with a `source_type`, `locator`, and redacted `excerpt`. Open the Jira URL yourself and verify the excerpt against its source. The one-issue command leaves the delta checkpoint unchanged.

To test attachments, set `JIRA_FETCH_ATTACHMENTS=true`, choose an in-scope issue with a searchable attachment, and repeat the same four commands. Search for a distinctive phrase from the file to exercise attachment retrieval. Use `JIRA_EXTRACT_TESSERACT='C:\Program Files\Tesseract-OCR\tesseract.exe'` if your test requires OCR for a screenshot or scanned PDF. A file outside the size limit, an unsupported format, or a file requiring unavailable OCR can yield partial extraction.

## 6. Verify the same issue in VS Code Copilot Agent

1. In VS Code on the VM, use **File → Open Folder** and select `C:\Apps\DefectWatchdog`. Confirm `.vscode\mcp.json` is present.
2. Press **Ctrl+Shift+P**, run **MCP: List Servers**, select **jira-defect-watchdog**, and choose **Start Server**. Accept the trust prompt for the project server if prompted. In Copilot Chat choose **Agent** and use **Configure Tools** to enable the server's three Jira tools. [VS Code MCP server management](https://code.visualstudio.com/docs/agents/run/manage-mcp-servers)
3. Ask `Call jira_evidence_status and show the tool result.` While `.env` has `JIRA_MCP_ENABLED=false`, the tool reports `enabled: false`. This checks the MCP connection without exposing any Jira evidence.
4. For the approved pilot, set `JIRA_MCP_ENABLED=true`, save `.env`, and restart **jira-defect-watchdog**. If **Restart Server** is unavailable, stop it and start it again. Call the status tool again. Expect `enabled: true`, `profile: default` and your configured application name. Names are displayed in lowercase.
5. Replace `PAY-241` and `Payments` below with the tested issue and mapped application. Send this prompt:

   > Use `search_jira_defects` for application Payments with query `PAY-241` and `issue_keys` set to `["PAY-241"]`. Show the Jira key, Jira URL, source type and source locator returned by the tool. Report an empty result if the tool found no issue.

6. Expand the tool call in the chat and compare its returned key, URL, and references with the local JSON from step 5. Then try a broader query:

   > Use `find_jira_regression_evidence` for Payments. The feature retries checkout after a gateway timeout. Search for duplicate charges, lost responses, and timeouts after order creation. Draft regression tests and cite Jira issue keys and source locations from the tool.

If the server fails to start, use **MCP: List Servers → jira-defect-watchdog → Show Output** and check the venv, model path, and enterprise MCP policy. If the status call succeeds and a scoped search returns zero, check the issue's application mapping and collection profile. Run the same agent search with `issue_keys` but omit `application` to check the approved collection directly. If the local search also returns zero, rerun the one-issue extraction and indexing and check their counts. If your mapping relies on `components`, `labels`, or a custom field, that value must have been captured and indexed.

For a named collection, use `--profile-file .env.payments` consistently in the collection, extraction, indexing, and search commands. Add `"--profile-file", "${workspaceFolder}\\.env.payments"` to `args` in `.vscode\mcp.json` and restart the server. The local stdio MCP process runs where VS Code launches it. Users on other machines would need an authenticated shared endpoint for a centrally hosted rollout.

## 7. Run the full backfill and daily pipeline

Set `JIRA_FETCH_ATTACHMENTS=true` before the production backfill if attachments are in scope. If you already backfilled while it was `false` and want historical attachments for the full rolling window, run `backfill` again after enabling it.

```powershell
.\.venv\Scripts\python.exe -m jira_collector backfill
.\.venv\Scripts\python.exe -m jira_processing run --limit 5000
.\.venv\Scripts\python.exe -m jira_indexing run --limit 50000
```

If processing reaches 5,000 issues, run it again to drain the pending work before indexing. Repeat the index command until `selected` is `0`. The successful backfill establishes the Jira checkpoint. The daily delta uses that checkpoint and the six-month rolling window.

For the full daily pipeline, save the following as `C:\Apps\DefectWatchdog\Run-Daily.ps1`. It runs the delta, extraction, and indexing in order and exits with the failing stage's return code. The collector continues to write its per-issue daily log under `logs\`.

```powershell
Set-Location -LiteralPath $PSScriptRoot
$pipelinePython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

& $pipelinePython -m jira_collector --env-file .env delta
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& $pipelinePython -m jira_processing --env-file .env run --limit 5000
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& $pipelinePython -m jira_indexing --env-file .env run --limit 50000
exit $LASTEXITCODE
```

Run it manually after the backfill:

```powershell
powershell.exe -NoProfile -File 'C:\Apps\DefectWatchdog\Run-Daily.ps1'
```

In **Task Scheduler → Create Task**, use the Windows account authorized to read `.env`, write the logs, and access Jira and PostgreSQL. Select **Run whether user is logged on or not** and use a logon mode with network access. Schedule the trigger daily at **8:00 a.m. Windows local time**. Use **Do not start a new instance** under the task's concurrent instance settings. Set the action as follows. [Task Scheduler logon types](https://learn.microsoft.com/en-us/windows/win32/taskschd/principal-logontype) · [Task action working directory](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtaskaction)

| Task Scheduler field | Value |
| --- | --- |
| Program/script | `powershell.exe` |
| Add arguments | `-NoProfile -File "C:\Apps\DefectWatchdog\Run-Daily.ps1"` |
| Start in | `C:\Apps\DefectWatchdog` |

Run the task once from Task Scheduler and check that **Last Run Result** is `0x0`, the collector log contains the run outcome and issue statuses, and a newly updated in-scope Jira issue can be found in local search after indexing. The first successful run can report zero changed issues if Jira had no updates. Run VS Code only when someone uses the agent. Task Scheduler handles the daily data refresh independently.

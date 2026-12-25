# JiraRAG on two Windows machines

Work through the sections in order and use the same Jira issue for the checks. Once local search returns that issue, you can run the six-month backfill. Test live evidence in Copilot when the pilot collection is approved.

| Machine | Install and run here |
| --- | --- |
| **DB server** | PostgreSQL 17 and pgvector. Create the database and roles, allow the Windows client to connect, and run the SQL grants. |
| **Windows client** | Python, the JiraRAG source, the local embedding model, and VS Code with GitHub Copilot. Run the collector, extractor, indexer, search, MCP server, and scheduled refresh here. |

The examples use `db-rag.example.com:5432` for PostgreSQL, `10.20.30.40` for its server IP, `10.20.30.50` for the client IP as seen by PostgreSQL, and `C:\Apps\DefectWatchdog` for the project folder on the client. Replace these with your values. `PAY-241` is a stand-in for an issue that matches your Jira JQL and was updated in the past six months.

1. [PostgreSQL and pgvector](#1-postgresql-and-pgvector)
2. [Jira collector](#2-jira-collector)
3. [Text and attachment extraction](#3-text-and-attachment-extraction)
4. [Local embeddings and indexing](#4-local-embeddings-and-indexing)
5. [Hybrid Jira search](#5-hybrid-jira-search)
6. [VS Code Copilot Agent](#6-vs-code-copilot-agent)
7. [Six-month backfill and daily refresh](#7-six-month-backfill-and-daily-refresh)

## 1. PostgreSQL and pgvector

**DB server**

1. Install PostgreSQL with the command-line tools. Install the approved pgvector build for the same PostgreSQL major version and Windows architecture. If PostgreSQL is already provisioned, reuse that instance. [PostgreSQL on Windows](https://www.postgresql.org/download/windows/) · [pgvector on Windows](https://github.com/pgvector/pgvector#windows)
2. Open PowerShell on the DB server and connect locally as the database administrator:

```powershell
$psql = Join-Path $env:ProgramFiles 'PostgreSQL\17\bin\psql.exe'
& $psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -W
```

3. In `psql`, create the roles and database below once. Reuse existing roles and the database if you already have them. Each `\password` command prompts you for that role's password.

```sql
SET password_encryption = 'scram-sha-256';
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
SHOW config_file;
SHOW hba_file;
SHOW listen_addresses;
SHOW ssl;
```

4. Verify that `extversion` returns one row. If remote access is already configured, verify it for this client IP and these roles. For a new instance, use `SHOW config_file` and `SHOW hba_file` to locate the files. In `postgresql.conf`, include the DB server's private address in `listen_addresses`, for example `'localhost,10.20.30.40'`. Enable TLS with the approved server certificate and key. Use the server hostname covered by that certificate in the client connection strings. [PostgreSQL connection settings](https://www.postgresql.org/docs/17/runtime-config-connection.html) · [Server TLS setup](https://www.postgresql.org/docs/17/ssl-tcp.html)

5. Use the client IP in `pg_hba.conf`. Place this rule before broader rules that would otherwise match:

```text
hostssl defect_watchdog jira_owner,jira_collector,jira_search_reader 10.20.30.50/32 scram-sha-256
```

6. Allow TCP 5432 from the Windows client's IP through the DB server firewall and any intervening network firewall. If you manage the DB server's Windows Firewall locally, run this in elevated PowerShell. Restart the PostgreSQL service in the approved maintenance window if `listen_addresses` changed. If you changed only `pg_hba.conf`, reload the configuration with `SELECT pg_reload_conf();`. Keep or reopen your DB admin session for the grants in later sections. [PostgreSQL client authentication](https://www.postgresql.org/docs/17/auth-pg-hba-conf.html) · [Windows Firewall rule](https://learn.microsoft.com/en-us/powershell/module/netsecurity/new-netfirewallrule)

```powershell
New-NetFirewallRule -DisplayName 'PostgreSQL from JiraRAG client' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 5432 -RemoteAddress 10.20.30.50
```

**Windows client**

7. Check that the database port is reachable. Copy the enterprise CA that issued the server certificate to `C:\Apps\certs\enterprise-ca.pem` or use the approved CA path on your client.

```powershell
Test-NetConnection -ComputerName db-rag.example.com -Port 5432
```

**Checkpoint.** `pgvector` reports a version on the DB server and `TcpTestSucceeded` is `True` on the client. The collector schema command in section 2 verifies the TLS connection and the owner login.

## 2. Jira collector

**Windows client**

1. Install approved 64-bit Python 3.11 or newer. Copy the source folders `jira_collector`, `jira_processing`, `jira_indexing`, `jira_search` and `jira_mcp`, along with `.vscode\mcp.json`, `.gitignore`, `requirements.txt` and `.env.example`. Open PowerShell in the project directory. This installs only the collector dependencies for the first checkpoint.

```powershell
Set-Location -LiteralPath 'C:\Apps\DefectWatchdog'
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install 'httpx>=0.28,<1' 'psycopg[binary,pool]>=3.2,<4' 'python-dotenv>=1.0,<2'
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
```

2. Create a private `.env.db-admin` in the project directory for schema initialization. Use the database owner's password. Percent-encode reserved characters in passwords and the CA file path in PostgreSQL URLs. Restrict this file and `.env` to the Windows accounts that need them. [PostgreSQL URL syntax](https://www.postgresql.org/docs/17/libpq-connect.html#LIBPQ-CONNSTRING) · [TLS hostname verification](https://www.postgresql.org/docs/17/libpq-ssl.html)

```dotenv
COLLECTOR_DATABASE_URL=postgresql://jira_owner:OWNER_PASSWORD@db-rag.example.com:5432/defect_watchdog?sslmode=verify-full&sslrootcert=C%3A%2FApps%2Fcerts%2Fenterprise-ca.pem
```

3. Edit the shared `.env` on the client throughout this runbook. Replace existing settings in the file so each key appears once. Replace the sample project keys and service credentials. Add the issue types your team uses, such as `issuetype in ('Task', 'Bug')`. The collector applies the rolling six-month filter using Jira's `updated` field. Keep the custom fields your team needs, or leave `JIRA_FIELDS=` blank to request all visible fields. The first run can leave attachments disabled.

```dotenv
COLLECTOR_DATABASE_URL=postgresql://jira_collector:COLLECTOR_PASSWORD@db-rag.example.com:5432/defect_watchdog?sslmode=verify-full&sslrootcert=C%3A%2FApps%2Fcerts%2Fenterprise-ca.pem
COLLECTOR_PROFILE=default
JIRA_SEARCH_URL=https://reqcentral.com/rest/api/2/search?jql=
JIRA_JQL="project in (PAY, ORDERS) AND issuetype = 'Task'"
JIRA_FIELDS=project,issuetype,summary,description,environment,status,priority,labels,components,resolution,created,updated,customfield_21807
JIRA_USERNAME='JIRA_SERVICE_ID'
JIRA_PASSWORD='JIRA_SERVICE_PASSWORD'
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
```

4. Create the ingestion schema from the Windows client:

```powershell
.\.venv\Scripts\python.exe -m jira_collector --env-file .env.db-admin init-db
```

**DB server**

5. Run the grants in `psql` as the administrator connected to `defect_watchdog`. Use this same database session for grants in sections 3–5.

```sql
GRANT USAGE ON SCHEMA jira_ingest TO jira_collector;
GRANT SELECT, INSERT, UPDATE, DELETE ON
    jira_ingest.issues, jira_ingest.attachment_content, jira_ingest.checkpoints
TO jira_collector;
```

**Windows client**

6. Fetch one known issue from Jira. Run the remaining client commands from the project directory.

```powershell
.\.venv\Scripts\python.exe -m jira_collector issue PAY-241
Get-Content -LiteralPath ".\logs\default-$(Get-Date -Format yyyy-MM-dd).log" -Tail 12
```

**Checkpoint.** The collector reports `selected: 1` and `saved: 1`. The log has the Jira key, Jira status, and collection outcome. This one-issue command leaves the daily checkpoint unchanged.

## 3. Text and attachment extraction

**Windows client**

1. Install extraction dependencies and create the extraction schema. For an attachment test, enable `JIRA_FETCH_ATTACHMENTS=true` in `.env` and recollect the test issue before extracting it. Install Tesseract on this client only if you also need OCR for screenshots or scanned PDFs. For that test, set `JIRA_EXTRACT_TESSERACT='C:\Program Files\Tesseract-OCR\tesseract.exe'` in `.env`.

```powershell
.\.venv\Scripts\python.exe -m pip install 'pypdfium2>=4.30,<6' 'python-docx>=1.1,<2' 'openpyxl>=3.1,<4' 'python-pptx>=1.0,<2' 'Pillow>=11.3,<14' 'defusedxml>=0.7,<1'
.\.venv\Scripts\python.exe -m jira_processing --env-file .env.db-admin init-db
```

**DB server**

2. Grant the pipeline role access in `psql`:

```sql
GRANT USAGE ON SCHEMA jira_extract TO jira_collector;
GRANT SELECT, INSERT, UPDATE, DELETE ON jira_extract.runs, jira_extract.passages TO jira_collector;
GRANT SELECT ON jira_extract.current_passages TO jira_collector;
```

**Windows client**

3. Extract text from the issue collected in section 2:

```powershell
.\.venv\Scripts\python.exe -m jira_processing run --issue PAY-241
```

**Checkpoint.** The run reports one processed issue and `passages` greater than zero. If it reports `partial` during an attachment test, inspect the issue's `attachment_outcomes` in `jira_extract.runs` on the DB server to see what the extractor skipped or could not read.

## 4. Local embeddings and indexing

**Windows client**

1. Install the embedding dependencies. Copy the approved BGE model folder, with its tokenizer and subdirectories, to the client. Keep model weights in an internal artifact store or on disk. The project excludes `models/` from Git. If you need to obtain the model, run the pinned download below on an approved machine with the Hugging Face CLI and transfer the resulting folder. [Approved revision example](https://huggingface.co/BAAI/bge-small-en-v1.5/tree/5c38ec7c405ec4b44b94cc5a9bb96e735b38267a)

```powershell
.\.venv\Scripts\python.exe -m pip install 'pgvector>=0.4,<1' 'sentence-transformers>=5,<6'
```

```powershell
hf download BAAI/bge-small-en-v1.5 --revision 5c38ec7c405ec4b44b94cc5a9bb96e735b38267a --include '*.json' --include 'vocab.txt' --include 'model.safetensors' --local-dir '.\bge-small-en-v1.5'
```

2. Set the actual model path in the same `.env`. The smaller batch and thread count below are suitable starting values for a pilot VM. Use the same model folder for indexing and search.

```dotenv
JIRA_INDEX_MODEL_DIR='C:\Apps\DefectWatchdogModels\bge-small-en-v1.5'
JIRA_INDEX_BATCH_SIZE=8
JIRA_INDEX_CPU_THREADS=2
```

3. Create the indexing schema:

```powershell
.\.venv\Scripts\python.exe -m jira_indexing --env-file .env.db-admin init-db
```

**DB server**

4. Grant the pipeline role access in `psql`:

```sql
GRANT USAGE ON SCHEMA jira_index TO jira_collector;
GRANT SELECT ON jira_extract.passages TO jira_collector;
GRANT SELECT, INSERT, UPDATE, DELETE ON jira_index.collections, jira_index.embeddings TO jira_collector;
GRANT SELECT ON jira_index.current_passages TO jira_collector;
```

**Windows client**

5. Index the test issue:

```powershell
.\.venv\Scripts\python.exe -m jira_indexing run --issue PAY-241
```

**Checkpoint.** The first run reports `indexed` greater than zero and `dimensions: 384` for BGE small. For an issue already indexed, `indexed: 0` is expected. This stage runs locally on CPU and writes its vectors to the remote DB server.

After the schemas are initialized, store `.env.db-admin` in a restricted admin location outside the project folder. The pipeline and search use the shared runtime `.env`.

## 5. Hybrid Jira search

**DB server**

1. Give the read-only role access to the search view and active index metadata:

```sql
GRANT USAGE ON SCHEMA jira_index TO jira_search_reader;
GRANT SELECT ON jira_index.current_passages, jira_index.collections TO jira_search_reader;
```

**Windows client**

2. Set the read-only login in `.env`. The search CLI and MCP use this URL.

```dotenv
JIRA_SEARCH_DATABASE_URL=postgresql://jira_search_reader:READER_PASSWORD@db-rag.example.com:5432/defect_watchdog?sslmode=verify-full&sslrootcert=C%3A%2FApps%2Fcerts%2Fenterprise-ca.pem
```

3. Run an exact-key check. Then optionally search for a distinctive phrase from a comment or attachment on that issue.

```powershell
.\.venv\Scripts\python.exe -m jira_search 'PAY-241' --issue-key PAY-241 --json
```

**Checkpoint.** The response has `count: 1`, the expected `jira_key` and `jira_url`, and at least one reference with a source type, locator, and excerpt. Open Jira to verify the evidence. Use this JSON as the expected output for the Copilot test.

## 6. VS Code Copilot Agent

**Windows client**

1. Install VS Code with GitHub Copilot. Sign in with your enterprise GitHub account and verify the enterprise allows this workspace MCP server. Install its Python dependency. [GitHub enterprise MCP policy](https://docs.github.com/en/copilot/concepts/enterprise/mcp-management)

```powershell
.\.venv\Scripts\python.exe -m pip install 'mcp>=1.16,<2'
```

2. Set the application mapping and leave evidence disabled for the first handshake:

```dotenv
JIRA_MCP_ENABLED=false
JIRA_MCP_APPLICATIONS='{"Payments":[{"projects":["PAY"]}]}'
```

   Replace `Payments` and `PAY` with the application and project from your test. Later you can add alternative mapping rules across projects, components, labels, or custom fields. Those values must be collected and indexed first.

3. Open the project folder containing `.vscode\mcp.json`. Press **Ctrl+Shift+P**, run **MCP: List Servers**, and start **jira-defect-watchdog**. In Copilot Chat, select **Agent** and enable the Jira tools under **Configure Tools**. [VS Code MCP controls](https://code.visualstudio.com/docs/agents/run/manage-mcp-servers)
4. Ask **“Call `jira_evidence_status` and show the tool result.”** Expect `enabled: false`. Once the shared Jira collection is approved for your Copilot pilot audience, set `JIRA_MCP_ENABLED=true` and restart the server. Repeat the status call and check the collection profile and application name.
5. Ask Copilot to run the same lookup as section 5. Replace the example key and application:

   > Use `search_jira_defects` for Payments with query `PAY-241` and `issue_keys` set to `["PAY-241"]`. Show the Jira key, URL, and source locator returned by the tool.

**Checkpoint.** Expand the MCP tool call in chat and compare its Jira key and source references with the local JSON. If the server fails to start, use **MCP: List Servers → jira-defect-watchdog → Show Output**. If the local search returns a defect and the application-scoped tool does not, check the MCP profile and mapping. Copilot uses the shared indexed collection and your enterprise GitHub sign-in. The Jira service credentials are used by the collector.

## 7. Six-month backfill and daily refresh

**Windows client**

1. Enable `JIRA_FETCH_ATTACHMENTS=true` before the backfill if attachments are in scope. With the current project selection in `.env`, run the complete stack:

```powershell
.\.venv\Scripts\python.exe -m jira_collector backfill
.\.venv\Scripts\python.exe -m jira_processing run --limit 5000
.\.venv\Scripts\python.exe -m jira_indexing run --limit 50000
```

   Check each command before continuing. If processing hits 5,000 issues, repeat it before indexing. Repeat indexing until `selected: 0`. The backfill establishes the checkpoint for future deltas. To fetch historical attachments after an earlier backfill with attachments disabled, enable the flag and run the backfill again.

2. Save this as `Run-Daily.ps1` in the project folder. It stops on a failed stage.

```powershell
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$pipelinePython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

& $pipelinePython -m jira_collector delta
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $pipelinePython -m jira_processing run --limit 5000
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $pipelinePython -m jira_indexing run --limit 50000
exit $LASTEXITCODE
```

3. Run it manually with `powershell.exe -NoProfile -File 'C:\Apps\DefectWatchdog\Run-Daily.ps1'`. Then use **Task Scheduler → Create Task**. Choose a Windows account with access to the project, runtime `.env`, CA file, local model, logs, Jira, and PostgreSQL. Run whether the user is logged on or not, using a logon mode with network access. Set the trigger to **8:00 a.m. Windows local time** and set overlapping runs to **Do not start a new instance**. [Task Scheduler logon types](https://learn.microsoft.com/en-us/windows/win32/taskschd/principal-logontype)

| Task Scheduler action | Value |
| --- | --- |
| Program/script | `powershell.exe` |
| Add arguments | `-NoProfile -File "C:\Apps\DefectWatchdog\Run-Daily.ps1"` |
| Start in | `C:\Apps\DefectWatchdog` |

**Checkpoint.** Run the task once. Check **Last Run Result** for `0x0` and the day's collector log for `run_completed` and per-issue statuses. Once Jira has a new in-scope update, local search and Copilot should find it after the refresh. The task runs without opening VS Code.

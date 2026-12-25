# Defect Watchdog Jira collector

The collector runs on Windows. It reads Jira issues, comments, change history and optional attachments through REST API v2, then writes them to PostgreSQL. The collector uses no Copilot credits.

Start with the [two-machine Windows runbook](WINDOWS_RUNBOOK.md) to deploy the PostgreSQL server and Windows client in stages. This README provides component reference information and examples for a local database.

## Deploy on Windows

Use Python 3.11 or newer. Copy `jira_collector\`, `jira_processing\`, `jira_indexing\`, `jira_search\`, `jira_mcp\`, `.vscode\mcp.json`, `requirements.txt`, `.env.example` and this README into a project directory such as `C:\Apps\DefectWatchdog`. Give the Windows account that will run the task permission to read the source and runtime settings and to create and write the log directory. Restrict the settings and logs to authorized accounts using Windows folder permissions.

The collector needs HTTPS access to the Jira host in `JIRA_SEARCH_URL` and access to PostgreSQL on its configured port. Run these commands in PowerShell from the project directory:

```powershell
Set-Location -LiteralPath 'C:\Apps\DefectWatchdog'
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
```

In `.env`, set the Jira Basic Auth username and password, JQL, field list and PostgreSQL connection string. Replace the sample project keys in the JQL. Put the username and password on separate lines. Keep the file private. [Jira Basic Auth](https://developer.atlassian.com/server/jira/platform/basic-authentication/)

### PostgreSQL setup

Use an enterprise-supported PostgreSQL release. The collector has been tested on PostgreSQL 17. For a local server, use the Windows installer with **PostgreSQL Server** and **Command Line Tools**, set the `postgres` database admin password and keep port `5432` if available. The collector creates one schema and three tables using standard PostgreSQL types, including `JSONB` for Jira records and `BYTEA` for optional attachment bytes. The pgvector extension is for the later indexing stage. [Windows installer](https://www.postgresql.org/download/windows/) · [Installation steps](https://www.enterprisedb.com/docs/supported-open-source/postgresql/installing/windows/)

Use `jira_owner` for schema setup and migrations, and `jira_collector` for daily collection. Open the administrative session from PowerShell. Adjust the `psql.exe` path or server and port if your installation differs.

```powershell
$psql = Join-Path $env:ProgramFiles 'PostgreSQL\17\bin\psql.exe'
& $psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -W
```

Run the following once in `psql` for a new database. The `\password` commands prompt for separate passwords. [PostgreSQL roles](https://www.postgresql.org/docs/17/sql-createrole.html) · [psql password command](https://www.postgresql.org/docs/17/app-psql.html)

```sql
CREATE ROLE jira_owner LOGIN;
CREATE ROLE jira_collector LOGIN;
\password jira_owner
\password jira_collector

CREATE DATABASE defect_watchdog OWNER jira_owner;
REVOKE CONNECT, TEMPORARY ON DATABASE defect_watchdog FROM PUBLIC;
GRANT CONNECT ON DATABASE defect_watchdog TO jira_collector;
\q
```

Set the owner connection string in a private `.env.db-admin` file:

```dotenv
COLLECTOR_DATABASE_URL=postgresql://jira_owner:OWNER_PASSWORD@127.0.0.1:5432/defect_watchdog
```

Replace the placeholder with the real password and percent-encode characters reserved in connection URLs. For remote PostgreSQL, use the enterprise CA and hostname verification. Run schema setup from the project directory. [Connection URLs](https://www.postgresql.org/docs/17/libpq-connect.html#LIBPQ-CONNSTRING) · [PostgreSQL TLS](https://www.postgresql.org/docs/17/libpq-ssl.html)

```powershell
.\.venv\Scripts\python.exe -m jira_collector --env-file .env.db-admin init-db
```

After schema setup, open `psql` again as the owner:

```powershell
& $psql -h 127.0.0.1 -p 5432 -U jira_owner -d defect_watchdog -W
```

Grant the collector access inside `psql`:

```sql
GRANT USAGE ON SCHEMA jira_ingest TO jira_collector;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    jira_ingest.issues, jira_ingest.attachment_content, jira_ingest.checkpoints
TO jira_collector;
\q
```

Set `COLLECTOR_DATABASE_URL` in the common `.env` to the runtime login:

```dotenv
COLLECTOR_DATABASE_URL=postgresql://jira_collector:COLLECTOR_PASSWORD@127.0.0.1:5432/defect_watchdog
```

Keep both dotenv files private and run the scheduled job with the common `.env`. Allow room for attachment bytes, database writes and backups when the attachment flag is enabled.

### Smoke test and backfill

Replace `PAY-241` with a known issue in an allowed project that was updated within six months. Keep attachments disabled for this test, then enable them and repeat with an issue that has an attachment if the pilot needs file ingestion.

```powershell
.\.venv\Scripts\python.exe -m jira_collector issue PAY-241
.\.venv\Scripts\python.exe -m jira_collector backfill
.\.venv\Scripts\python.exe -m jira_collector delta
```

Confirm that the issue appears in `jira_ingest.issues`, the successful backfill creates a row in `jira_ingest.checkpoints`, and the daily log records the selected issues and their outcomes. Use the same dotenv files for the first and scheduled runs.

## Common settings and named collections

One `.env` is enough for a single query, including a query that covers multiple projects. If you want separate checkpoints and logs, keep shared settings in `.env` and put each collection's JQL and optional overrides in another dotenv file.

```dotenv
# .env
JIRA_ISSUE_WORKERS=5
COLLECTOR_LOG_DIR=./logs
```

```dotenv
# .env.payments
COLLECTOR_PROFILE=payments
JIRA_JQL="project = PAY AND issueType = 'Task'"
```

Use the profile example above to create `.env.payments` and `.env.orders` with your Jira project keys. Give each collection a unique profile name. With no profile file, the collector uses the common file's settings and the `default` profile.

```powershell
.\.venv\Scripts\python.exe -m jira_collector --env-file .env.db-admin init-db
.\.venv\Scripts\python.exe -m jira_collector --profile-file .env.payments backfill
.\.venv\Scripts\python.exe -m jira_collector --profile-file .env.payments delta
.\.venv\Scripts\python.exe -m jira_collector --profile-file .env.orders backfill
.\.venv\Scripts\python.exe -m jira_collector --profile-file .env.orders delta
```

Run a backfill for each new profile before scheduling its delta. Each profile has its own PostgreSQL checkpoint, lock and records. If two profiles include the same issue, each stores its own copy. Reuse the same profile name after setup to continue from its saved checkpoint.

For a database created before collection profiles were added, run `init-db` once with the schema owner's credentials while the collector jobs are idle. The migration assigns existing records and checkpoints to `default`. A new named profile starts its own backfill.

## Schedule the daily run in Windows

After the backfill succeeds, open **Task Scheduler → Create Task**. Use the Windows account that can read the project and runtime settings, write logs and reach Jira and PostgreSQL. Select **Run whether user is logged on or not** and enter the account's credentials when prompted. Leave **Do not store password** unchecked when using this logon mode so the task can access the network. [Task Scheduler logon types](https://learn.microsoft.com/en-us/windows/win32/taskschd/principal-logontype)

Under **Triggers**, add a daily trigger for **8:00 a.m. Windows local time**. The same host time is used for daily log dates and for the date literals in JQL. Keep the Jira service user's effective time zone aligned with the Windows host so Jira interprets those date literals as intended. Checkpoints are stored as timezone-aware timestamps.

Under **Actions**, select **Start a program** and enter:

| Field | Value |
|---|---|
| Program/script | `C:\Apps\DefectWatchdog\.venv\Scripts\python.exe` |
| Add arguments | `-m jira_collector --env-file .env delta` |
| Start in | `C:\Apps\DefectWatchdog` |

For a named collection, add `--profile-file .env.payments` before `delta`. Under **Settings**, you can enable **Run task as soon as possible after a scheduled start is missed**. Run the task once from Task Scheduler and verify **Last Run Result** and the daily log under `logs\`. [Working directory](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtaskaction) · [Missed runs](https://learn.microsoft.com/en-us/windows/win32/taskschd/tasksettings-startwhenavailable)

## Settings

| Setting | Behavior |
|---|---|
| `COLLECTOR_DATABASE_URL` | PostgreSQL connection string. Use the enterprise database and its TLS configuration. |
| `COLLECTOR_DB_POOL_SIZE` | Up to eight PostgreSQL worker connections by default, plus a dedicated session for the run lock and checkpoint. |
| `JIRA_SEARCH_URL` | HTTPS search endpoint, such as `https://reqcentral.com/rest/api/2/search?jql=`. |
| `JIRA_JQL` | Raw JQL with the projects, issue types and filters you need. The collector adds the current update window before any `ORDER BY`. |
| `JIRA_FIELDS` | Leave blank to request all fields visible to the Jira account. A comma-separated list limits the captured fields. The collector includes project, issue type, status, updated date and attachment metadata for collection and logging. The comments, history and attachment download flags still apply. |
| `JIRA_FETCH_CHANGELOG` | Defaults to `true`, which sends `expand=changelog` to Jira. Set it to `false` to omit the expansion. The collector stores the returned history and flags truncation if Jira reports more entries than it returned. |
| `JIRA_USERNAME`, `JIRA_PASSWORD` | Basic Auth credentials for the configured Jira host. |
| `JIRA_HISTORY_MONTHS` | Defaults to six calendar months for the backfill and rolling retention window. |
| `JIRA_DELTA_OVERLAP_MINUTES` | Defaults to 15 minutes of overlap before the previous successful checkpoint. |
| `JIRA_FETCH_ATTACHMENTS` | `false` stages file metadata with status `disabled`. `true` streams the bytes for eligible files. Use `backfill` after turning this on to fetch older attachments across the retained window. |
| `JIRA_FETCH_COMMENTS` | Optional setting, enabled by default. Fetches paginated comments separately. |
| `COLLECTOR_PROFILE` | Collection identifier used for the database scope and daily log name. |
| `COLLECTOR_LOG_DIR` | Defaults to `./logs` relative to the common dotenv file. File dates use Windows local time. |
| `JIRA_ISSUE_WORKERS` | Up to five concurrent issue workers by default. A run with three defects starts three workers. The cap applies to each collection run. |
| `JIRA_HTTP_CONCURRENCY`, `JIRA_ATTACHMENT_WORKERS` | Shared per-run caps of eight active HTTP requests and three file downloads by default. |
| `JIRA_PAGE_SIZE` | Requests up to 50 records per Jira API page by default. |
| `JIRA_ATTACHMENT_MAX_MB` | Default 50 MiB per file. The collector checks Jira metadata and enforces the limit while downloading. Attachment bytes are buffered in memory, so size this limit together with the attachment worker cap. |
| `JIRA_REQUEST_TIMEOUT_SECONDS` | Defaults to 45 seconds for Jira HTTP requests. |

Set page size, timeout, retry and window defaults in the common file and override them per collection as needed. The example defaults to six calendar months and a 15-minute delta overlap. Keep live dotenv files out of source control and provision credentials through the enterprise secrets process.

## Run behavior

A single JQL search can match several projects and issue types. Jira returns pages containing multiple issues. The collector records the Jira issue type for each issue, then handles comments, attachments and PostgreSQL writes per issue with up to `JIRA_ISSUE_WORKERS` concurrent workers.

- **Backfill** pages through defects whose Jira `updated` value falls within the rolling window. It fixes an upper bound at the start of the run.
- **Delta** reads from the last successful checkpoint minus the overlap up to the new run's upper bound. It uses Jira's `startAt` and `maxResults` pagination, deduplicates issues and honors `Retry-After` within the configured wait limit. [Jira search API](https://developer.atlassian.com/server/jira/platform/rest/v12000/api-group-search/)
- **Issue** stages a single eligible issue for reprocessing and leaves the scheduled checkpoint in place.
- Each completed issue replaces its database snapshot atomically. A transient file or issue failure ends the run with a nonzero exit code and leaves the previous checkpoint in place. The next run reuses complete attachments when the ID and expected size match. Files beyond the size limit or unavailable with HTTP 403 or 404 carry a separate status.
- A PostgreSQL advisory lock prevents overlapping runs for the same Jira site and collection. Point the initial backfill and scheduled job to the same database and profile. Run a new backfill when switching to the REST API v2 connection or changing the JQL, fields, expansion or retention window.

## Daily run logs

Each run appends to a file named after its collection and local date, such as `logs/payments-2026-12-19.log`. Each line is a JSON record with a timestamp and run ID. The search event shows Jira's returned count, the count selected after filtering and deduplication, and the worker count. Each selected defect gets its Jira key, Jira status and fetch outcome. Successful records also include the update time and counts for comments, changelog entries and attachments. The final event reports totals and the checkpoint, or records why a run failed.

For example, a lookup with 100 eligible results and five workers includes records with these fields:

```jsonl
{"event":"jira_search_completed","jira_matches":100,"selected":100,"workers":5}
{"event":"defect_fetched","issue_key":"PAY-241","jira_status":"In Progress","outcome":"fetched","attachments":2}
{"event":"run_completed","search_matches":100,"selected":100,"issue_workers":5,"saved":100}
```

The log contains operational details such as issue keys and statuses. It excludes issue bodies, attachment contents and credentials. Restrict the directory to the collection job and authorized operators.

## PostgreSQL tables

| Table | Data |
|---|---|
| `jira_ingest.issues` | Jira keys, project, issue type, updated timestamp and a `JSONB` snapshot with fields, comments, changelog and attachment metadata. Comments and descriptions retain Jira's rich-text format. |
| `jira_ingest.attachment_content` | File bytes stored as `BYTEA`, keyed by cloud ID, profile, issue ID and attachment ID. Original names stay in the issue manifest. |
| `jira_ingest.checkpoints` | Last successfully collected time boundary and scope for each Jira site and profile. |

For a quick check after the first run, use `SELECT profile, issue_key, updated_at FROM jira_ingest.issues ORDER BY updated_at DESC LIMIT 10;`.

Restrict access to the raw Jira schema to the collector and authorized processing workers. The extraction worker reads attachment bytes referenced by a saved issue manifest with `content_stored: true` and extracts and redacts their text. The search stage will use that text to build the pgvector index. The collector downloads same-host attachment links returned by Jira. The query service must verify the requesting user's access before exposing Jira evidence.

Successful backfills and deltas remove issues and attachment bytes that age out of the rolling window. Refreshing an issue also removes bytes for attachments missing from its current manifest. Jira issue deletions and permission changes that do not appear in the update window require separate reconciliation or live access checks.

## Prepare text for search

Run the processor after the Jira backfill or delta. It reads the existing `jira_ingest` tables and writes redacted passages to `jira_extract`. It reads downloaded attachment bytes from PostgreSQL using the issue manifest. The extractor uses local libraries and optional local OCR.

Install the updated dependencies and create the extraction schema once with the database owner:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m jira_processing --env-file .env.db-admin init-db
```

While connected as the database owner, grant the runtime login access to the new schema:

```sql
GRANT USAGE ON SCHEMA jira_extract TO jira_collector;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    jira_extract.runs, jira_extract.passages TO jira_collector;
GRANT SELECT ON jira_extract.current_passages TO jira_collector;
```

For a separate extraction login, set `JIRA_EXTRACT_DATABASE_URL` in its private dotenv file. Give that login the extraction grants above, plus `CONNECT` on the database, `USAGE` on `jira_ingest` and `SELECT` on `jira_ingest.issues` and `jira_ingest.attachment_content`.

Test a previously collected issue, then process new or changed issues in the collection:

```powershell
.\.venv\Scripts\python.exe -m jira_processing run --issue PAY-241
.\.venv\Scripts\python.exe -m jira_processing run
```

For a named collection, put the same `--profile-file` option you use for the collector before `run`. Use `run --limit 25` for a small pilot batch. Use a targeted issue rerun after resolving a file extraction failure. The process reports counts for ready, partial and empty issues.

The processor reads summaries, descriptions, environments, resolutions, labels, custom fields, comments and returned change history. Include `description` in the Jira capture list if the pilot needs it. Attachment readers cover text and logs, CSV, JSON, ZIP log bundles, PDF, DOCX, PPTX and XLSX. For screenshots and scanned PDF pages, install Tesseract on Windows and set `JIRA_EXTRACT_TESSERACT` to the executable's full path. The default OCR language is `eng`. The processor records a partial result when OCR is needed and the executable is unset.

Attachment parsing runs in a separate process with input size and time limits. ZIP entries are read in memory and unsafe members cause the archive to be rejected. Use the enterprise file screening policy for live attachment processing. Redaction masks recognized credentials, emails and labeled identifiers. Test it against representative enterprise files before exposing evidence through Copilot.

`jira_extract.runs` records the last processed source revision and file outcomes. `jira_extract.current_passages` exposes current redacted text with the Jira key, source type, source ID, location and text hash for the later indexer. The view hides passages after Jira data changes until the source is reprocessed. Expiring a Jira issue also removes its extracted passages.

## Build the search index on Windows

The indexer reads `jira_extract.current_passages` and runs Sentence Transformers on the Windows CPU using a local model folder. Use the English BGE small v1.5 model for the first pilot. It produces 384-dimensional vectors. The indexer writes those vectors and a PostgreSQL keyword index to the existing database. [BGE small model](https://huggingface.co/BAAI/bge-small-en-v1.5) · [Sentence Transformers](https://sbert.net/)

### Install pgvector and initialize the schema

Install the approved pgvector build for your PostgreSQL major version and Windows architecture. For a source build, use the x64 Native Tools Command Prompt with Visual C++ support and PostgreSQL's development files. Set `PGROOT` to the installed server directory for this database. An administrator runs the extension installation. [pgvector Windows build instructions](https://github.com/pgvector/pgvector#windows)

For example, with PostgreSQL 17 and the approved pgvector release tag, run these in an elevated x64 Native Tools Command Prompt:

```bat
set "PGROOT=C:\Program Files\PostgreSQL\17"
git clone --branch v1.0.0 https://github.com/pgvector/pgvector.git
cd pgvector
nmake /F Makefile.win
nmake /F Makefile.win install
```

In `psql.exe`, connect to `defect_watchdog` using the PostgreSQL administrator login and run:

```sql
CREATE EXTENSION IF NOT EXISTS vector;
```

From the project directory in PowerShell, install the Python dependencies and initialize the application schema as the owner:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m jira_indexing --env-file .env.db-admin init-db
```

Grant the runtime login access from the database owner's `psql` session:

```sql
GRANT USAGE ON SCHEMA jira_index TO jira_collector;
GRANT SELECT ON jira_extract.current_passages, jira_extract.passages TO jira_collector;
GRANT SELECT, INSERT, UPDATE, DELETE
ON jira_index.collections, jira_index.embeddings TO jira_collector;
GRANT SELECT ON jira_index.current_passages TO jira_collector;
```

For a separate indexing login, grant it database `CONNECT`, `USAGE` on `jira_extract` and the same grants above. Set `JIRA_INDEX_DATABASE_URL` to that login in the common dotenv file. The default is `COLLECTOR_DATABASE_URL`.

### Copy the model and run the indexer

Copy the approved model files into `models\bge-small-en-v1.5` on the VM, keeping the directory structure. On a machine approved to download public models, the Hugging Face CLI can fetch the pinned revision and its Safetensors weights. [Model revision](https://huggingface.co/BAAI/bge-small-en-v1.5/tree/5c38ec7c405ec4b44b94cc5a9bb96e735b38267a) · [Hugging Face CLI downloads](https://huggingface.co/docs/huggingface_hub/guides/cli)

```powershell
.\.venv\Scripts\hf.exe download BAAI/bge-small-en-v1.5 `
    --revision 5c38ec7c405ec4b44b94cc5a9bb96e735b38267a `
    --include "*.json" --include "vocab.txt" --include "model.safetensors" `
    --local-dir .\models\bge-small-en-v1.5
```

Keep these settings in the same `.env`:

```dotenv
JIRA_INDEX_MODEL_DIR=./models/bge-small-en-v1.5
JIRA_INDEX_BATCH_SIZE=32
JIRA_INDEX_CPU_THREADS=4
```

The indexer loads files from disk in offline mode. The model folder must contain its tokenizer, Sentence Transformers configuration and Safetensors weights. Point the indexer at the same model folder across daily runs.

Run the indexer after the extractor. Start with one issue, then process the rest of the collection:

```powershell
.\.venv\Scripts\python.exe -m jira_indexing run --issue PAY-241
.\.venv\Scripts\python.exe -m jira_indexing run --limit 50000
```

For named collections, use the same `--profile-file` before `run` as in your collection and extraction commands. The limit counts passages. Rerun a large backfill until `selected` is `0`. The regular daily run can use `run` with its default limit of 1,000 passages or a limit based on observed daily volume.

Check the current search rows with:

```sql
SELECT profile, issue_key, source_kind, locator, vector_dims(embedding) AS dimensions
FROM jira_index.current_passages
ORDER BY indexed_at DESC
LIMIT 10;
```

The indexer reuses vectors for identical redacted text within a collection and model revision. The current view hides passages when the Jira or extracted text changes. If the model files change, the first successful batch switches the collection to that model and the remaining passages are indexed on subsequent batches. Keyword lookup uses a GIN index over the full passage. Vector comparisons use exact pgvector search.

## Search Jira evidence on Windows

The search command runs locally and uses the same model folder as indexing. It ranks passages with pgvector cosine distance and PostgreSQL keyword matching, then combines the rankings using reciprocal rank fusion. A Jira key in the question gives that issue priority. Results are grouped by Jira issue and include up to three distinct references by default. Each reference includes its source type, ID, locator and a short redacted excerpt. [pgvector hybrid search](https://github.com/pgvector/pgvector#hybrid-search)

If you initialized the index before adding this search command, refresh its view once using the database owner's settings. This adds Jira issue links to the view while preserving the stored embeddings.

```powershell
.\.venv\Scripts\python.exe -m jira_indexing --env-file .env.db-admin init-db
```

Use a PostgreSQL login authorized to read the indexed collections. For a dedicated search login such as `jira_search_reader`, grant it database access and access to the index view using the corresponding database owner:

```sql
GRANT CONNECT ON DATABASE defect_watchdog TO jira_search_reader;
GRANT USAGE ON SCHEMA jira_index TO jira_search_reader;
GRANT SELECT ON jira_index.current_passages, jira_index.collections TO jira_search_reader;
```

Set `JIRA_SEARCH_DATABASE_URL` in the common `.env` to use that login. With the setting empty, the command uses `COLLECTOR_DATABASE_URL`. The command runs in a read-only database transaction. Readers who can access the search view can read the indexed evidence across collections in that database. Enable the Copilot pilot only for an audience authorized to receive the shared service-ID collection. Application mappings narrow search results. Access to the collection comes from the database login and pilot audience approval.

```dotenv
JIRA_INDEX_MODEL_DIR=./models/bge-small-en-v1.5
JIRA_SEARCH_LIMIT=5
JIRA_SEARCH_SOURCES_PER_ISSUE=3
# JIRA_SEARCH_DATABASE_URL=postgresql://jira_search_reader:DB_PASSWORD@127.0.0.1:5432/defect_watchdog
```

Once the collection has indexed passages, run:

```powershell
.\.venv\Scripts\python.exe -m jira_search "What caused checkout to time out after retries?"
.\.venv\Scripts\python.exe -m jira_search "ERR-718" --project PAY --issue-type Bug --json
.\.venv\Scripts\python.exe -m jira_search "retry timeout" --issue-key PAY-241
```

Use the same `--profile-file` as indexing for a named collection. `--limit` overrides the issue count for a single query. Optional settings `JIRA_SEARCH_CANDIDATES` and `JIRA_SEARCH_EXCERPT_CHARS` control the candidate pool and excerpt length. The default query instruction is the BGE recommendation. Set `JIRA_SEARCH_QUERY_PREFIX=` to disable it when using an approved model that expects plain queries. [BGE retrieval instruction](https://huggingface.co/BAAI/bge-small-en-v1.5)

## Test with VS Code Copilot Agent on Windows

Copy `jira_mcp\` and `.vscode\mcp.json` with the other project source folders. Open that folder in VS Code on the Windows machine that has the configured Python environment, local model folder and access to PostgreSQL. Install the MCP dependency:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

The workspace config starts the server over stdio. In VS Code, open **MCP: List Servers**, then start or restart **jira-defect-watchdog**. Approve it when VS Code prompts you to trust the workspace server. In Copilot Chat, choose **Agent** mode and enable the Jira tools in the tools picker. Corporate Copilot settings must allow the server on the selected client. [VS Code MCP servers](https://code.visualstudio.com/docs/agent-customization/mcp-servers) · [Enterprise MCP settings](https://docs.github.com/en/copilot/concepts/enterprise/mcp-management)

Ask the agent to call `jira_evidence_status` to verify the connection. For a collection approved for the Copilot pilot, set the following in the common `.env` and restart the MCP server:

```dotenv
JIRA_MCP_ENABLED=true
JIRA_MCP_APPLICATIONS='{"Payments":[{"projects":["PAY"]},{"projects":["SHARED"],"fields":{"components":["Checkout"]}},{"projects":["SHARED"],"fields":{"customfield_21807":["Payments"]}}]}'
```

Replace the sample project keys, component names and custom field IDs with your Jira values. Each rule is an alternative route into the application. Within a rule, the project must match if provided, and each field must match one of its listed values. Rules use exact values from the indexed fields. For a simple test, map `Payments` to a single Jira project you have indexed, such as `'{"Payments":[{"projects":["PAY"]}]}'`.

Project rules work with the existing index. For rules based on components, labels or custom fields, capture those Jira fields and refresh extraction and indexing if the fields are missing from prepared passages. Components are included in this version of the extractor. The application rules guide search scope. Collection access comes from the read-only database login and the approved Copilot audience. Copilot users share the indexed collection from the Jira service ID. The MCP tools neither collect personal Jira credentials nor connect to Jira.

Try these prompts in Copilot Agent mode:

- “Use `search_jira_defects` to find earlier Payments defects about timeouts after checkout.”
- “Use `find_jira_regression_evidence` for Payments. The upcoming feature retries after a lost bank response. Consider duplicate charges, concurrent retries, and a timeout after the order is created. Draft regression tests and cite the relevant Jira issues and source locations.”

The regression tool runs several searches, merges duplicate issues, and shows which candidates support each scenario. It returns a bounded shortlist from the rolling indexed history. `JIRA_MCP_ISSUES_PER_SCENARIO` and `JIRA_MCP_MAX_ISSUES` control how much it returns to the agent.

The workspace entry uses the common `.env`. To use a named collection, add `"--profile-file", "${workspaceFolder}\\.env.payments"` to the server's `args` in `.vscode/mcp.json` and restart it. This configuration runs on the Windows host where VS Code runs the MCP process. A shared server for clients on other machines would need a separately deployed authenticated endpoint.

## Local tests

Install pytest with `.\.venv\Scripts\python.exe -m pip install pytest` and run `.\.venv\Scripts\python.exe -m pytest -q tests`. To include storage and collector integration tests, point `JIRA_TEST_DATABASE_URL` at a disposable PostgreSQL database. The tests create the schema, use mocked Jira responses and clean up rows belonging to their synthetic site IDs. They require no Jira credentials.

Set `JIRA_INDEX_TEST_DATABASE_URL` to a disposable database with pgvector available for the indexing integration test. Set `JIRA_INDEX_TEST_MODEL_DIR` to the pinned local BGE folder to test offline inference.

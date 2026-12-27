# Windows runbook 1 · One-time setup

Use two machines. The **DB server** runs PostgreSQL and pgvector. The **Windows client** runs the JiraRAG Python programs, local model, and VS Code. Replace `db-rag.example.com` and the example IP addresses with your real values.

## 1. Prepare PostgreSQL on the DB server

1. Install PostgreSQL 17 with **Command Line Tools**, then install a pgvector build that matches the server version. If you have an existing database, reuse it and create only the missing roles or extension. [PostgreSQL installer](https://www.postgresql.org/download/windows/) · [pgvector on Windows](https://github.com/pgvector/pgvector#windows)
2. Open PowerShell on the DB server and connect as its database administrator.

```powershell
$psql = Join-Path $env:ProgramFiles 'PostgreSQL\17\bin\psql.exe'
& $psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -W
```

3. Run this in `psql` for a fresh database. The three `\password` lines prompt you to set separate passwords.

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
```

**Check** — The last query returns a version for `vector`.

## 2. Connect the Windows client to PostgreSQL

**DB server.** If remote access still needs setup, use `SHOW config_file;` and `SHOW hba_file;` in `psql` to locate the configuration. Include the server's private IP in `listen_addresses`, keep its loopback address, and configure TLS with the enterprise server certificate. In `pg_hba.conf`, use the client's IP in the rule below. Place it before broader matching rules. Allow TCP port `5432` from that client IP in the firewall. Restart PostgreSQL if the listen address changed, or use `SELECT pg_reload_conf();` for a change limited to `pg_hba.conf`. [PostgreSQL remote access](https://www.postgresql.org/docs/17/auth-pg-hba-conf.html) · [Server TLS setup](https://www.postgresql.org/docs/17/ssl-tcp.html)

```text
hostssl defect_watchdog jira_owner,jira_collector,jira_search_reader 10.20.30.50/32 scram-sha-256
```

**Windows client.** Run this in PowerShell.

```powershell
Test-NetConnection -ComputerName db-rag.example.com -Port 5432
```

**Check** — `TcpTestSucceeded` is `True`. If it is false, check the server name, PostgreSQL listener, and firewall before continuing.

## 3. Install Python and set the client configuration

1. Install approved 64-bit Python 3.11 or newer on the **Windows client**. Copy or clone the project source to `C:\Apps\DefectWatchdog`, including `.vscode\mcp.json`, `.github\agents\jira-defects.agent.md`, `.env.example` and `Run-Daily.ps1`. Run these commands in PowerShell.

```powershell
Set-Location -LiteralPath 'C:\Apps\DefectWatchdog'
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
```

**Check** — Python reports the expected version and pip finishes successfully.

2. Copy the enterprise CA certificate to `C:\Apps\certs\enterprise-ca.pem`. Edit the existing keys in `.env` on the client. Use the real Jira service credentials, JQL and two PostgreSQL passwords. These are the values you need to supply.

```dotenv
JIRA_SEARCH_URL=https://reqcentral.com/rest/api/2/search?jql=
JIRA_JQL="project in (PAY, ORDERS) AND issuetype in ('Task', 'Bug')"
JIRA_USERNAME='JIRA_SERVICE_ID'
JIRA_PASSWORD='JIRA_SERVICE_PASSWORD'
COLLECTOR_DATABASE_URL=postgresql://jira_collector:COLLECTOR_PASSWORD@db-rag.example.com:5432/defect_watchdog?sslmode=verify-full&sslrootcert=C%3A%2FApps%2Fcerts%2Fenterprise-ca.pem
JIRA_SEARCH_DATABASE_URL=postgresql://jira_search_reader:READER_PASSWORD@db-rag.example.com:5432/defect_watchdog?sslmode=verify-full&sslrootcert=C%3A%2FApps%2Fcerts%2Fenterprise-ca.pem
```

Replace sample project keys and issue types with your own. Leave the template defaults for the first test, including the six-month window and attachment flag. Keep `status`, `priority` and `created` in `JIRA_FIELDS` for reporting. A blank `JIRA_FIELDS=` requests all fields visible to the service account. In each database URL, percent-encode special characters in the password and any replacement CA file path. Keep the credential files private. [PostgreSQL connection URLs](https://www.postgresql.org/docs/17/libpq-connect.html#LIBPQ-CONNSTRING)

## 4. Create the tables and give the programs access

**Windows client.** Create a private `.env.db-admin` with the owner's connection string, using the same DB host and CA as in step 3.

```dotenv
COLLECTOR_DATABASE_URL=postgresql://jira_owner:OWNER_PASSWORD@db-rag.example.com:5432/defect_watchdog?sslmode=verify-full&sslrootcert=C%3A%2FApps%2Fcerts%2Fenterprise-ca.pem
```

Run these in the project folder, in order. Stop if one reports an error.

```powershell
.\.venv\Scripts\python.exe -m jira_collector --env-file .env.db-admin init-db
.\.venv\Scripts\python.exe -m jira_processing --env-file .env.db-admin init-db
.\.venv\Scripts\python.exe -m jira_indexing --env-file .env.db-admin init-db
```

**Check** — The three commands confirm `jira_ingest`, `jira_extract` and `jira_index`. This includes setup of the reporting view for an existing deployment.

**DB server.** Run the grants in `psql` as the database administrator, connected to `defect_watchdog`.

```sql
\connect defect_watchdog
GRANT USAGE ON SCHEMA jira_ingest, jira_extract, jira_index TO jira_collector;
GRANT SELECT, INSERT, UPDATE, DELETE ON
    jira_ingest.issues, jira_ingest.attachment_content, jira_ingest.checkpoints,
    jira_extract.runs, jira_extract.passages, jira_index.collections, jira_index.embeddings
TO jira_collector;
GRANT SELECT ON jira_extract.current_passages, jira_index.current_passages TO jira_collector;
GRANT USAGE ON SCHEMA jira_index TO jira_search_reader;
GRANT SELECT ON jira_index.current_passages, jira_index.collections, jira_index.reporting_issues TO jira_search_reader;
```

**Check** — Each grant prints `GRANT`. Store `.env.db-admin` in a restricted admin location after setup. The daily job uses `.env`.

## 5. Put the model on the client and test one Jira issue

1. **Windows client.** Use the approved offline ZIP with the complete BGE model, tokenizer and subfolders. If you need to make it, run `Compress-Archive -LiteralPath '.\models\bge-small-en-v1.5' -DestinationPath (Join-Path $env:TEMP 'jira-rag-bge-small-en-v1.5.zip')` from the development checkout and transfer the ZIP through the approved channel. Use the ZIP location where you received it. If the model is already on the client, skip extraction and use its existing folder for the path and checksum.

```powershell
Expand-Archive -LiteralPath 'C:\ApprovedTransfer\jira-rag-bge-small-en-v1.5.zip' -DestinationPath 'C:\Apps\DefectWatchdogModels'
Get-FileHash -Algorithm SHA256 -LiteralPath 'C:\Apps\DefectWatchdogModels\bge-small-en-v1.5\model.safetensors'
```

**Check** — The expected hash for the pinned model is `3C9F31665447C8911517620762200D2245A2518D6E7208ACC78CD9DB317E21AD`. Set `JIRA_INDEX_MODEL_DIR='C:\Apps\DefectWatchdogModels\bge-small-en-v1.5'` in `.env`.

2. Choose a Jira issue that matches your JQL and was updated in the last six months. Replace `PAY-241`, then run one line at a time from the project folder.

```powershell
$jiraKey = 'PAY-241'
.\.venv\Scripts\python.exe -m jira_collector issue $jiraKey
.\.venv\Scripts\python.exe -m jira_processing run --issue $jiraKey
.\.venv\Scripts\python.exe -m jira_indexing run --issue $jiraKey
.\.venv\Scripts\python.exe -m jira_search $jiraKey --issue-key $jiraKey --json
```

| Step | Check before continuing |
| --- | --- |
| Collector | `selected: 1` and `saved: 1`. |
| Extraction | `passages` is greater than zero. |
| Indexing | `dimensions: 384`. The first run indexes passages. A repeat can report `indexed: 0`. |
| Local search | `count: 1`, the expected Jira key and URL, and a source reference. |

Use the [daily runbook](WINDOWS_DAILY_RUN.md) to load the full history and schedule refreshes. Use the [Copilot and MCP runbook](WINDOWS_COPILOT_MCP.md) to test this same Jira issue in Copilot.

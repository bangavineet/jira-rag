# Windows runbook 1 · One-time setup

Use the **Windows client** for pgAdmin and the JiraRAG Python programs. PostgreSQL runs on a separate DB server and the database already exists. Replace `defect_watchdog`, `db-rag.example.com`, and the example IP addresses with your values. Run SQL in **pgAdmin Query Tool** and PowerShell commands in **PowerShell**.

## 1. Check the database and enable pgvector

On the Windows client, check that PostgreSQL is reachable.

```powershell
Test-NetConnection -ComputerName db-rag.example.com -Port 5432
```

**Check** — `TcpTestSucceeded` is `True`. If it is `False`, use the [connection setup commands](#if-the-windows-client-cannot-connect) at the end of this runbook.

In pgAdmin on Windows, select your existing database in the object tree and open **Query Tool** using an account with permission to enable extensions. Run the checks first. [pgAdmin Query Tool](https://www.pgadmin.org/docs/pgadmin4/latest/query_tool.html)

```sql
SELECT current_database(), current_user;
SELECT name, default_version, installed_version
FROM pg_available_extensions
WHERE name = 'vector';
```

**Check** — The database name is the one provisioned for JiraRAG, and the second query returns a row for `vector`. If the row is missing, pgvector must be installed on the DB server before you can enable it. [PostgreSQL available extensions](https://www.postgresql.org/docs/17/view-pg-available-extensions.html)

```sql
CREATE EXTENSION IF NOT EXISTS vector;
SELECT extversion FROM pg_extension WHERE extname = 'vector';
```

**Check** — The last query returns the installed pgvector version. Use a pgvector build matching the PostgreSQL version and architecture if installation is needed on the DB server. [pgvector on Windows](https://github.com/pgvector/pgvector#windows)

## 2. Set up the application logins

Run in the same database as an administrator with permission to manage roles. Create only the roles that are missing. Use `jira_owner` for schema setup, `jira_collector` for the pipeline, and `jira_search_reader` for read-only search and reporting. If those roles already exist under other names, substitute the existing names in the grants and `.env` below.

```sql
SET password_encryption = 'scram-sha-256';
CREATE ROLE jira_owner LOGIN PASSWORD 'REPLACE_WITH_OWNER_PASSWORD';
CREATE ROLE jira_collector LOGIN PASSWORD 'REPLACE_WITH_COLLECTOR_PASSWORD';
CREATE ROLE jira_search_reader LOGIN PASSWORD 'REPLACE_WITH_READER_PASSWORD';
GRANT CONNECT, CREATE ON DATABASE defect_watchdog TO jira_owner;
GRANT CONNECT ON DATABASE defect_watchdog TO jira_collector, jira_search_reader;
```

Use your approved password provisioning process if secrets must stay out of pgAdmin query history. [PostgreSQL role passwords](https://www.postgresql.org/docs/17/sql-createrole.html)

```sql
SELECT rolname, rolcanlogin,
       has_database_privilege(rolname, current_database(), 'CONNECT') AS can_connect
FROM pg_roles
WHERE rolname IN ('jira_owner', 'jira_collector', 'jira_search_reader')
ORDER BY rolname;
```

**Check** — All three logins show `rolcanlogin` and `can_connect` as `true`.

For a dedicated JiraRAG database, the owner can restrict access after confirming that everyone who needs the database has a connection grant.

```sql
REVOKE CONNECT, TEMPORARY ON DATABASE defect_watchdog FROM PUBLIC;
```

## 3. Create the JiraRAG tables and grant access

In pgAdmin, open the target database under `jira_owner` or the existing JiraRAG schema owner. In **Query Tool → Open File**, open and execute each complete SQL file below in order. These are the commands that create or update the tables and views. If you use the [Python schema commands](#optional-python-schema-setup) instead, continue with the grants after those commands succeed.

1. [Collector tables](jira_collector/schema.sql)
2. [Extraction tables](jira_processing/schema.sql)
3. [Index and reporting views](jira_indexing/schema.sql)

Run these grants in the same database as the schema owner or authorized administrator after all three files succeed.

```sql
GRANT USAGE ON SCHEMA jira_ingest, jira_extract, jira_index TO jira_collector;
GRANT SELECT, INSERT, UPDATE, DELETE ON
    jira_ingest.issues, jira_ingest.attachment_content, jira_ingest.checkpoints,
    jira_extract.runs, jira_extract.passages, jira_index.collections, jira_index.embeddings
TO jira_collector;
GRANT SELECT ON jira_extract.current_passages, jira_index.current_passages TO jira_collector;
GRANT USAGE ON SCHEMA jira_index TO jira_search_reader;
GRANT SELECT ON jira_index.current_passages, jira_index.collections, jira_index.reporting_issues TO jira_search_reader;
```

```sql
SELECT to_regclass('jira_ingest.issues') AS issues,
       to_regclass('jira_extract.passages') AS passages,
       to_regclass('jira_index.current_passages') AS search_view,
       to_regclass('jira_index.reporting_issues') AS reporting_view,
       has_table_privilege('jira_search_reader', 'jira_index.reporting_issues', 'SELECT') AS can_report;
```

**Check** — All four object names appear and `can_report` is `true`.

## 4. Install Python and set the client configuration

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
JIRA_FETCH_COMMENTS=true
JIRA_FETCH_CHANGELOG=true
JIRA_FETCH_ATTACHMENTS=false
COLLECTOR_DATABASE_URL=postgresql://jira_collector:COLLECTOR_PASSWORD@db-rag.example.com:5432/defect_watchdog?sslmode=verify-full&sslrootcert=C%3A%2FApps%2Fcerts%2Fenterprise-ca.pem
JIRA_SEARCH_DATABASE_URL=postgresql://jira_search_reader:READER_PASSWORD@db-rag.example.com:5432/defect_watchdog?sslmode=verify-full&sslrootcert=C%3A%2FApps%2Fcerts%2Fenterprise-ca.pem
```

Replace sample project keys and issue types with your own. Leave the template defaults for the first test, including the six-month window and attachment flag. Keep `status`, `priority` and `created` in `JIRA_FIELDS` for reporting. A blank `JIRA_FIELDS=` requests all fields visible to the service account. In each database URL, percent-encode special characters in the password and any replacement CA file path. Keep the credential files private. [PostgreSQL connection URLs](https://www.postgresql.org/docs/17/libpq-connect.html#LIBPQ-CONNSTRING)

### Optional Python schema setup

This is the alternate way to apply the same three schema scripts from step 3. The database and pgvector must already be ready. Create a private `.env.db-admin` for the schema owner on the Windows client, with the same DB host and CA file as the runtime `.env`.

```dotenv
COLLECTOR_DATABASE_URL=postgresql://jira_owner:OWNER_PASSWORD@db-rag.example.com:5432/defect_watchdog?sslmode=verify-full&sslrootcert=C%3A%2FApps%2Fcerts%2Fenterprise-ca.pem
```

```powershell
.\.venv\Scripts\python.exe -m jira_collector --env-file .env.db-admin init-db
.\.venv\Scripts\python.exe -m jira_processing --env-file .env.db-admin init-db
.\.venv\Scripts\python.exe -m jira_indexing --env-file .env.db-admin init-db
```

**Check** — The commands confirm `jira_ingest`, `jira_extract`, and `jira_index`. Apply the grants and run the checks in step 3 in pgAdmin. Store `.env.db-admin` in a restricted admin location after setup. Daily tasks use `.env`.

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

For an attachment check, set `JIRA_FETCH_ATTACHMENTS=true` and repeat the four commands with an issue that has an attachment. For screenshots or scanned PDFs, set `JIRA_EXTRACT_TESSERACT='C:\Program Files\Tesseract-OCR\tesseract.exe'` if Tesseract is installed.

Use the [daily runbook](WINDOWS_DAILY_RUN.md) to load the full history and schedule refreshes. Use the [Copilot and MCP runbook](WINDOWS_COPILOT_MCP.md) to test this same Jira issue in Copilot.

## If the Windows client cannot connect

Use a working pgAdmin connection as the DB administrator to check the server settings. If remote access is unavailable, the DB server administrator can use a local connection.

```sql
SHOW config_file;
SHOW hba_file;
SHOW listen_addresses;
SHOW port;
SHOW ssl;
```

If listener or TLS settings need to change, update `postgresql.conf` on the **DB server**. Use the server's private IP and keep its existing required listen addresses. Use the actual server certificate and key files. [PostgreSQL listener settings](https://www.postgresql.org/docs/17/runtime-config-connection.html) · [Server TLS setup](https://www.postgresql.org/docs/17/ssl-tcp.html)

```text
listen_addresses = 'localhost,10.20.30.40'
port = 5432
ssl = on
ssl_cert_file = 'server.crt'
ssl_key_file = 'server.key'
```

In `pg_hba.conf` on the **DB server**, add the client rule before broader matching rules. Use the Windows client's IP as seen by the DB server. [PostgreSQL client authentication](https://www.postgresql.org/docs/17/auth-pg-hba-conf.html)

```text
hostssl defect_watchdog jira_owner,jira_collector,jira_search_reader 10.20.30.50/32 scram-sha-256
```

If a Windows Firewall rule is needed, run this in elevated PowerShell on the **DB server**. [Windows Firewall rule](https://learn.microsoft.com/en-us/powershell/module/netsecurity/new-netfirewallrule)

```powershell
New-NetFirewallRule -DisplayName 'PostgreSQL from JiraRAG client' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 5432 -RemoteAddress 10.20.30.50
```

If you changed the listener or port, use elevated PowerShell on the **DB server** to restart PostgreSQL. Replace the example service name with the name returned by `Get-Service`.

```powershell
Get-Service -Name 'postgresql*'
Restart-Service -Name 'postgresql-x64-17'
```

If you changed only the client authentication rules, run this in pgAdmin instead of restarting the service.

```sql
SELECT pg_reload_conf();
```

**Check** — Run `Test-NetConnection` from step 1 again. After the port check passes, open Query Tool in the target database and repeat `SELECT current_database(), current_user;`.

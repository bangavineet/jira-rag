# Windows runbook 2 · Daily operation

Run these steps on the **Windows client** in `C:\Apps\DefectWatchdog`. Start after the [one-time setup](WINDOWS_RUNBOOK.md) passes. The scheduled job uses the same `.env` as the one-issue test.

## 1. Load the initial six months

If this collection already has a successful backfill, start at step 2. Set `JIRA_FETCH_ATTACHMENTS=true` in `.env` before backfill if the team needs attachment content. For existing history collected with attachments disabled, a new backfill picks up those files.

```powershell
Set-Location -LiteralPath 'C:\Apps\DefectWatchdog'
.\.venv\Scripts\python.exe -m jira_collector backfill
.\.venv\Scripts\python.exe -m jira_processing run --limit 5000
.\.venv\Scripts\python.exe -m jira_indexing run --limit 50000
```

**Check** — The collector prints a `checkpoint` timestamp. Extraction prints the issue and passage counts. Repeat indexing until `selected: 0`. Run the known-issue search from step 3 to confirm the results are available.

## 2. Set up the 8 a.m. refresh

Use the included [Run-Daily.ps1](Run-Daily.ps1) in the project folder. It runs the Jira delta, extraction, and indexing in order. Each run appends its stage statuses and output to `logs\pipeline-YYYY-MM-DD.log`.

Run it once in PowerShell with `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File 'C:\Apps\DefectWatchdog\Run-Daily.ps1'`. The example uses `RemoteSigned` for this process. If your enterprise enforces a script policy, use its approved signing or execution settings. [PowerShell execution policies](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_execution_policies/)

Then open **Task Scheduler → Create Task** on the client.

| Setting | Value |
| --- | --- |
| Account | Windows account with network access to Jira and PostgreSQL, read access to the project, `.env`, CA and model, and write access to logs. Select **Run whether user is logged on or not**. |
| Trigger | Daily at **8:00 a.m. Windows local time**. |
| Program | `powershell.exe` |
| Arguments | `-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "C:\Apps\DefectWatchdog\Run-Daily.ps1"` |
| Start in | `C:\Apps\DefectWatchdog` |
| If already running | **Do not start a new instance**. |

**Check** — Start the task manually and confirm **Last Run Result** is `0x0`. VS Code can stay closed during the refresh. [Task Scheduler network logon settings](https://learn.microsoft.com/en-us/windows/win32/taskschd/principal-logontype)

## 3. Check the run and one Jira defect

From the project folder, check today's pipeline log and look up a recently updated in-scope defect. Replace `PAY-241` with its key.

```powershell
Get-Content -LiteralPath ".\logs\pipeline-$(Get-Date -Format yyyy-MM-dd).log" -Tail 40
.\.venv\Scripts\python.exe -m jira_search 'PAY-241' --issue-key PAY-241 --json
```

**Check** — The log shows `SUCCEEDED` for all three stages and the daily refresh. The Jira collector's own `default-YYYY-MM-DD.log` records per-issue outcomes. Zero changes is normal on a quiet day. The lookup returns the expected Jira key and a source reference.

If a stage fails, the pipeline log shows `FAILED` and marks later stages `SKIPPED`. Task Scheduler receives the failure exit code. Correct the error and rerun the task. A failed Jira collection keeps the prior checkpoint for retry. Check the extraction output for `partial` if you are verifying attachments.

For a named collection, append `-ProfileFile .env.payments -LogDirectory .\logs\payments` to the task arguments, using your own profile file and log folder. `-EnvFile` can select a different common settings file. Relative paths start from the project folder.

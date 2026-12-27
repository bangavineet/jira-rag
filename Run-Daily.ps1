[CmdletBinding()]
param(
    [string]$EnvFile = '.env',
    [string]$ProfileFile,
    [string]$LogDirectory = '.\logs'
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$started = Get-Date
$runId = [guid]::NewGuid().ToString('N').Substring(0, 8)
$logFolder = New-Item -ItemType Directory -Path $LogDirectory -Force
$logPath = Join-Path $logFolder.FullName ('pipeline-{0:yyyy-MM-dd}.log' -f $started)
$pipelinePython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

function Write-RunLog {
    param([string]$Message)

    $line = '{0:yyyy-MM-dd HH:mm:ss zzz} [{1}] {2}' -f (Get-Date), $runId, $Message
    Add-Content -LiteralPath $logPath -Value $line -Encoding UTF8
    Write-Host $line
}

function Invoke-Stage {
    param([string]$Name, [string[]]$PythonArguments)

    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $pipelinePython
    $info.WorkingDirectory = $PSScriptRoot
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    # The arguments are fixed switches and resolved Windows file paths. Quote paths that contain spaces.
    $info.Arguments = ($PythonArguments | ForEach-Object { '"{0}"' -f $_ }) -join ' '

    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $info
    try {
        if (-not $process.Start()) { throw "Could not start $Name." }
        # Drain both streams together so a stage can write to either without blocking.
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $process.WaitForExit()
        foreach ($line in ($stdout.GetAwaiter().GetResult() -split '\r?\n')) {
            if ($line) { Write-RunLog "$Name | $line" }
        }
        foreach ($line in ($stderr.GetAwaiter().GetResult() -split '\r?\n')) {
            if ($line) { Write-RunLog "$Name | stderr | $line" }
        }
        return $process.ExitCode
    }
    finally {
        $process.Dispose()
    }
}

$stages = @(
    @{ Name = 'Jira delta'; Module = 'jira_collector'; Command = @('delta') }
    @{ Name = 'Extraction'; Module = 'jira_processing'; Command = @('run', '--limit', '5000') }
    @{ Name = 'Indexing'; Module = 'jira_indexing'; Command = @('run', '--limit', '50000') }
)

try {
    Write-RunLog 'Daily refresh | STARTED'
    if (-not (Test-Path -LiteralPath $pipelinePython -PathType Leaf)) {
        throw 'Python was not found in .venv\Scripts. Complete the Windows setup before running this task.'
    }
    if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
        throw "Settings file not found: $EnvFile"
    }
    $settingsArgs = @('--env-file', (Resolve-Path -LiteralPath $EnvFile).Path)
    if ($ProfileFile) {
        if (-not (Test-Path -LiteralPath $ProfileFile -PathType Leaf)) {
            throw "Collection settings file not found: $ProfileFile"
        }
        $settingsArgs += @('--profile-file', (Resolve-Path -LiteralPath $ProfileFile).Path)
    }

    $exitCode = 0
    foreach ($stage in $stages) {
        $name = $stage.Name
        if ($exitCode -ne 0) {
            Write-RunLog "$name | SKIPPED | an earlier stage failed"
            continue
        }

        Write-RunLog "$name | STARTED"
        $timer = [System.Diagnostics.Stopwatch]::StartNew()
        try {
            $arguments = @('-X', 'utf8', '-m', $stage.Module) + $settingsArgs + $stage.Command
            $exitCode = Invoke-Stage -Name $name -PythonArguments $arguments
        }
        catch {
            $exitCode = 1
            Write-RunLog "$name | $($_.Exception.Message)"
        }
        $status = if ($exitCode -eq 0) { 'SUCCEEDED' } else { 'FAILED' }
        Write-RunLog ('{0} | {1} | exit={2} | duration={3:0.0}s' -f $name, $status, $exitCode, $timer.Elapsed.TotalSeconds)
    }

    $status = if ($exitCode -eq 0) { 'SUCCEEDED' } else { 'FAILED' }
    Write-RunLog "Daily refresh | $status | exit=$exitCode"
    exit $exitCode
}
catch {
    Write-RunLog "Daily refresh | FAILED | $($_.Exception.Message)"
    exit 1
}

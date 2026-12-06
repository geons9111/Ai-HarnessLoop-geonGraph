<#
.SYNOPSIS
  Windows Standalone PMO Wrapper (adapters/windows/pmo.ps1)
  Mirrors scripts/pmo.sh (submit / wait / handover / daemon) for Windows PowerShell 5.1+.
#>
param(
  [Parameter(Position = 0)]
  [ValidateSet("submit", "wait", "handover", "daemon", "help")]
  [string]$Subcommand = "help",
  [string]$TaskRoot = "",
  [string]$TaskId = "",
  [string]$CommandFile = "",
  [string]$SessionId = "session-001",
  [string]$Client = "antigravity",
  [string]$LeaseId = "",
  [double]$PollInterval = 2.0
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$PmoPy = Join-Path $RepoRoot "scripts\pmo.py"
if ([string]::IsNullOrWhiteSpace($TaskRoot)) {
  $TaskRoot = $RepoRoot
}

$PythonExe = if (Get-Command python -ErrorAction SilentlyContinue) { "python" } else { "py" }

switch ($Subcommand) {
  "help" {
    Write-Host "Usage: pmo.ps1 <submit|wait|handover|daemon> -TaskId <HRN-...> [-TaskRoot <dir>] [-CommandFile <yml>] [-SessionId <id>] [-Client <client>] [-LeaseId <id>]"
    exit 0
  }
  "submit" {
    if ([string]::IsNullOrWhiteSpace($TaskId) -or [string]::IsNullOrWhiteSpace($CommandFile)) {
      Write-Error "submit requires -TaskId and -CommandFile"
      exit 2
    }
    $InboxDir = Join-Path $TaskRoot ".agents\.tasks\$TaskId\inbox"
    New-Item -ItemType Directory -Force -Path $InboxDir | Out-Null
    $Dest = Join-Path $InboxDir (Split-Path -Leaf $CommandFile)
    if (Test-Path $Dest) {
      Write-Error "Refusing overwrite of existing inbox command: $Dest"
      exit 3
    }
    Copy-Item -Path $CommandFile -Destination $Dest
    & $PythonExe $PmoPy tick --repo-root $RepoRoot --task-root $TaskRoot --task-id $TaskId
    exit $LASTEXITCODE
  }
  "wait" {
    if ([string]::IsNullOrWhiteSpace($TaskId)) {
      Write-Error "wait requires -TaskId"
      exit 2
    }
    & $PythonExe $PmoPy wait --repo-root $RepoRoot --task-root $TaskRoot --task-id $TaskId --session-id $SessionId
    exit $LASTEXITCODE
  }
  "handover" {
    if ([string]::IsNullOrWhiteSpace($TaskId)) {
      Write-Error "handover requires -TaskId"
      exit 2
    }
    $Now = [DateTime]::UtcNow
    $Ts = $Now.ToString("yyyyMMddTHHmmssZ")
    $Created = $Now.ToString("yyyy-MM-ddTHH:mm:ssZ")
    $Slug = ($SessionId.ToLowerInvariant() -replace "[^a-z0-9]", "")
    while ($Slug.Length -lt 4) { $Slug += "0" }
    if ([string]::IsNullOrWhiteSpace($LeaseId)) {
      $LeaseId = "LEASE-$Ts-$Slug"
    }
    $CmdId = "CMD-$Ts-handover-$Slug"
    $InboxDir = Join-Path $TaskRoot ".agents\.tasks\$TaskId\inbox"
    New-Item -ItemType Directory -Force -Path $InboxDir | Out-Null
    $InboxFile = Join-Path $InboxDir "$CmdId.yml"
    if (Test-Path $InboxFile) {
      Write-Error "Refusing overwrite of existing handover command: $InboxFile"
      exit 3
    }
    $Yaml = @"
schema_version: "1.0"
command_id: "$CmdId"
task_id: "$TaskId"
created_at: "$Created"
sender_role: "pm"
sender_id: "$SessionId"
sender_client: "$Client"
lease_id: "$LeaseId"
lease_epoch: 0
action: "handover"
request_version: 1
target_assignment_id: null
target_step_id: null
expected_result_set_hash: null
payload_ref: null
"@
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($InboxFile, ($Yaml -replace "`r`n", "`n"), $Utf8NoBom)
    & $PythonExe $PmoPy tick --repo-root $RepoRoot --task-root $TaskRoot --task-id $TaskId
    exit $LASTEXITCODE
  }
  "daemon" {
    & $PythonExe $PmoPy daemon --repo-root $RepoRoot --poll-interval $PollInterval
    exit $LASTEXITCODE
  }
}

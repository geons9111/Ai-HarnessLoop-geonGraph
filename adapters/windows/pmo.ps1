<#
.SYNOPSIS
  Windows Standalone PMO Thin Compatibility Wrapper (adapters/windows/pmo.ps1)
  Forwards submit / wait / handover / daemon directly to python scripts/pmo.py.
#>

$ErrorActionPreference = "Continue"

function Write-StderrAndExit {
  param(
    [string]$Message,
    [int]$Code = 2
  )
  [Console]::Error.WriteLine($Message)
  exit $Code
}

function Show-Usage {
  Write-Host "Usage: pmo.ps1 <submit|wait|handover|daemon|help> [options]"
  Write-Host "  submit   -TaskId <HRN-...> -CommandFile <yml> [-TaskRoot <dir>] [-Adapter <id>] [-IsolationDriver <drv>] [-WorkerCmd <cmd>] [-NoTick]"
  Write-Host "  wait     -TaskId <HRN-...> [-TaskRoot <dir>] [-SessionId <id>]"
  Write-Host "  handover -TaskId <HRN-...> [-TaskRoot <dir>] [-Client <client>] [-SessionId <id>] [-LeaseId <id>] [-NoTick]"
  Write-Host "  daemon   [-TaskRoot <dir>] [-Adapter <id>] [-IsolationDriver <drv>] [-WorkerCmd <cmd>] [-PollInterval <sec>] [-Once]"
}

function Resolve-FromCwdPreservingLinks {
  param([string]$RawPath)
  if ([string]::IsNullOrWhiteSpace($RawPath)) {
    return $RawPath
  }
  if ([System.IO.Path]::IsPathRooted($RawPath)) {
    return $RawPath
  }
  return [System.IO.Path]::Combine($PWD.ProviderPath, $RawPath)
}

function Find-PythonInvocation {
  $pyCmds = Get-Command python -All -ErrorAction SilentlyContinue
  foreach ($c in $pyCmds) {
    $src = $c.Source
    if ([string]::IsNullOrWhiteSpace($src)) { continue }
    if ($src -like "*\Microsoft\WindowsApps\*") { continue }
    try {
      & $src -c "import sys; raise SystemExit(0)" *> $null
      if ($LASTEXITCODE -eq 0) {
        return @($src)
      }
    } catch {
      continue
    }
  }

  $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
  if ($null -ne $pyLauncher -and -not [string]::IsNullOrWhiteSpace($pyLauncher.Source)) {
    $pySrc = $pyLauncher.Source
    try {
      & $pySrc -3 -c "import sys; raise SystemExit(0)" *> $null
      if ($LASTEXITCODE -eq 0) {
        return @($pySrc, "-3")
      }
    } catch {
    }
    try {
      & $pySrc -c "import sys; raise SystemExit(0)" *> $null
      if ($LASTEXITCODE -eq 0) {
        return @($pySrc)
      }
    } catch {
    }
  }

  return $null
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).ProviderPath
$PmoPy = Join-Path $RepoRoot "scripts\pmo.py"

$RawArgs = @($args)
if ($RawArgs.Count -eq 0) {
  Show-Usage
  exit 0
}

$PositionalSubcmd = $null
$FlagSubcmd = $null
$KnownOptionNames = @(
  "-subcommand",
  "-taskroot",
  "-taskid",
  "-commandfile",
  "-sessionid",
  "-client",
  "-leaseid",
  "-adapter",
  "-isolationdriver",
  "-workercmd",
  "-notick",
  "-pollinterval",
  "-once"
)
$SwitchOptionNames = @("-notick", "-once")

$ParsedOpts = @{}
$Idx = 0
while ($Idx -lt $RawArgs.Count) {
  $Tok = [string]$RawArgs[$Idx]
  if ($Tok.StartsWith("-")) {
    $Key = $Tok.ToLowerInvariant()
    if ($Key -eq "-subcommand") {
      if ($null -ne $FlagSubcmd) {
        Write-StderrAndExit "Duplicate option: -Subcommand" 2
      }
      if ($Idx + 1 -ge $RawArgs.Count) {
        Write-StderrAndExit "Missing value for option: -Subcommand" 2
      }
      $NextVal = [string]$RawArgs[$Idx + 1]
      if ($KnownOptionNames -contains $NextVal.ToLowerInvariant()) {
        Write-StderrAndExit "Missing value for option: -Subcommand" 2
      }
      $FlagSubcmd = $NextVal
      $Idx += 2
      continue
    }

    if ($SwitchOptionNames -contains $Key) {
      if ($ParsedOpts.ContainsKey($Key)) {
        Write-StderrAndExit "Duplicate option: $Tok" 2
      }
      $ParsedOpts[$Key] = $true
      $Idx += 1
      continue
    }

    if ($KnownOptionNames -contains $Key) {
      if ($ParsedOpts.ContainsKey($Key)) {
        Write-StderrAndExit "Duplicate option: $Tok" 2
      }
      if ($Idx + 1 -ge $RawArgs.Count) {
        Write-StderrAndExit "Missing value for option: $Tok" 2
      }
      $NextVal = [string]$RawArgs[$Idx + 1]
      if ($KnownOptionNames -contains $NextVal.ToLowerInvariant()) {
        Write-StderrAndExit "Missing value for option: $Tok" 2
      }
      $ParsedOpts[$Key] = $NextVal
      $Idx += 2
      continue
    }

    Write-StderrAndExit "Unknown option: $Tok" 2
  } else {
    if ($Idx -eq 0 -and $null -eq $PositionalSubcmd) {
      $PositionalSubcmd = $Tok
      $Idx += 1
      continue
    }
    Write-StderrAndExit "Unexpected positional argument: $Tok" 2
  }
}

if ($null -ne $PositionalSubcmd -and $null -ne $FlagSubcmd) {
  Write-StderrAndExit "Cannot specify both positional subcommand and -Subcommand" 2
}

$Subcommand = if ($null -ne $PositionalSubcmd) { $PositionalSubcmd } elseif ($null -ne $FlagSubcmd) { $FlagSubcmd } else { "help" }
$SubcommandLower = $Subcommand.ToLowerInvariant()

function Assert-AllowedOptions {
  param(
    [string]$SubName,
    [hashtable]$Opts,
    [string[]]$Allowed
  )
  foreach ($k in $Opts.Keys) {
    if ($Allowed -notcontains $k) {
      Write-StderrAndExit "Option '$k' is not supported for subcommand '$SubName'" 2
    }
  }
}

if ($SubcommandLower -eq "help") {
  if ($ParsedOpts.Count -gt 0) {
    Write-StderrAndExit "Subcommand 'help' does not accept extra options" 2
  }
  Show-Usage
  exit 0
}

$PyArgs = @()

switch ($SubcommandLower) {
  "submit" {
    Assert-AllowedOptions "submit" $ParsedOpts @("-taskid", "-commandfile", "-taskroot", "-adapter", "-isolationdriver", "-workercmd", "-notick")
    $TaskId = if ($ParsedOpts.ContainsKey("-taskid")) { [string]$ParsedOpts["-taskid"] } else { "" }
    $CommandFile = if ($ParsedOpts.ContainsKey("-commandfile")) { [string]$ParsedOpts["-commandfile"] } else { "" }
    if ([string]::IsNullOrWhiteSpace($TaskId) -or [string]::IsNullOrWhiteSpace($CommandFile)) {
      Write-StderrAndExit "submit requires -TaskId and -CommandFile" 2
    }
    $TaskRoot = if ($ParsedOpts.ContainsKey("-taskroot")) { Resolve-FromCwdPreservingLinks ([string]$ParsedOpts["-taskroot"]) } else { $RepoRoot }
    $ResolvedCmdFile = Resolve-FromCwdPreservingLinks $CommandFile
    $PyArgs = @(
      $PmoPy, "submit",
      "--repo-root", $RepoRoot,
      "--task-root", $TaskRoot,
      "--task-id", $TaskId,
      "--command-file", $ResolvedCmdFile
    )
    if ($ParsedOpts.ContainsKey("-adapter")) {
      $PyArgs += @("--adapter", [string]$ParsedOpts["-adapter"])
    }
    if ($ParsedOpts.ContainsKey("-isolationdriver")) {
      $PyArgs += @("--isolation-driver", [string]$ParsedOpts["-isolationdriver"])
    }
    if ($ParsedOpts.ContainsKey("-workercmd")) {
      $PyArgs += @("--worker-cmd", [string]$ParsedOpts["-workercmd"])
    }
    if ($ParsedOpts.ContainsKey("-notick")) {
      $PyArgs += "--no-tick"
    }
  }

  "wait" {
    Assert-AllowedOptions "wait" $ParsedOpts @("-taskid", "-taskroot", "-sessionid")
    $TaskId = if ($ParsedOpts.ContainsKey("-taskid")) { [string]$ParsedOpts["-taskid"] } else { "" }
    if ([string]::IsNullOrWhiteSpace($TaskId)) {
      Write-StderrAndExit "wait requires -TaskId" 2
    }
    $TaskRoot = if ($ParsedOpts.ContainsKey("-taskroot")) { Resolve-FromCwdPreservingLinks ([string]$ParsedOpts["-taskroot"]) } else { $RepoRoot }
    $SessionId = if ($ParsedOpts.ContainsKey("-sessionid")) { [string]$ParsedOpts["-sessionid"] } else { "session-001" }
    $PyArgs = @(
      $PmoPy, "wait",
      "--repo-root", $RepoRoot,
      "--task-root", $TaskRoot,
      "--task-id", $TaskId,
      "--session-id", $SessionId
    )
  }

  "handover" {
    Assert-AllowedOptions "handover" $ParsedOpts @("-taskid", "-taskroot", "-client", "-sessionid", "-leaseid", "-notick")
    $TaskId = if ($ParsedOpts.ContainsKey("-taskid")) { [string]$ParsedOpts["-taskid"] } else { "" }
    if ([string]::IsNullOrWhiteSpace($TaskId)) {
      Write-StderrAndExit "handover requires -TaskId" 2
    }
    $TaskRoot = if ($ParsedOpts.ContainsKey("-taskroot")) { Resolve-FromCwdPreservingLinks ([string]$ParsedOpts["-taskroot"]) } else { $RepoRoot }
    $Client = if ($ParsedOpts.ContainsKey("-client")) { [string]$ParsedOpts["-client"] } else { "antigravity" }
    $SessionId = if ($ParsedOpts.ContainsKey("-sessionid")) { [string]$ParsedOpts["-sessionid"] } else { "session-001" }
    $PyArgs = @(
      $PmoPy, "handover",
      "--repo-root", $RepoRoot,
      "--task-root", $TaskRoot,
      "--task-id", $TaskId,
      "--client", $Client,
      "--session-id", $SessionId
    )
    if ($ParsedOpts.ContainsKey("-leaseid")) {
      $PyArgs += @("--lease-id", [string]$ParsedOpts["-leaseid"])
    }
    if ($ParsedOpts.ContainsKey("-notick")) {
      $PyArgs += "--no-tick"
    }
  }

  "daemon" {
    Assert-AllowedOptions "daemon" $ParsedOpts @("-taskroot", "-adapter", "-isolationdriver", "-workercmd", "-pollinterval", "-once")
    $PollStr = if ($ParsedOpts.ContainsKey("-pollinterval")) { [string]$ParsedOpts["-pollinterval"] } else { "2.0" }
    [double]$PollVal = 0.0
    $ParsedOk = [double]::TryParse(
      $PollStr,
      [System.Globalization.NumberStyles]::Float,
      [System.Globalization.CultureInfo]::InvariantCulture,
      [ref]$PollVal
    )
    if (-not $ParsedOk -or [double]::IsNaN($PollVal) -or [double]::IsInfinity($PollVal) -or $PollVal -le 0.0) {
      Write-StderrAndExit "Invalid -PollInterval (must be a positive float): $PollStr" 2
    }
    $PyArgs = @(
      $PmoPy, "daemon",
      "--repo-root", $RepoRoot,
      "--poll-interval", $PollVal.ToString([System.Globalization.CultureInfo]::InvariantCulture)
    )
    if ($ParsedOpts.ContainsKey("-taskroot")) {
      $PyArgs += @("--task-root", (Resolve-FromCwdPreservingLinks ([string]$ParsedOpts["-taskroot"])))
    }
    if ($ParsedOpts.ContainsKey("-adapter")) {
      $PyArgs += @("--adapter", [string]$ParsedOpts["-adapter"])
    }
    if ($ParsedOpts.ContainsKey("-isolationdriver")) {
      $PyArgs += @("--isolation-driver", [string]$ParsedOpts["-isolationdriver"])
    }
    if ($ParsedOpts.ContainsKey("-workercmd")) {
      $PyArgs += @("--worker-cmd", [string]$ParsedOpts["-workercmd"])
    }
    if ($ParsedOpts.ContainsKey("-once")) {
      $PyArgs += "--once"
    }
  }

  default {
    Write-StderrAndExit "Unknown subcommand: $Subcommand" 2
  }
}

$PyInvRaw = Find-PythonInvocation
if ($null -eq $PyInvRaw) {
  Write-StderrAndExit "Unable to locate a working Python interpreter (checked python, py -3, py)" 2
}
[string[]]$PyInv = @($PyInvRaw)
if ($PyInv.Count -eq 0 -or [string]::IsNullOrWhiteSpace($PyInv[0])) {
  Write-StderrAndExit "Unable to locate a working Python interpreter (checked python, py -3, py)" 2
}

$PyExe = $PyInv[0]
[string[]]$PyPrefix = if ($PyInv.Count -gt 1) { @($PyInv[1..($PyInv.Count - 1)]) } else { @() }
& $PyExe @PyPrefix @PyArgs
exit $LASTEXITCODE

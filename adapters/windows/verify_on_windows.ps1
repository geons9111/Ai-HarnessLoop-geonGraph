<#
.SYNOPSIS
  Windows Standalone Verification Script (adapters/windows/verify_on_windows.ps1)
  Verifies unit tests, tool/skill selftest, Gate 4 with windows adapter, and adapter config.
#>
$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$PythonExe = if (Get-Command python -ErrorAction SilentlyContinue) { "python" } else { "py" }

Push-Location $RepoRoot
try {
  Write-Host "=== [1/4] Full Python unittest suite (Windows standalone) ==="
  & $PythonExe -m unittest discover -s tests -v
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

  Write-Host "=== [2/4] Harness tool/skill self-diagnostics ==="
  & $PythonExe scripts\check_team_harness.py --selftest
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

  Write-Host "=== [3/4] Gate 4 pre-commit check (--adapter windows) ==="
  & $PythonExe .githooks\pre-commit --adapter windows
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

  Write-Host "=== [4/4] Inspect windows adapter configuration ==="
  & $PythonExe scripts\harness.py adapter show --adapter windows
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

  Write-Host "ALL WINDOWS STANDALONE CHECKS PASSED"
}
finally {
  Pop-Location
}

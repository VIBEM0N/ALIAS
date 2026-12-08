<#
  Update ALIAS from its git repository. SPEC section 6f.7.

    powershell -ExecutionPolicy Bypass -File scripts\update.ps1 [-NoStart]

  Quits a running ALIAS, pulls the latest commits (fast-forward only, so local changes are
  never overwritten), re-syncs the Python packages, rebuilds ALIAS.exe and starts ALIAS again.
#>
param([switch]$NoStart)

$ErrorActionPreference = 'Stop'
$App = Split-Path -Parent $PSScriptRoot
$Data = Join-Path $App 'data'

$instance = Join-Path $Data 'instance.json'
if (Test-Path -LiteralPath $instance) {
    try {
        $info = Get-Content -LiteralPath $instance -Raw | ConvertFrom-Json
        Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$($info.port)/api/app/quit" -ContentType 'application/json' -Body '{}' -TimeoutSec 5 | Out-Null
        Write-Host "Asked the running ALIAS to quit."
        for ($i = 0; $i -lt 30 -and (Get-Process -Id $info.pid -ErrorAction SilentlyContinue); $i++) { Start-Sleep -Milliseconds 500 }
    } catch { }
}

$git = (Get-Command git -ErrorAction SilentlyContinue).Source
if (-not $git -and (Test-Path 'C:\Program Files\Git\cmd\git.exe')) { $git = 'C:\Program Files\Git\cmd\git.exe' }
if ($git -and (Test-Path -LiteralPath (Join-Path $App '.git'))) {
    $before = & $git -C $App rev-parse --short HEAD
    & $git -C $App pull --ff-only
    if ($LASTEXITCODE -ne 0) { throw "git pull failed (local changes or no remote?). Nothing was changed." }
    $after = & $git -C $App rev-parse --short HEAD
    Write-Host "Code: $before -> $after"
} else {
    Write-Host "No git repository or git not found: skipping the code update." -ForegroundColor Yellow
}

& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'bootstrap.ps1') -Check
if ($LASTEXITCODE -ne 0) { throw "Environment re-sync failed; see the logs folder." }
& (Join-Path $PSScriptRoot 'build_launcher.ps1')

if (-not $NoStart) { Start-Process -FilePath (Join-Path $App 'ALIAS.exe') -WorkingDirectory $App }
Write-Host "ALIAS is up to date." -ForegroundColor Green

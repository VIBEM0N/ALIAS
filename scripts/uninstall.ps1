<#
  Uninstall the ALIAS app registration (Settings > Apps runs this). SPEC section 6f.5.

    powershell -ExecutionPolicy Bypass -File scripts\uninstall.ps1 [-Quiet]

  Stops ALIAS if it runs, removes the Start menu / desktop shortcuts, the Settings > Apps entry
  and ALIAS.exe. Your data (chats, notes, projects, settings in data\) is KEPT unless you
  type DELETE when asked. The ALIAS folder itself (code + Python environment) stays; delete
  it yourself if you no longer want it. -Quiet never asks and always keeps your data.
#>
param([switch]$Quiet)

$ErrorActionPreference = 'Stop'
$App = Split-Path -Parent $PSScriptRoot
$Exe = Join-Path $App 'ALIAS.exe'
$Data = Join-Path $App 'data'

Write-Host "Uninstalling ALIAS ($App)" -ForegroundColor Cyan

# 1. stop a running ALIAS
$instance = Join-Path $Data 'instance.json'
if (Test-Path -LiteralPath $instance) {
    try {
        $info = Get-Content -LiteralPath $instance -Raw | ConvertFrom-Json
        Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$($info.port)/api/app/quit" -ContentType 'application/json' -Body '{}' -TimeoutSec 5 | Out-Null
        Write-Host "  asked the running ALIAS to quit"
        for ($i = 0; $i -lt 30 -and (Get-Process -Id $info.pid -ErrorAction SilentlyContinue); $i++) { Start-Sleep -Milliseconds 500 }
    } catch { Write-Host "  ALIAS was not running" }
}

# 2. shortcuts that point at this ALIAS.exe
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) {
    $lnk = Join-Path $dir 'ALIAS.lnk'
    if ((Test-Path -LiteralPath $lnk) -and ($shell.CreateShortcut($lnk).TargetPath -eq $Exe)) {
        Remove-Item -LiteralPath $lnk -Force
        Write-Host "  removed $lnk"
    }
}

# 3. Settings > Apps entry and the launcher
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\ALIAS'
if (Test-Path $key) { Remove-Item -Path $key -Recurse -Force; Write-Host "  removed the Settings > Apps entry" }
if (Test-Path -LiteralPath $Exe) { Remove-Item -LiteralPath $Exe -Force -ErrorAction SilentlyContinue; Write-Host "  removed ALIAS.exe" }

# 4. data: kept unless you say otherwise
if (-not $Quiet -and (Test-Path -LiteralPath $Data)) {
    Write-Host ""
    Write-Host "Your data is in $Data (chats, notes vault, projects, settings)." -ForegroundColor Yellow
    $answer = Read-Host "Type DELETE to remove it permanently, or press Enter to keep it"
    if ($answer -ceq 'DELETE') {
        Remove-Item -LiteralPath $Data -Recurse -Force
        Write-Host "  data deleted" -ForegroundColor Red
    } else {
        Write-Host "  data kept"
    }
}
Write-Host "ALIAS is uninstalled. The folder $App is still there; run scripts\install.ps1 to install it again." -ForegroundColor Green
if (-not $Quiet) { Read-Host "Press Enter to close" | Out-Null }

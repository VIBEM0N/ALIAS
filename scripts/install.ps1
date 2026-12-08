<#
  Install ALIAS as a Windows app for the current user (no admin rights). SPEC section 6f.5.

    powershell -ExecutionPolicy Bypass -File scripts\install.ps1 [-Desktop]

  1. Builds ALIAS.exe (icon + version) and makes sure the Python environment is ready.
  2. Adds "ALIAS" to the Start menu (and to the desktop with -Desktop).
  3. Registers ALIAS in Settings > Apps (HKCU), with uninstall.ps1 as its uninstaller.

  ALIAS stays where it is (this folder); nothing is copied elsewhere. Run it again any time.
#>
param([switch]$Desktop)

$ErrorActionPreference = 'Stop'
$App = Split-Path -Parent $PSScriptRoot
$Exe = Join-Path $App 'ALIAS.exe'

Write-Host "Installing ALIAS from $App" -ForegroundColor Cyan

# 1. launcher + environment
& (Join-Path $PSScriptRoot 'build_launcher.ps1')
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'bootstrap.ps1') -Check
if ($LASTEXITCODE -ne 0) { throw "Environment setup failed; see the logs folder." }

$version = (Get-Item -LiteralPath $Exe).VersionInfo.ProductVersion

# 2. shortcuts
function New-Shortcut([string]$Path) {
    $shell = New-Object -ComObject WScript.Shell
    $lnk = $shell.CreateShortcut($Path)
    $lnk.TargetPath = $Exe
    $lnk.WorkingDirectory = $App
    $lnk.IconLocation = "$Exe,0"
    $lnk.Description = 'ALIAS - local AI workstation'
    $lnk.Save()
    Write-Host "  shortcut: $Path"
}
$programs = [Environment]::GetFolderPath('Programs')          # Start menu for this user
New-Shortcut (Join-Path $programs 'ALIAS.lnk')
if ($Desktop) { New-Shortcut (Join-Path ([Environment]::GetFolderPath('Desktop')) 'ALIAS.lnk') }

# 3. Settings > Apps entry (per user)
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\ALIAS'
New-Item -Path $key -Force | Out-Null
$uninstall = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $PSScriptRoot 'uninstall.ps1') + '"'
$values = @{
    DisplayName = 'ALIAS'; DisplayVersion = $version; Publisher = 'ALIAS (local build)'
    DisplayIcon = "$Exe,0"; InstallLocation = $App; UninstallString = $uninstall
    Comments = 'Local AI workstation (LM Studio)'
}
foreach ($k in $values.Keys) { Set-ItemProperty -Path $key -Name $k -Value $values[$k] }
Set-ItemProperty -Path $key -Name NoModify -Value 1 -Type DWord
Set-ItemProperty -Path $key -Name NoRepair -Value 1 -Type DWord
$sizeKb = [int]((Get-ChildItem -LiteralPath $App -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum / 1KB)
Set-ItemProperty -Path $key -Name EstimatedSize -Value $sizeKb -Type DWord
Write-Host "  registered in Settings > Apps (version $version)"

Write-Host "ALIAS is installed. Start it from the Start menu (type 'ALIAS')." -ForegroundColor Green

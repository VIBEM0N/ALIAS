<#
  Build ALIAS.exe (launcher\AliasLauncher.cs) with the C# compiler that ships with Windows
  (.NET Framework 4, csc.exe). Embeds alias\web\alias.ico and ALIAS's version.
  Called by install.ps1 and update.ps1; safe to run any time.
#>
$ErrorActionPreference = 'Stop'
$App = Split-Path -Parent $PSScriptRoot

$csc = @(
    "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    "$env:WINDIR\Microsoft.NET\Framework\v4.0.30319\csc.exe"
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $csc) { throw "The .NET Framework 4 C# compiler (csc.exe) was not found. It is part of Windows 10/11." }

$init = Get-Content -LiteralPath (Join-Path $App 'alias\__init__.py') -Raw
if ($init -notmatch '__version__\s*=\s*"(\d+\.\d+\.\d+)"') { throw "Could not read __version__ from alias\__init__.py" }
$version = $Matches[1]

$src  = Join-Path $App 'launcher\AliasLauncher.cs'
$tmp  = Join-Path $env:TEMP ("AliasLauncher_{0}.cs" -f [guid]::NewGuid().ToString('N'))
$icon = Join-Path $App 'alias\web\alias.ico'
$out  = Join-Path $App 'ALIAS.exe'
(Get-Content -LiteralPath $src -Raw).Replace('@VERSION@', $version) | Set-Content -LiteralPath $tmp -Encoding UTF8
try {
    $output = & $csc /nologo /target:winexe /optimize+ /platform:anycpu "/out:$out" "/win32icon:$icon" `
        /reference:System.Windows.Forms.dll $tmp 2>&1
    if ($LASTEXITCODE -ne 0) { throw "csc failed:`n$($output -join "`n")" }
} finally {
    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
}
Write-Host "Built $out (version $version)" -ForegroundColor Green

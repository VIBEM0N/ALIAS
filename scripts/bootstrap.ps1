<#
  ALIAS bootstrap. Called by ALIAS.bat.

  1. Ensures a hash-verified uv.exe in tools\uv (no system Python needed).
  2. Ensures an app-private Python 3.12 (with Tkinter) in runtime\python and a .venv.
  3. Installs pinned requirements when requirements.txt changes.
  4. Verifies imports, then starts ALIAS (python -m alias launch).

  Never touches the system Python, PATH or registry. Every step is logged to
  logs\bootstrap_<timestamp>.log and failures leave the console open (ALIAS.bat).
#>
param(
    [string]$Mode = '',
    [switch]$Check,
    [switch]$StartApp # called by ALIAS.exe when setup is needed: set up, then start the windowless app
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with the progress bar on PS 5.1
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$App   = Split-Path -Parent $PSScriptRoot
$Logs  = Join-Path $App 'logs'
New-Item -ItemType Directory -Force -Path $Logs | Out-Null
$Log   = Join-Path $Logs ("bootstrap_{0}.log" -f (Get-Date -Format 'yyyyMMdd_HHmmss'))

$UvVersion = '0.13.13'
$UvSha256  = 'b656d0fee47bfac6d2656743c74131b248aaadcfa7359fa0b0c05b07d8ed576a'
$UvUrl     = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip"
$PythonVersion = '3.12'

function Write-Log([string]$Message, [string]$Color = 'Gray') {
    $line = '[{0}] {1}' -f (Get-Date -Format 'HH:mm:ss'), $Message
    Add-Content -LiteralPath $Log -Value $line -Encoding UTF8
    Write-Host $line -ForegroundColor $Color
}

function Invoke-Native([string]$Exe, [string[]]$ArgList, [string]$What) {
    Write-Log "$What"
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'   # native stderr must not become a terminating error
    try {
        & $Exe @ArgList 2>&1 | ForEach-Object {
            $text = "$_"
            Add-Content -LiteralPath $Log -Value "    $text" -Encoding UTF8
        }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $old
    }
    if ($code -ne 0) { throw "$What failed (exit code $code). See $Log" }
}

try {
    Write-Log "ALIAS bootstrap in: $App" 'Cyan'

    # --- 1. uv -------------------------------------------------------------
    $UvDir = Join-Path $App 'tools\uv'
    $Uv    = Join-Path $UvDir 'uv.exe'
    $haveUv = $false
    if (Test-Path -LiteralPath $Uv) {
        $v = (& $Uv --version) 2>$null
        $haveUv = ("$v" -match [regex]::Escape($UvVersion))
    }
    if (-not $haveUv) {
        Write-Log "Downloading uv $UvVersion (one-time)..." 'Yellow'
        $zip = Join-Path $env:TEMP ("alias_uv_{0}.zip" -f [guid]::NewGuid().ToString('N'))
        Invoke-WebRequest -Uri $UvUrl -OutFile $zip -UseBasicParsing
        $hash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($hash -ne $UvSha256) {
            Remove-Item -LiteralPath $zip -Force
            throw "uv download hash mismatch (got $hash). Not installing."
        }
        if (Test-Path -LiteralPath $UvDir) { Remove-Item -LiteralPath $UvDir -Recurse -Force }
        New-Item -ItemType Directory -Force -Path $UvDir | Out-Null
        Expand-Archive -LiteralPath $zip -DestinationPath $UvDir -Force
        Remove-Item -LiteralPath $zip -Force
        if (-not (Test-Path -LiteralPath $Uv)) { throw "uv.exe missing after extraction." }
        Write-Log "uv $UvVersion installed (hash verified)." 'Green'
    }

    # --- 2. private Python + venv ------------------------------------------
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $App 'runtime\python'
    $env:UV_CACHE_DIR          = Join-Path $App 'runtime\uv-cache'
    $env:UV_PYTHON_PREFERENCE  = 'only-managed'
    $env:UV_NO_PROGRESS        = '1'
    $Venv = Join-Path $App '.venv'
    $Py   = Join-Path $Venv 'Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $Py)) {
        Write-Log "Setting up private Python $PythonVersion (one-time download)..." 'Yellow'
        Invoke-Native $Uv @('venv', $Venv, '--python', $PythonVersion, '--seed') "Create .venv with Python $PythonVersion"
    }

    # --- 3. dependencies -----------------------------------------------------
    $Req      = Join-Path $App 'requirements.txt'
    $Stamp    = Join-Path $Venv '.alias-requirements.sha256'
    $reqHash  = (Get-FileHash -LiteralPath $Req -Algorithm SHA256).Hash
    $oldHash  = if (Test-Path -LiteralPath $Stamp) { (Get-Content -LiteralPath $Stamp -Raw).Trim() } else { '' }
    if ($reqHash -ne $oldHash) {
        Invoke-Native $Uv @('pip', 'install', '--python', $Py, '-r', $Req) 'Install ALIAS packages'
        Set-Content -LiteralPath $Stamp -Value $reqHash -Encoding ASCII
    }

    # --- 4. verify -------------------------------------------------------------
    Invoke-Native $Py @('-c', 'import sys, sqlite3, tkinter, fastapi, uvicorn, httpx, webview, pystray, PIL, qtpy, PySide6.QtWebEngineWidgets; print(sys.version)') 'Verify Python, Tkinter and packages'
    Write-Log "Environment ready." 'Green'

    if ($Check) { exit 0 }

    if ($StartApp) {
        Write-Log "Starting the ALIAS app..." 'Cyan'
        $env:PYTHONUTF8 = '1'
        Start-Process -FilePath (Join-Path $Venv 'Scripts\pythonw.exe') -ArgumentList '-m', 'alias', 'app' -WorkingDirectory $App
        exit 0
    }

    Write-Log "Starting ALIAS..." 'Cyan'
    $env:PYTHONUTF8 = '1'
    $launchArgs = @('-m', 'alias', 'launch')
    if ($Mode) { $launchArgs += @('--mode', $Mode) }
    Push-Location -LiteralPath $App
    try {
        & $Py @launchArgs
        $rc = $LASTEXITCODE
    } finally { Pop-Location }
    exit $rc
}
catch {
    Write-Log "ALIAS setup failed: $($_.Exception.Message)" 'Red'
    Write-Log "Full log: $Log" 'Red'
    if ($StartApp) { Read-Host "Press Enter to close" | Out-Null }   # ALIAS.exe's console would vanish otherwise
    exit 1
}

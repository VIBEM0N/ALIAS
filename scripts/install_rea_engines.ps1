<#
  Install ALIAS's pinned REA and download and verify its analysis engines. SPEC section 6g.

    powershell -ExecutionPolicy Bypass -File scripts\install_rea_engines.ps1 [-Rea] [-RawArm] [-Ghidra] [-Jadx]

  -Rea installs rea-agents (pinned version below) into runtime\rea with npm; Node.js must be
  installed. It never touches a global REA install. It also applies the raw-ARM patch (-RawArm).
  -RawArm (on its own: to an REA already installed) lets REA's Windows Ghidra lane open headerless
  ARM images such as GBA ROMs (--target-format raw-binary --architecture arm). Stock REA 7.0.0 on
  Windows admits raw images for 6502 only. The patch changes that one condition in 3 bundled files,
  each checked against a pinned SHA-256 before and after; REA itself never verified this lane.
  Engines: each file is downloaded into its own empty folder, its SHA-256 is checked against the
  pinned value below, and only then is it unpacked or moved into place. Nothing outside
  this ALIAS folder is touched. Java 21+ must already be installed (Ghidra 12, JADX).
#>
param([switch]$Rea, [switch]$RawArm, [switch]$Ghidra, [switch]$Jadx)

$ReaVersion = '7.0.0'            # keep in step with REA_VERSION in alias\rea.py

$ErrorActionPreference = 'Stop'
$App = Split-Path -Parent $PSScriptRoot
$Engines = Join-Path $App 'runtime\engines'
$Downloads = Join-Path $App 'runtime\downloads'

# Pins. Ghidra: the NSA's GitHub release (SHA-256 from its release notes). JADX MCP: the JAR
# that REA 7.0.0's own JADX provider docs name and pin.
$Pins = @{
    ghidra = @{
        url = 'https://github.com/NationalSecurityAgency/ghidra/releases/download/Ghidra_12.2_build/ghidra_12.2_PUBLIC_20261016.zip'
        sha256 = '2c2cd776db3c1f6a097ba418922378ac3649cadd5e844a6f5f088ae628a7be67'
        file = 'ghidra_12.2_PUBLIC_20261016.zip'
        folder = 'ghidra_12.2_PUBLIC'
    }
    jadx = @{
        url = 'https://github.com/1013503897/jadx-headless-mcp/releases/download/v0.8.0/jadx-headless-mcp-0.8.0-all.jar'
        sha256 = '4b9a01c23845c123c217840182d2b5f2c26a7ca20dec3d08810b310fc80a2372'
        file = 'jadx-headless-mcp-0.8.0-all.jar'
        folder = 'jadx'
    }
}

function Get-Verified([string]$Name) {
    $pin = $Pins[$Name]
    $dir = Join-Path $Downloads $Name
    if (Test-Path -LiteralPath $dir) { Remove-Item -LiteralPath $dir -Recurse -Force }
    New-Item -ItemType Directory -Force $dir | Out-Null
    $out = Join-Path $dir $pin.file
    Write-Host "[$Name] downloading $($pin.url)"
    & curl.exe -L --fail --silent --show-error --retry 3 -o $out $pin.url
    if ($LASTEXITCODE -ne 0) { throw "[$Name] download failed (curl exit $LASTEXITCODE)" }
    $hash = (Get-FileHash -LiteralPath $out -Algorithm SHA256).Hash.ToLower()
    if ($hash -ne $pin.sha256) {
        Remove-Item -LiteralPath $dir -Recurse -Force
        throw "[$Name] SHA-256 mismatch: got $hash, expected $($pin.sha256). The file was deleted."
    }
    Write-Host "[$Name] SHA-256 verified ($hash)"
    return $out
}

if ($Rea) {
    $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if (-not $npm) { throw "[rea] npm not found: install Node.js (22.23+, 24.22+ or 26.12+) first." }
    $prefix = Join-Path $App 'runtime\rea'
    New-Item -ItemType Directory -Force $prefix | Out-Null
    Write-Host "[rea] npm install rea-agents@$ReaVersion into $prefix"
    & $npm.Source install --prefix $prefix "rea-agents@$ReaVersion" --save-exact --no-audit --no-fund --loglevel=warn
    if ($LASTEXITCODE -ne 0) { throw "[rea] npm install failed (exit $LASTEXITCODE)" }
    $pkg = Join-Path $prefix 'node_modules\rea-agents\package.json'
    $got = (Get-Content -LiteralPath $pkg -Raw | ConvertFrom-Json).version
    if ($got -ne $ReaVersion) { throw "[rea] installed $got, expected $ReaVersion" }
    Write-Host "[rea] ready: REA $got" -ForegroundColor Green
    $RawArm = $true
}

if ($RawArm) {
    # REA 7.0.0's Windows Ghidra gate (inspectWindowsP0TargetSupport), bundled three times.
    # orig/patched: SHA-256 of the whole file before and after. Keep in step with RAW_ARM_PATCH in alias\rea.py.
    $dist = Join-Path $App 'runtime\rea\node_modules\rea-agents\dist'
    $old = 'target.format === "raw-binary" && target.architecture === "6502"'
    $new = 'target.format === "raw-binary" && (target.architecture === "6502" || target.architecture === "arm")'
    $files = @(
        @{ path = 'ghidra\GhidraProvider.js'
           orig = '479430e8e040856c439481bba1e4859b36139649c87f31df097aa9decdc4a01a'
           patched = 'be5e5f3535dd35f9a4de26a4e63522d01209b1e322db43bb6b6017c679fe76b5' },
        @{ path = 'cli-runtime\binary-Bz7oTVIk.js'
           orig = 'ea6f033abcffa97a9fe94b4ab8f09681b31def446a67eb526aa4e15779f2fc48'
           patched = 'f42467836e7258283f25b4156afb8a13c92cfbff1c0850ccb2f0a4f03a709351' },
        @{ path = 'mcp\binary-CHeQuko1.js'
           orig = '560d74d474d74afed0928bd492553b7e6517ec6c974777040141193af336c055'
           patched = 'c90a30ff4fa868103f5c297d5ea0090bbb3c087ec796308b9fa7dbd992ed5414' }
    )
    # Check all three first, so a mismatch leaves REA as it was.
    $todo = @()
    foreach ($f in $files) {
        $p = Join-Path $dist $f.path
        if (-not (Test-Path -LiteralPath $p)) { throw "[raw-arm] $($f.path) is missing: is REA $ReaVersion installed (-Rea)?" }
        $h = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLower()
        if ($h -eq $f.patched) { Write-Host "[raw-arm] $($f.path): already patched"; continue }
        if ($h -ne $f.orig) { throw "[raw-arm] $($f.path) is not the file REA $ReaVersion ships (SHA-256 $h). Nothing was changed." }
        $todo += $f
    }
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    foreach ($f in $todo) {
        $p = Join-Path $dist $f.path
        $text = [IO.File]::ReadAllText($p, $utf8)
        if (([regex]::Matches($text, [regex]::Escape($old))).Count -ne 1) { throw "[raw-arm] $($f.path): the gate was not found exactly once" }
        $tmp = "$p.alias-tmp"
        [IO.File]::WriteAllText($tmp, $text.Replace($old, $new), $utf8)
        $h = (Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash.ToLower()
        if ($h -ne $f.patched) { Remove-Item -LiteralPath $tmp -Force; throw "[raw-arm] $($f.path): patched file has SHA-256 $h, expected $($f.patched). Nothing was changed in it." }
        Move-Item -LiteralPath $tmp -Destination $p -Force
        Write-Host "[raw-arm] $($f.path): patched"
    }
    Write-Host "[raw-arm] REA's Ghidra lane admits raw ARM images on Windows (unverified by REA)" -ForegroundColor Green
}

New-Item -ItemType Directory -Force $Engines | Out-Null
if ($Ghidra) {
    $zip = Get-Verified 'ghidra'
    $target = Join-Path $Engines $Pins.ghidra.folder
    if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
    Write-Host "[ghidra] unpacking"
    Expand-Archive -LiteralPath $zip -DestinationPath $Engines -Force
    if (-not (Test-Path -LiteralPath (Join-Path $target 'support\analyzeHeadless.bat'))) { throw "[ghidra] unpacked, but support\analyzeHeadless.bat is missing" }
    Remove-Item -LiteralPath (Split-Path $zip) -Recurse -Force
    Write-Host "[ghidra] ready: $target" -ForegroundColor Green
}
if ($Jadx) {
    $jar = Get-Verified 'jadx'
    $target = Join-Path $Engines $Pins.jadx.folder
    New-Item -ItemType Directory -Force $target | Out-Null
    Move-Item -LiteralPath $jar -Destination (Join-Path $target $Pins.jadx.file) -Force
    Remove-Item -LiteralPath (Split-Path $jar) -Recurse -Force
    Write-Host "[jadx] ready: $(Join-Path $target $Pins.jadx.file)" -ForegroundColor Green
}

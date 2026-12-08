<#
  Install a pinned llama.cpp build (llama-server, CUDA) into runtime\llama.cpp, for models LM Studio
  can't place the way you want (e.g. Qwen4's engram table on the SSD). See docs\SPEC.md, "Other engines".

    powershell -ExecutionPolicy Bypass -File scripts\install_llama_cpp.ps1

  Both zips (llama.cpp and the CUDA runtime DLLs it needs) come from ggml-org's GitHub release.
  Each is downloaded into its own empty folder, its SHA-256 is checked against the pin below (the
  digest GitHub publishes for the asset), and only then unpacked. Nothing outside this folder is touched.
#>
$ErrorActionPreference = 'Stop'
$App = Split-Path -Parent $PSScriptRoot
$Target = Join-Path $App 'runtime\llama.cpp'
$Downloads = Join-Path $App 'runtime\downloads\llama.cpp'

$Build = 'b13065'                 # 2026-12-08; Qwen4 (qwen4exp) support landed in ggml-org/llama.cpp#33626
$Base = "https://github.com/ggml-org/llama.cpp/releases/download/$Build"
$Pins = @(
    @{ file = "llama-$Build-bin-win-cuda-13.5-x64.zip"; sha256 = '95f9851eecc43f8395e460d47fa7c7a74b6ed9fbcb567e06bec6d9056a80ae4b' },
    @{ file = 'cudart-llama-bin-win-cuda-13.5-x64.zip'; sha256 = 'c2bf4cc202bfbaaa7a0b75f5082457c3811326947bb216059b72839d844e9cba' }
)

if (Test-Path -LiteralPath $Downloads) { Remove-Item -LiteralPath $Downloads -Recurse -Force }
$zips = foreach ($pin in $Pins) {
    $dir = Join-Path $Downloads ([IO.Path]::GetFileNameWithoutExtension($pin.file))
    New-Item -ItemType Directory -Force $dir | Out-Null
    $out = Join-Path $dir $pin.file
    Write-Host "[llama.cpp] downloading $($pin.file)"
    & curl.exe -L --fail --silent --show-error --retry 3 -o $out "$Base/$($pin.file)"
    if ($LASTEXITCODE -ne 0) { throw "[llama.cpp] download failed (curl exit $LASTEXITCODE)" }
    $hash = (Get-FileHash -LiteralPath $out -Algorithm SHA256).Hash.ToLower()
    if ($hash -ne $pin.sha256) {
        Remove-Item -LiteralPath $Downloads -Recurse -Force
        throw "[llama.cpp] SHA-256 mismatch for $($pin.file): got $hash, expected $($pin.sha256). Deleted."
    }
    Write-Host "[llama.cpp] SHA-256 verified ($hash)"
    $out
}

if (Test-Path -LiteralPath $Target) { Remove-Item -LiteralPath $Target -Recurse -Force }
New-Item -ItemType Directory -Force $Target | Out-Null
foreach ($zip in $zips) { Expand-Archive -LiteralPath $zip -DestinationPath $Target -Force }
Remove-Item -LiteralPath $Downloads -Recurse -Force
$server = Get-ChildItem -LiteralPath $Target -Recurse -Filter 'llama-server.exe' | Select-Object -First 1
if (-not $server) { throw "[llama.cpp] unpacked, but llama-server.exe is missing" }
Set-Content -LiteralPath (Join-Path $Target 'BUILD.txt') -Value $Build -Encoding ascii
Write-Host "[llama.cpp] ready: $($server.FullName) ($Build)" -ForegroundColor Green

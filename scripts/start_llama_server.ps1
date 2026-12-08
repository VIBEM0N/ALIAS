<#
  Start llama.cpp's llama-server (installed by scripts\install_llama_cpp.ps1) as an "other engine"
  for ALIAS, with a big MoE model split across GPU, RAM and SSD.

    powershell -ExecutionPolicy Bypass -File scripts\start_llama_server.ps1 [-Model PATH] [-Context 32768]
        [-CpuMoe N] [-MoeCacheMiB N] [-Engram ssd|ram] [-NoMtp] [-NoVision] [-ReasoningBudget N]
        [-Port 8080] [-Extra '...'] [-Stop]
    powershell -ExecutionPolicy Bypass -File scripts\start_llama_server.ps1 -Presets data\engines\llamacpp_models.ini
        [-ModelsMax 1] [-Port 8080]          (router mode: many models, loaded on request; ALIAS uses this)

  Defaults are for Qwen4-35B-A3B Q4_K_M (the LM Studio download) on a 12 GB GPU:
  * Engram (per_layer_token_embd, the 14 GB n-gram table): kept off the GPU and, with -Engram ssd
    (default), read from the SSD row by row (--lazy-mode on). -Engram ram keeps it resident in RAM.
  * Experts: -CpuMoe N keeps the experts of the first N layers in RAM (default 27 of 40, tuned on an
    RTX 5070 12 GB); -CpuMoe -1 lets --fit decide. -MoeCacheMiB adds a GPU cache for those experts.
  * MTP: the model's own draft layer speeds up generation (~15%); -NoMtp turns it off.
  * Pictures: the mmproj-*.gguf next to the model is loaded on the CPU (no VRAM); -NoVision skips it.
  * Thinking: -ReasoningBudget N (default 4096) ends the model's thinking after N tokens and makes it
    answer, so a thinking loop can't use up the whole reply. -1 = no limit, 0 = no thinking.
  * Sampling: the server uses the model's own recommended settings (from the GGUF); ALIAS doesn't
    override them for this engine.
  Measured (RTX 5070 12 GB, 32 GB DDR5, 8 cores enabled): ~45 tok/s generation, ~530 tok/s prompt.
  The server listens on 127.0.0.1 only. Output goes to logs\llama_server.log.
#>
param(
    [string]$Model = '',
    [int]$Context = 32768,
    [int]$CpuMoe = 27,             # tuned on an RTX 5070 12 GB: ~10.9 GB VRAM with MTP; -1 = let --fit decide
    [switch]$NoMtp,
    [int]$MoeCacheMiB = 0,
    [ValidateSet('ssd', 'ram')][string]$Engram = 'ssd',
    [switch]$NoVision,
    [int]$ReasoningBudget = 4096,  # thinking tokens before the model must answer; -1 = no limit
    [int]$Port = 8080,
    [string]$Alias = 'qwen4-35b-a3b',
    [string]$Extra = '',           # more llama-server flags, space separated, e.g. '--spec-type draft-mtp'
    [string]$Presets = '',         # router mode: no model; load the models in this presets file on request
    [int]$ModelsMax = 1,           # router mode: models loaded at once (1 = loading one unloads the other)
    [switch]$Stop
)
$ErrorActionPreference = 'Stop'
$App = Split-Path -Parent $PSScriptRoot
$Exe = Join-Path $App 'runtime\llama.cpp\llama-server.exe'
$Log = Join-Path $App 'logs\llama_server.log'

$running = Get-Process -Name 'llama-server' -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -eq $Exe }
if ($Stop) {
    if ($running) {
        $running | Stop-Process -Force
        $running | Wait-Process -Timeout 30 -ErrorAction SilentlyContinue
        Write-Host "[llama-server] stopped"
    } else { Write-Host "[llama-server] not running" }
    return
}
if ($running) { throw "[llama-server] already running (pid $($running.Id -join ', ')). Use -Stop first." }
if (-not (Test-Path -LiteralPath $Exe)) { throw "[llama-server] not installed: run scripts\install_llama_cpp.ps1" }

if ($Presets) {
    # Router mode (alias/llama_models.py): ALIAS writes the presets file from the Models page; every
    # model's own options live there, so nothing model-specific goes on this command line (the
    # router passes its own arguments to every model and they would override the presets).
    if (-not (Test-Path -LiteralPath $Presets)) { throw "[llama-server] presets file not found: $Presets" }
    $args_ = @('--models-preset', $Presets, '--models-max', $ModelsMax, '--host', '127.0.0.1', '--port', $Port)
    $Alias = 'router'
} else {
if (-not $Model) {
    $lmDir = (Get-Content -LiteralPath "$env:USERPROFILE\.lmstudio\settings.json" -Raw | ConvertFrom-Json).downloadsFolder
    $Model = Join-Path $lmDir 'lmstudio-community\Qwen4-35B-A3B-GGUF\Qwen4-35B-A3B-Q4_K_M.gguf'
}
if (-not (Test-Path -LiteralPath $Model)) { throw "[llama-server] model not found: $Model" }

$args_ = @('-m', $Model, '--alias', $Alias, '--host', '127.0.0.1', '--port', $Port,
           '-c', $Context, '-fa', 'on', '--parallel', '1', '--jinja',
           '-ot', 'per_layer_token_embd=CPU')
if ($Engram -eq 'ssd') { $args_ += @('--load-mode', 'mmap', '--lazy-mode', 'on') }
else { $args_ += @('--lazy-mode', 'off') }
if ($CpuMoe -ge 0) { $args_ += @('-ngl', '999', '--n-cpu-moe', $CpuMoe, '--fit', 'off') }
if (-not $NoMtp) { $args_ += @('--spec-type', 'draft-mtp') }    # the model's own MTP layer drafts tokens
if ($MoeCacheMiB -gt 0) { $args_ += @('--moe-cache-mib', $MoeCacheMiB) }
$mmproj = Get-ChildItem -LiteralPath (Split-Path $Model) -Filter 'mmproj-*.gguf' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($NoVision -or -not $mmproj) { $args_ += '--no-mmproj' }
else { $args_ += @('--mmproj', $mmproj.FullName, '--no-mmproj-offload') }   # image reader on the CPU: no VRAM
if ($ReasoningBudget -ge 0) {
    # A thinking loop (seen with Qwen4) otherwise runs until the reply's token limit, with no answer.
    $args_ += @('--reasoning-budget', $ReasoningBudget,
                '--reasoning-budget-message', 'I have thought about this enough, so I will answer now.')
}
$args_ += @($Extra -split '\s+' | Where-Object { $_ })
}

New-Item -ItemType Directory -Force (Split-Path $Log) | Out-Null
$quoted = $args_ | ForEach-Object { if ("$_" -match '\s') { '"' + $_ + '"' } else { "$_" } }
Set-Content -LiteralPath $Log -Value ("# " + (Get-Date -Format s) + " llama-server " + ($quoted -join ' ')) -Encoding utf8
$p = Start-Process -FilePath $Exe -ArgumentList $quoted -WindowStyle Hidden -PassThru `
        -RedirectStandardError "$Log.err" -RedirectStandardOutput "$Log.out"
Write-Host "[llama-server] started (pid $($p.Id)) on http://127.0.0.1:$Port/v1, model '$Alias'. Log: $Log.err"

$deadline = (Get-Date).AddMinutes(10)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 3
    if ($p.HasExited) {
        $p.WaitForExit()
        $tail = (Get-Content -LiteralPath "$Log.err" -Tail 5 -ErrorAction SilentlyContinue) -join "`n"
        throw "[llama-server] exited with code $($p.ExitCode); see $Log.err`n$tail"
    }
    try {
        $h = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 3
        if ($h.status -eq 'ok') { Write-Host "[llama-server] ready" -ForegroundColor Green; return }
    } catch { }
}
throw "[llama-server] not ready after 10 minutes; see $Log.err"

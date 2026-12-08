<#
.SYNOPSIS
Makes a clean copy of ALIAS to share (GitHub or a zip): the code only, none of your data.

.DESCRIPTION
The copy is made from the last commit (git archive), so it holds only files under version control:
never data\ (chats, projects, notes, settings), logs\, .venv\, runtime\, tools\ or the git history,
whose commits carry your name and email. Your personal development notes (docs\SPEC.md and
docs\MODEL_WISHLIST.md) are left out too, and README links to them are removed.

Then every text file is checked for your git email, your Windows user folder and this folder's own
path. If any of them turns up, nothing is zipped and the hits are listed.

Uncommitted changes are not included: commit first.

.PARAMETER Out
Where the folder and zip go. Default: dist\ in this folder (git ignores it).

.PARAMETER Also
More text that must not appear in the copy (e.g. your real name).

.PARAMETER Repo
A folder holding the public git repo (its own history, its own identity). After a clean export the
folder is made to match the copy exactly, keeping its .git; then review and commit there.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File scripts\export_clean.ps1

.EXAMPLE
powershell -ExecutionPolicy Bypass -File scripts\export_clean.ps1 -Repo "..\ALIAS_Public"
#>
param(
    [string]$Out = "",
    [string[]]$Also = @(),
    [string]$Repo = ""
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $Out) { $Out = Join-Path $root 'dist' }
$git = (Get-Command git -ErrorAction SilentlyContinue).Source
if (-not $git) { $git = 'C:\Program Files\Git\cmd\git.exe' }
if (-not (Test-Path $git)) { throw "Git wasn't found. It's needed to export the committed files." }

# Files that hold the owner's own notes, not the app.
$Personal = @('docs/SPEC.md', 'docs/MODEL_WISHLIST.md')

$version = (Select-String -Path (Join-Path $root 'alias\__init__.py') -Pattern '__version__\s*=\s*"([^"]+)"').Matches[0].Groups[1].Value
$name = "ALIAS-$version"
$stage = Join-Path $Out $name
$zip = Join-Path $Out "$name.zip"

$dirty = & $git -C $root status --porcelain --untracked-files=no
if ($dirty) { Write-Warning "Uncommitted changes are NOT in the export (it is made from the last commit):`n$($dirty -join "`n")" }

New-Item -ItemType Directory -Force $Out | Out-Null
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
if (Test-Path $zip) { Remove-Item -Force $zip }
$tmp = Join-Path $Out "_archive.zip"
& $git -C $root archive --format=zip -o $tmp HEAD
if ($LASTEXITCODE -ne 0) { throw "git archive failed." }
Expand-Archive -Path $tmp -DestinationPath $stage
Remove-Item -Force $tmp

foreach ($p in $Personal) {
    $f = Join-Path $stage $p
    if (Test-Path $f) { Remove-Item -Force $f; Write-Host "left out: $p" }
}

# README: drop links to the notes that were left out.
$readme = Join-Path $stage 'README.md'
$text = [IO.File]::ReadAllText($readme)
$text = $text -replace ' The full spec and roadmap are in \[docs/SPEC\.md\]\(docs/SPEC\.md\)\.', ''
$text = $text -replace '(?m)^\| `docs/SPEC\.md` \|.*\r?\n', ''
$text = $text -replace ' \(see `docs/SPEC\.md`[^)]*\)', ''
[IO.File]::WriteAllText($readme, $text, (New-Object Text.UTF8Encoding $false))

# Leak check: the git email, the Windows user folder, this folder's location, and anything in -Also.
$needles = New-Object System.Collections.Generic.List[string]
$email = (& $git -C $root config user.email) 2>$null
if ($email) { $needles.Add($email.Trim()) }
$needles.Add($env:USERPROFILE + '\')
$needles.Add($env:USERPROFILE.Replace('\', '/') + '/')
$needles.Add((Split-Path -Parent $root))
foreach ($a in $Also) { if ($a) { $needles.Add($a) } }
$textExt = '.py', '.js', '.html', '.css', '.md', '.json', '.ps1', '.bat', '.cs', '.txt', '.in', '.ini', '.toml', '.yml', '.yaml', '.gitignore'
$hits = @()
Get-ChildItem -Path $stage -Recurse -File | Where-Object { $textExt -contains $_.Extension -or $_.Name -eq '.gitignore' } | ForEach-Object {
    $content = [IO.File]::ReadAllText($_.FullName)
    foreach ($n in $needles) {
        if ($content.IndexOf($n, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
            $hits += "$($_.FullName.Substring($stage.Length + 1)): contains '$n'"
        }
    }
}
if ($hits) {
    Write-Host "Personal text found; nothing was zipped:" -ForegroundColor Red
    $hits | ForEach-Object { Write-Host "  $_" }
    exit 1
}

Compress-Archive -Path $stage -DestinationPath $zip
$files = (Get-ChildItem -Path $stage -Recurse -File).Count
$size = [Math]::Round((Get-Item $zip).Length / 1KB)
Write-Host "Clean copy: $stage ($files files)"
Write-Host "Zip:        $zip ($size KB)"
Write-Host "Checked for: your git email, your user folder, this folder's path$(if ($Also) { ', and -Also' })."

if ($Repo) {
    if (-not [IO.Path]::IsPathRooted($Repo)) { $Repo = Join-Path $root $Repo }
    New-Item -ItemType Directory -Force $Repo | Out-Null
    $Repo = (Resolve-Path $Repo).Path
    # Mirror the clean copy into the repo folder; .git is excluded, so it is neither copied nor removed.
    robocopy $stage $Repo /MIR /XD .git /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "Copying into $Repo failed (robocopy code $LASTEXITCODE)." }
    $global:LASTEXITCODE = 0
    Write-Host "Repo:       $Repo (updated; review with git status, then commit there)"
}

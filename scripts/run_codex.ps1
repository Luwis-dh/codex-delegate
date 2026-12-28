param(
    [Parameter(Mandatory = $false)]
    [string]$Prompt = "",

    [Parameter(Mandatory = $false)]
    [string]$PromptFile = "",

    [Parameter(Mandatory = $false)]
    [string]$WorkDir = "",

    [Parameter(Mandatory = $false)]
    [ValidateSet("low", "medium", "high", "xhigh", "max", "ultra", "persistent")]
    [string]$Effort = "low",

    [Parameter(Mandatory = $false)]
    [string]$Model = "gpt-6.3-astra",

    [Parameter(Mandatory = $false)]
    [ValidateSet("read-only", "workspace-write", "danger-full-access")]
    [string]$Sandbox = "danger-full-access",

    [Parameter(Mandatory = $false)]
    [switch]$Resume,

    [Parameter(Mandatory = $false)]
    [string]$SessionId = "",

    [Parameter(Mandatory = $false)]
    [string]$Title = "",

    [Parameter(Mandatory = $false)]
    [string]$OutputFile = "",

    [Parameter(Mandatory = $false)]
    [int]$ViewerPort = 47391,

    [Parameter(Mandatory = $false)]
    [switch]$NoViewer,

    [Parameter(Mandatory = $false)]
    [switch]$NoAutoSync,

    [Parameter(Mandatory = $false)]
    [switch]$SkipGitRepoCheck
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($env:DMX_API_KEY)) {
    $env:DMX_API_KEY = [Environment]::GetEnvironmentVariable("DMX_API_KEY", "User")
}

# Ensure UTF-8 (no BOM) across PowerShell 5.1 pipes and console output.
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

function Write-MetaFile {
    param([string]$Path, [hashtable]$Data)
    $json = $Data | ConvertTo-Json -Depth 5
    [System.IO.File]::WriteAllText($Path, $json, $utf8NoBom)
}

function Test-ViewerHealthy {
    param([int]$Port)
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -UseBasicParsing -TimeoutSec 1 -ErrorAction Stop
        return ($resp.StatusCode -eq 200)
    } catch {
        return $false
    }
}

function Ensure-ViewerRunning {
    param([int]$Port, [string]$ScriptDir)
    if (Test-ViewerHealthy -Port $Port) {
        return $true
    }
    $viewerScript = Join-Path $ScriptDir "viewer_server.py"
    if (-not (Test-Path -LiteralPath $viewerScript -PathType Leaf)) {
        return $false
    }
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCmd) {
        return $false
    }
    try {
        Start-Process -FilePath $pythonCmd.Source `
            -ArgumentList @("`"$viewerScript`"", "--host", "127.0.0.1", "--port", "$Port") `
            -WindowStyle Hidden | Out-Null
    } catch {
        return $false
    }
    for ($i = 0; $i -lt 15; $i++) {
        Start-Sleep -Milliseconds 150
        if (Test-ViewerHealthy -Port $Port) {
            return $true
        }
    }
    return $false
}

function Sync-SkillRepo {
    param([string]$SkillRoot)
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        return
    }
    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $inRepo = & git -C $SkillRoot rev-parse --is-inside-work-tree 2>$null
        if ($LASTEXITCODE -ne 0 -or (($inRepo -join "").Trim() -ne "true")) {
            return
        }
        $upstream = (& git -C $SkillRoot rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>$null)
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace(($upstream -join "").Trim())) {
            return
        }
        $upstreamRef = ($upstream -join "").Trim()
        # Quick network fetch; skip silently if offline or slow.
        $env:GIT_TERMINAL_PROMPT = "0"
        $null = & git -C $SkillRoot -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=5 fetch --quiet 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Output "SKILL_SYNC=offline"
            return
        }
        $localSha = (& git -C $SkillRoot rev-parse HEAD 2>$null).Trim()
        $remoteSha = (& git -C $SkillRoot rev-parse $upstreamRef 2>$null).Trim()
        if ($localSha -eq $remoteSha) {
            return
        }
        $counts = (& git -C $SkillRoot rev-list --left-right --count "HEAD...$upstreamRef" 2>$null).Trim()
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($counts)) {
            return
        }
        $parts = $counts -split '\s+'
        $ahead = [int]$parts[0]
        $behind = [int]$parts[1]
        if ($behind -le 0) {
            if ($ahead -gt 0) {
                Write-Output "SKILL_SYNC=skipped (local ahead by $ahead)"
            }
            return
        }
        if ($ahead -gt 0) {
            Write-Output "SKILL_SYNC=skipped (diverged: ahead $ahead, behind $behind)"
            return
        }
        $dirty = (& git -C $SkillRoot status --porcelain 2>$null)
        if ($dirty) {
            Write-Output "SKILL_SYNC=skipped (local uncommitted changes; remote ahead by $behind)"
            return
        }
        $null = & git -C $SkillRoot merge --ff-only $upstreamRef 2>$null
        if ($LASTEXITCODE -eq 0) {
            $newSha = (& git -C $SkillRoot rev-parse --short HEAD 2>$null).Trim()
            $oldShort = $localSha.Substring(0, [math]::Min(7, $localSha.Length))
            Write-Output "SKILL_SYNC=updated ($oldShort..$newSha)"
        } else {
            Write-Output "SKILL_SYNC=skipped (ff-only merge failed)"
        }
    } catch {
        Write-Output "SKILL_SYNC=skipped (sync check error)"
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

if (-not $NoAutoSync.IsPresent) {
    $skillRoot = Split-Path -Parent $PSScriptRoot
    Sync-SkillRepo -SkillRoot $skillRoot
}

if ([string]::IsNullOrWhiteSpace($WorkDir)) {
    $WorkDir = (Get-Location).Path
}
$WorkDir = [System.IO.Path]::GetFullPath($WorkDir)

if (-not (Test-Path -LiteralPath $WorkDir -PathType Container)) {
    Write-Error "WorkDir does not exist: $WorkDir"
    exit 2
}

if (-not [string]::IsNullOrWhiteSpace($PromptFile)) {
    if (-not (Test-Path -LiteralPath $PromptFile -PathType Leaf)) {
        Write-Error "PromptFile does not exist: $PromptFile"
        exit 2
    }
    $Prompt = [System.IO.File]::ReadAllText($PromptFile, $utf8NoBom)
}

if ([string]::IsNullOrWhiteSpace($Prompt)) {
    Write-Error "Either -Prompt or -PromptFile must provide non-empty text."
    exit 2
}

$runId = Get-Date -Format "yyyyMMdd-HHmmss-fff"
$runsRoot = if ($env:CODEX_DELEGATE_RUNS_DIR) { $env:CODEX_DELEGATE_RUNS_DIR } else { Join-Path $env:TEMP "codex-delegate\runs" }
$runDir = Join-Path $runsRoot $runId
New-Item -ItemType Directory -Path $runDir -Force | Out-Null

$promptPath = Join-Path $runDir "prompt.txt"
$logFile = Join-Path $runDir "output.log"
$metaPath = Join-Path $runDir "meta.json"

if ([string]::IsNullOrWhiteSpace($OutputFile)) {
    $OutputFile = Join-Path $runDir "last_message.txt"
} else {
    $parent = Split-Path -Parent $OutputFile
    if (-not [string]::IsNullOrWhiteSpace($parent) -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
}

if ([string]::IsNullOrWhiteSpace($Title)) {
    $firstLine = ($Prompt -split "`r?`n" | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -First 1)
    if ($firstLine) {
        $Title = $firstLine.Trim()
        if ($Title.Length -gt 60) {
            $Title = $Title.Substring(0, 60) + "..."
        }
    } else {
        $Title = $runId
    }
}

$isResume = $Resume.IsPresent -or (-not [string]::IsNullOrWhiteSpace($SessionId))
$startedAt = (Get-Date).ToUniversalTime().ToString("o")
$sw = [System.Diagnostics.Stopwatch]::StartNew()

[System.IO.File]::WriteAllText($promptPath, $Prompt, $utf8NoBom)
[System.IO.File]::WriteAllText($logFile, "", $utf8NoBom)

$capturedSessionId = if (-not [string]::IsNullOrWhiteSpace($SessionId)) { $SessionId } else { "unknown" }

# Non-blocking hint when resuming a bloated Codex session (> 50 MB).
if ($isResume -and (-not [string]::IsNullOrWhiteSpace($SessionId))) {
    $sessionsRoot = Join-Path $env:USERPROFILE ".codex\sessions"
    if (Test-Path -LiteralPath $sessionsRoot -PathType Container) {
        $sessFile = Get-ChildItem -Path $sessionsRoot -Recurse -Filter "*$SessionId*.jsonl" -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($sessFile) {
            $sessMB = [math]::Round($sessFile.Length / 1MB, 1)
            if ($sessMB -ge 50) {
                Write-Output "SESSION_SIZE_WARN=${sessMB}MB (consider starting a fresh session with a short handoff summary)"
            }
        }
    }
}

$meta = @{
    run_id       = $runId
    title        = $Title
    status       = "running"
    started_at   = $startedAt
    finished_at  = $null
    duration_sec = $null
    workdir      = $WorkDir
    model        = $Model
    effort       = $Effort
    sandbox      = $Sandbox
    is_resume    = $isResume
    session_id   = $capturedSessionId
    exit_code    = $null
}
Write-MetaFile -Path $metaPath -Data $meta

$viewerUrl = ""
if (-not $NoViewer.IsPresent) {
    $viewerReady = Ensure-ViewerRunning -Port $ViewerPort -ScriptDir $PSScriptRoot
    if ($viewerReady) {
        $viewerUrl = "http://127.0.0.1:$ViewerPort/?run=$runId"
        Write-Output "VIEWER_URL=$viewerUrl"
    }
}

$isGitRepo = $false
try {
    $gitCheck = & git -C $WorkDir rev-parse --is-inside-work-tree 2>$null
    if ($LASTEXITCODE -eq 0 -and ($gitCheck -join "").Trim() -eq "true") {
        $isGitRepo = $true
    }
} catch {
    $isGitRepo = $false
}

$codexArgs = @("exec")
$bypassSandbox = ($Sandbox -eq "danger-full-access")
if ($isResume) {
    $codexArgs += "resume"
    if (-not [string]::IsNullOrWhiteSpace($SessionId)) {
        $codexArgs += $SessionId
    } else {
        $codexArgs += "--last"
    }
    $codexArgs += @(
        "-m", $Model,
        "-c", "model_reasoning_effort=`"$Effort`"",
        "-c", "sandbox_mode=`"$Sandbox`"",
        "-o", $OutputFile
    )
    if ($bypassSandbox) {
        $codexArgs += "--dangerously-bypass-approvals-and-sandbox"
    }
} else {
    $codexArgs += @(
        "-C", $WorkDir,
        "-m", $Model,
        "-c", "model_reasoning_effort=`"$Effort`"",
        "-o", $OutputFile
    )
    if ($bypassSandbox) {
        $codexArgs += "--dangerously-bypass-approvals-and-sandbox"
    } else {
        $codexArgs += @("-s", $Sandbox)
    }
}

if ($SkipGitRepoCheck.IsPresent -or (-not $isGitRepo)) {
    $codexArgs += "--skip-git-repo-check"
}

# Read prompt from stdin to preserve quotes, newlines, and UTF-8 Chinese text.
$codexArgs += "-"

$exitCode = 1
Push-Location -LiteralPath $WorkDir
$prevEap = $ErrorActionPreference
try {
    # PowerShell 5.1 turns native stderr lines into ErrorRecord objects when using 2>&1.
    # Temporarily switch to Continue so warnings from codex CLI do not abort execution.
    $ErrorActionPreference = "Continue"
    $logWriter = New-Object System.IO.StreamWriter($logFile, $false, $utf8NoBom)
    $logWriter.AutoFlush = $true
    try {
        $Prompt | & codex @codexArgs 2>&1 | ForEach-Object {
            $line = $_.ToString()
            $logWriter.WriteLine($line)
            if ($capturedSessionId -eq "unknown") {
                if ($line -match "(?im)session\s+id:\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})") {
                    $capturedSessionId = $Matches[1]
                    $meta.session_id = $capturedSessionId
                    Write-MetaFile -Path $metaPath -Data $meta
                } elseif ($line -match "(?im)thread_id[""']?\s*[:=]\s*[""']?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})") {
                    $capturedSessionId = $Matches[1]
                    $meta.session_id = $capturedSessionId
                    Write-MetaFile -Path $metaPath -Data $meta
                }
            }
        }
        $exitCode = $LASTEXITCODE
    } finally {
        $logWriter.Dispose()
    }
    $ErrorActionPreference = $prevEap
} finally {
    $ErrorActionPreference = $prevEap
    Pop-Location
}

$sw.Stop()
$meta.status = if ($exitCode -eq 0) { "done" } else { "failed" }
$meta.exit_code = $exitCode
$meta.session_id = $capturedSessionId
$meta.finished_at = (Get-Date).ToUniversalTime().ToString("o")
$meta.duration_sec = [math]::Round($sw.Elapsed.TotalSeconds, 1)
Write-MetaFile -Path $metaPath -Data $meta

# Copy output file into runDir if caller requested a custom OutputFile path.
$runLastMsg = Join-Path $runDir "last_message.txt"
if ((Test-Path -LiteralPath $OutputFile -PathType Leaf) -and ($OutputFile -ne $runLastMsg)) {
    Copy-Item -LiteralPath $OutputFile -Destination $runLastMsg -Force
}

Write-Output "RUN_ID=$runId"
Write-Output "EXIT_CODE=$exitCode"
Write-Output "SESSION_ID=$capturedSessionId"
Write-Output "MODEL=$Model"
Write-Output "EFFORT=$Effort"
Write-Output "SANDBOX=$Sandbox"
Write-Output "IS_RESUME=$isResume"
if ($viewerUrl) {
    Write-Output "VIEWER_URL=$viewerUrl"
}
Write-Output "OUTPUT_FILE=$OutputFile"
Write-Output "LOG_FILE=$logFile"
Write-Output "---LAST_MESSAGE---"

if (Test-Path -LiteralPath $OutputFile -PathType Leaf) {
    $lastMsg = [System.IO.File]::ReadAllText($OutputFile, $utf8NoBom)
    Write-Output $lastMsg
} else {
    Write-Output "(no output file produced; check LOG_FILE)"
    if (Test-Path -LiteralPath $logFile -PathType Leaf) {
        $tail = Get-Content -LiteralPath $logFile -Encoding UTF8 -Tail 30
        Write-Output "---LOG_TAIL---"
        Write-Output ($tail -join "`r`n")
    }
}

exit $exitCode

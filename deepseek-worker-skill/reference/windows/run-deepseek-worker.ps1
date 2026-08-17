param(
  [string]$DisplayTask,
  [Parameter(Mandatory = $true, ValueFromRemainingArguments = $true)]
  [string[]]$Task
)

$ErrorActionPreference = 'Stop'

# Safe CLI discovery: newest codex.exe under %LOCALAPPDATA%\OpenAI\Codex\bin
# (identical to the installed runner; never depends on PATH or aliases).
# DEEPSEEK_WORKER_CLI is a test-only override: when set to an existing
# executable it is used verbatim instead of the discovery logic.
$cliOverride = [Environment]::GetEnvironmentVariable('DEEPSEEK_WORKER_CLI')
if (-not [string]::IsNullOrWhiteSpace($cliOverride)) {
  $cli = $cliOverride
  if (-not (Test-Path -LiteralPath $cli -PathType Leaf)) {
    throw "DEEPSEEK_WORKER_CLI points to a missing file: $cli"
  }
}
else {
  $binRoot = Join-Path $env:LOCALAPPDATA 'OpenAI\Codex\bin'
  $cli = Get-ChildItem -LiteralPath $binRoot -Directory -ErrorAction Stop |
    ForEach-Object { Join-Path $_.FullName 'codex.exe' } |
    Where-Object { Test-Path -LiteralPath $_ } |
    ForEach-Object { Get-Item -LiteralPath $_ } |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1 -ExpandProperty FullName

  if ([string]::IsNullOrWhiteSpace($cli)) {
    throw "No usable Codex CLI was found under $binRoot."
  }
}

# WindowsApps-PowerShell PATH fix: strip the broken Microsoft.PowerShell_*
# and Microsoft\WindowsApps entries before launching (identical to the
# installed runner); restore the original PATH afterwards.
$originalPath = $env:Path
$env:Path = ($env:Path -split ';' | Where-Object {
  $_ -and
  $_ -notmatch '\\WindowsApps\\Microsoft\.PowerShell_' -and
  $_ -notmatch '\\Microsoft\\WindowsApps\\?$'
}) -join ';'

$eventUrl = 'http://127.0.0.1:4174/api/events'
$acquireUrl = 'http://127.0.0.1:4174/api/slots/acquire'
$releaseUrl = 'http://127.0.0.1:4174/api/slots/release'
$dataOverride = [Environment]::GetEnvironmentVariable('DEEPSEEK_WORKER_MONITOR_DATA')
if (-not [string]::IsNullOrWhiteSpace($dataOverride)) {
  $dataRoot = $dataOverride
}
else {
  $dataRoot = Join-Path $env:LOCALAPPDATA 'DeepSeekWorkerMonitor'
}
$pendingDir = Join-Path $dataRoot 'pending'

function Write-WorkerEvent {
  param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('start', 'end')]
    [string]$Type,
    [Parameter(Mandatory = $true)]
    [string]$RunId,
    [Parameter(Mandatory = $true)]
    [hashtable]$Fields
  )

  $event = @{ type = $Type; run_id = $RunId }
  foreach ($key in $Fields.Keys) {
    $event[$key] = $Fields[$key]
  }
  $json = $event | ConvertTo-Json -Compress

  # Event delivery is strictly best-effort: prefer the local monitor, fall
  # back to a durable pending file, and never block the worker launch if
  # either path fails. Nothing is printed here: no keys, no bodies.
  try {
    $delivered = $false
    try {
      $body = [System.Text.Encoding]::UTF8.GetBytes($json)
      $response = Invoke-RestMethod -Method Post -Uri $eventUrl `
        -ContentType 'application/json; charset=utf-8' -Body $body -TimeoutSec 3
      if ($response -and ($response.ok -eq $true)) {
        $delivered = $true
      }
    }
    catch {
      $delivered = $false
    }

    if (-not $delivered) {
      New-Item -ItemType Directory -Path $pendingDir -Force | Out-Null
      $stamp = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
      $path = Join-Path $pendingDir ('event-{0}-{1}-{2}.json' -f $Type, $RunId, $stamp)
      [System.IO.File]::WriteAllText(
        $path,
        $json,
        [System.Text.UTF8Encoding]::new($false)
      )
    }
  }
  catch {
    # Never propagate event-persistence errors into the worker launch.
  }
}

function Invoke-LocalMonitorPost {
  param(
    [Parameter(Mandatory = $true)]
    [string]$Uri,
    [Parameter(Mandatory = $true)]
    [hashtable]$Payload
  )

  try {
    $json = $Payload | ConvertTo-Json -Compress
    $body = [System.Text.Encoding]::UTF8.GetBytes($json)
    return Invoke-RestMethod -Method Post -Uri $Uri `
      -ContentType 'application/json; charset=utf-8' -Body $body -TimeoutSec 3
  }
  catch {
    return $null
  }
}

function Acquire-WorkerSlot {
  param(
    [Parameter(Mandatory = $true)]
    [hashtable]$Payload
  )

  # The monitor owns the three global slots and per-project queue. If it is
  # unavailable, fall back to event files instead of blocking a real task.
  # This is explicitly un-managed execution, not a claim that a slot exists.
  $response = Invoke-LocalMonitorPost -Uri $acquireUrl -Payload $Payload
  if ($null -eq $response) {
    return $false
  }
  while ($response.granted -ne $true) {
    Start-Sleep -Seconds 2
    $response = Invoke-LocalMonitorPost -Uri $acquireUrl -Payload $Payload
    if ($null -eq $response) {
      return $false
    }
  }
  return $true
}

$runId = [guid]::NewGuid().ToString('N')
$brief = [string]::Join(' ', $Task)
$threadId = $env:CODEX_THREAD_ID
$projectPath = (Get-Location).Path
if ([string]::IsNullOrWhiteSpace($DisplayTask)) {
  $DisplayTask = '执行 DeepSeek Worker 任务'
}
$DisplayTask = $DisplayTask.Trim()
if ($DisplayTask.Length -gt 300) {
  $DisplayTask = $DisplayTask.Substring(0, 300)
}

$slotManaged = Acquire-WorkerSlot -Payload @{
  run_id       = $runId
  project_path = $projectPath
  thread_id    = $threadId
  display_task = $DisplayTask
  pid          = $PID
}

$startFields = @{
  started_at  = [DateTime]::UtcNow.ToString('o')
  model       = 'deepseek-v4-flash'
  reasoning   = 'max'
  task_summary = $brief
  display_task = $DisplayTask
  project_path = $projectPath
}
if (-not [string]::IsNullOrWhiteSpace($threadId)) {
  $startFields.thread_id = $threadId
}
Write-WorkerEvent -Type 'start' -RunId $runId -Fields $startFields

$workerExitCode = 0
try {
  # Keep deepseek-v4-flash + reasoning max via the existing isolated profile
  # (-p deepseek); do not add extra flags that could change model behavior.
  & $cli exec -p deepseek --sandbox workspace-write --skip-git-repo-check --color never $brief
  if ($null -eq $LASTEXITCODE) {
    $workerExitCode = 1
  }
  else {
    $workerExitCode = [int]$LASTEXITCODE
  }
}
catch {
  $workerExitCode = 2
}
finally {
  $endFields = @{
    ended_at    = [DateTime]::UtcNow.ToString('o')
    exit_status = if ($workerExitCode -eq 0) { 'success' } else { 'failure' }
    exit_code   = [int]$workerExitCode
  }
  Write-WorkerEvent -Type 'end' -RunId $runId -Fields $endFields
  if ($slotManaged) {
    [void](Invoke-LocalMonitorPost -Uri $releaseUrl -Payload @{ run_id = $runId })
  }
  $env:Path = $originalPath
}

exit $workerExitCode

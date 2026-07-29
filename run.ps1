<#
  run.ps1 - start the hwsched dashboard end-to-end (backend + frontend) with real Modal data.

  Native Windows launcher (no Git Bash needed). It ensures the backend venv + deps and the
  frontend node_modules exist, frees ports 8787 (API) and 5173 (web), starts both servers,
  waits until healthy, prints the URLs (and live/sample mode), and stops everything on Ctrl+C.

  Run it from a PowerShell prompt in the repo root:
      .\run.ps1              # start backend + frontend
      .\run.ps1 -Sample      # force the built-in SAMPLE dataset (no Modal calls)
      .\run.ps1 -Test        # run backend tests + frontend typecheck, then exit
      .\run.ps1 -Stop        # just stop anything on the two ports, then exit

  If PowerShell blocks the script ("running scripts is disabled"), launch it like this instead:
      powershell -ExecutionPolicy Bypass -File .\run.ps1
#>
param(
  [switch]$Sample,
  [switch]$Test,
  [switch]$Stop
)

$ErrorActionPreference = "Stop"
$ScriptDir = $PSScriptRoot
$Dash      = Join-Path $ScriptDir "dashboard"
$Backend   = Join-Path $Dash "backend"
$VenvPy    = Join-Path $Backend ".venv\Scripts\python.exe"
$LogDir    = Join-Path $ScriptDir ".run-logs"

$BindHost    = if ($env:HWSCHED_DASH_HOST) { $env:HWSCHED_DASH_HOST } else { "127.0.0.1" }
$BackendPort = if ($env:HWSCHED_DASH_PORT) { [int]$env:HWSCHED_DASH_PORT } else { 8787 }
$FrontendPort = 5173

function Say($m)  { Write-Host "==> $m" -ForegroundColor Cyan }
function OK($m)   { Write-Host "    $m" -ForegroundColor Green }
function Warn($m) { Write-Host "    $m" -ForegroundColor Yellow }
function Die($m)  { Write-Host "ERROR: $m" -ForegroundColor Red; exit 1 }

function Stop-Port($port) {
  $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
  if ($conns) {
    $conns.OwningProcess | Select-Object -Unique | ForEach-Object {
      try { Stop-Process -Id $_ -Force -ErrorAction Stop } catch {}
    }
  }
}

function Wait-Http($url, $timeoutSec) {
  $deadline = (Get-Date).AddSeconds($timeoutSec)
  while ((Get-Date) -lt $deadline) {
    try { Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3 | Out-Null; return $true }
    catch { Start-Sleep -Milliseconds 500 }
  }
  return $false
}

# --- -Stop: just free the ports and exit -------------------------------------
if ($Stop) {
  Say "Stopping anything on ports $BackendPort and $FrontendPort"
  Stop-Port $BackendPort; Stop-Port $FrontendPort
  OK "Ports cleared."
  exit 0
}

if ($Sample) { $env:HWSCHED_DASH_SAMPLE = "1" }

# --- 1. backend venv + deps --------------------------------------------------
Say "Checking backend Python environment"
if (-not (Test-Path $VenvPy)) {
  Warn "Creating venv at dashboard\backend\.venv ..."
  python -m venv (Join-Path $Backend ".venv")
  if (-not (Test-Path $VenvPy)) { Die "could not create venv (is Python 3.11+ on PATH?)" }
}
& $VenvPy -c "import fastapi, uvicorn, modal, pydantic" 2>$null
if ($LASTEXITCODE -ne 0) {
  Warn "Installing backend dependencies (fastapi, uvicorn, modal, ...) ..."
  & $VenvPy -m pip install -q -r (Join-Path $Backend "requirements.txt")
  if ($LASTEXITCODE -ne 0) { Die "pip install failed" }
}
OK "Backend env ready."

# --- 2. frontend deps --------------------------------------------------------
Say "Checking frontend dependencies"
# Call the local vite/tsc binaries directly - invoking `npm` through PowerShell mangles args.
$ViteCmd = Join-Path $Dash "node_modules\.bin\vite.cmd"
$TscCmd  = Join-Path $Dash "node_modules\.bin\tsc.cmd"
if (-not (Test-Path (Join-Path $Dash "node_modules"))) {
  Warn "Installing frontend dependencies (npm install) ..."
  Push-Location $Dash; cmd /c "npm install"; $rc = $LASTEXITCODE; Pop-Location
  if ($rc -ne 0) { Die "npm install failed (is Node.js installed? https://nodejs.org)" }
}
if (-not (Test-Path $ViteCmd)) { Die "vite not found in node_modules - run 'npm install' in the dashboard folder." }
OK "Frontend deps ready."

# --- accounts.json check -----------------------------------------------------
$accountsJson = Join-Path $Backend "accounts.json"
if ($env:HWSCHED_DASH_SAMPLE) {
  Warn "SAMPLE mode forced (-Sample): the dashboard will NOT call Modal."
} elseif (-not (Test-Path $accountsJson)) {
  Warn "dashboard\backend\accounts.json not found -> the dashboard will show SAMPLE data."
  Warn "For real data: copy accounts.example.json to accounts.json and add token_id / token_secret."
} else {
  $n = (Select-String -Path $accountsJson -Pattern '"token_id"' -AllMatches | Measure-Object).Count
  OK "accounts.json found ($n live Modal account(s) configured)."
}

# --- -Test: tests + typecheck, then exit -------------------------------------
if ($Test) {
  Say "Running backend tests"
  & $VenvPy -m pytest (Join-Path $Backend "tests") -q
  if ($LASTEXITCODE -ne 0) { Die "backend tests failed" }
  Say "Typechecking frontend"
  Push-Location $Dash; & $TscCmd --noEmit; $rc = $LASTEXITCODE; Pop-Location
  if ($rc -ne 0) { Die "frontend typecheck failed" }
  OK "All checks passed."
  exit 0
}

# --- 3. free ports + start ---------------------------------------------------
Say "Freeing ports $BackendPort and $FrontendPort"
Stop-Port $BackendPort; Stop-Port $FrontendPort
Start-Sleep -Milliseconds 500
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$back = $null; $front = $null
try {
  Say "Starting backend  ->  http://$BindHost`:$BackendPort"
  $back = Start-Process -FilePath $VenvPy `
    -ArgumentList @("-m","uvicorn","dashboard.backend.app:app","--host",$BindHost,"--port","$BackendPort","--log-level","warning") `
    -WorkingDirectory $ScriptDir `
    -RedirectStandardOutput (Join-Path $LogDir "backend.log") `
    -RedirectStandardError  (Join-Path $LogDir "backend.err.log") `
    -NoNewWindow -PassThru

  Say "Starting frontend ->  http://localhost:$FrontendPort"
  $front = Start-Process -FilePath $ViteCmd `
    -ArgumentList @("--port","$FrontendPort","--strictPort") `
    -WorkingDirectory $Dash `
    -RedirectStandardOutput (Join-Path $LogDir "frontend.log") `
    -RedirectStandardError  (Join-Path $LogDir "frontend.err.log") `
    -NoNewWindow -PassThru

  # --- 4. wait for readiness + report ---------------------------------------
  Say "Waiting for services to come up"
  if (Wait-Http "http://$BindHost`:$BackendPort/api/health" 60) {
    try {
      $h = Invoke-RestMethod -Uri "http://$BindHost`:$BackendPort/api/health" -TimeoutSec 8
      OK ("Backend healthy  ({0} / {1}, {2} account(s))." -f $h.mode, $h.source, $h.accounts.Count)
      if ($h.source -eq "modal") { OK "Serving REAL Modal data." } else { Warn ("Serving {0} data (no live Modal source)." -f $h.source) }
    } catch { OK "Backend healthy." }
  } else {
    Warn "Backend did not answer in time - check $LogDir\backend.err.log"
  }
  if (Wait-Http "http://localhost:$FrontendPort/" 60) { OK "Frontend healthy." }
  else { Warn "Frontend did not answer in time - check $LogDir\frontend.err.log" }

  Write-Host ""
  Say "hwsched dashboard is running"
  Write-Host "    Open:     " -NoNewline; Write-Host "http://localhost:$FrontendPort" -ForegroundColor Green
  Write-Host "    API:      http://$BindHost`:$BackendPort/api/health   (docs at /docs)"
  Write-Host "    Logs:     $LogDir"
  Write-Host "    Press Ctrl+C to stop both." -ForegroundColor DarkGray
  Write-Host ""

  # --- 5. keep running until Ctrl+C or a server exits ------------------------
  while ((-not $back.HasExited) -and (-not $front.HasExited)) { Start-Sleep -Seconds 1 }
}
finally {
  Write-Host ""
  Say "Shutting down"
  if ($back)  { try { Stop-Process -Id $back.Id  -Force -ErrorAction Stop } catch {} }
  if ($front) { try { Stop-Process -Id $front.Id -Force -ErrorAction Stop } catch {} }
  Stop-Port $BackendPort; Stop-Port $FrontendPort
  OK "Stopped backend + frontend."
}

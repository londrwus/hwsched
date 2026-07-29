#!/usr/bin/env bash
#
# run.sh - start the hwsched dashboard end-to-end (backend + frontend) with real Modal data.
#
# Runs in Git Bash on Windows and on Linux (Ubuntu 24.04 verified). It:
#   1. ensures the backend venv + deps and the frontend node_modules exist,
#   2. frees ports 8787 (API) and 5173 (web) from any stale process,
#   3. starts the FastAPI backend and the Vite dev server,
#   4. waits until both are healthy and prints the URLs (and live/sample mode),
#   5. tails both logs; Ctrl+C stops everything cleanly.
#
# On Ubuntu, run ./install-ubuntu.sh once first - it installs python3-venv,
# Node 20 LTS and both dependency trees, which this script only checks for.
#
# Usage:
#   ./run.sh              # start backend + frontend (localhost only)
#   ./run.sh --sample     # force the built-in SAMPLE dataset (no Modal calls)
#   ./run.sh --test       # run backend tests + frontend typecheck, then exit
#   ./run.sh --stop       # just stop anything on the two ports, then exit
#   ./run.sh --host       # bind 0.0.0.0 so a remote box is reachable (see warning)
#
set -o pipefail

# --------------------------------------------------------------------------- #
# paths + config
# --------------------------------------------------------------------------- #
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DASH="$REPO_ROOT/dashboard"
BACKEND="$DASH/backend"
LOG_DIR="$REPO_ROOT/.run-logs"

# Windows venvs put the interpreter in Scripts/python.exe, POSIX ones in bin/python.
# Decide from the OS, not from what exists, so this is right before the venv is created.
case "$(uname -s 2>/dev/null || echo unknown)" in
  MINGW*|MSYS*|CYGWIN*) IS_WINDOWS=1; VENV_PY="$BACKEND/.venv/Scripts/python.exe" ;;
  *)                    IS_WINDOWS=0; VENV_PY="$BACKEND/.venv/bin/python" ;;
esac

# A rootless install (no sudo) puts uv/node under $HOME rather than /usr and records
# the PATH additions here. Sourcing it means ./run.sh works without the user having
# touched their shell profile. Absent after a normal root install - that is fine.
# shellcheck disable=SC1091
[ -f "$REPO_ROOT/.hwsched-env.sh" ] && . "$REPO_ROOT/.hwsched-env.sh"

BACKEND_HOST="${HWSCHED_DASH_HOST:-127.0.0.1}"
BACKEND_PORT="${HWSCHED_DASH_PORT:-8787}"
FRONTEND_PORT=5173
FRONTEND_HOST_ARGS=()   # extra args for `vite`; --host adds the bind address

BOLD=$'\033[1m'; DIM=$'\033[2m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; RED=$'\033[31m'; CYAN=$'\033[36m'; RESET=$'\033[0m'
say()  { printf '%s\n' "${CYAN}${BOLD}==>${RESET} ${BOLD}$*${RESET}"; }
info() { printf '    %s\n' "$*"; }
ok()   { printf '    %s%s%s\n' "$GREEN" "$*" "$RESET"; }
warn() { printf '    %s%s%s\n' "$YELLOW" "$*" "$RESET"; }
die()  { printf '%s%s%s\n' "$RED" "ERROR: $*" "$RESET" >&2; exit 1; }

# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
# Kill whatever is LISTENING on a TCP port. Windows: netstat + taskkill.
# Linux/macOS: lsof if present, else ss (iproute2, always on Ubuntu) - SIGTERM
# first so uvicorn/vite can close their sockets, SIGKILL only for survivors.
free_port() {
  local port="$1" pids pid
  if [ "$IS_WINDOWS" -eq 1 ]; then
    pids=$(netstat -ano 2>/dev/null | grep -iE "LISTENING" | grep -E "[:.]${port}[[:space:]]" | awk '{print $NF}' | sort -u)
    for pid in $pids; do
      [ -n "$pid" ] && [ "$pid" != "0" ] && taskkill //F //PID "$pid" >/dev/null 2>&1
    done
    return 0
  fi
  if command -v lsof >/dev/null 2>&1; then
    pids=$(lsof -t -i TCP:"$port" -s TCP:LISTEN 2>/dev/null | sort -u)
  else
    pids=$(ss -lptnH "sport = :$port" 2>/dev/null | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u)
  fi
  [ -n "$pids" ] || return 0
  for pid in $pids; do kill "$pid" 2>/dev/null; done
  sleep 0.5
  for pid in $pids; do kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null; done
  return 0
}

# First python on PATH that is >= 3.11. Ubuntu has no bare `python`, only `python3`.
find_python() {
  local c
  for c in python3.13 python3.12 python3.11 python3 python; do
    command -v "$c" >/dev/null 2>&1 || continue
    if "$c" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      printf '%s' "$c"; return 0
    fi
  done
  return 1
}

wait_for_http() { # url, timeout_seconds
  local url="$1" timeout="${2:-40}" i
  for ((i = 0; i < timeout * 2; i++)); do
    curl -s --max-time 3 -o /dev/null "$url" && return 0
    sleep 0.5
  done
  return 1
}

# --------------------------------------------------------------------------- #
# arg handling
# --------------------------------------------------------------------------- #
MODE="run"
for arg in "$@"; do
  case "$arg" in
    --sample) export HWSCHED_DASH_SAMPLE=1 ;;
    --test)   MODE="test" ;;
    --stop)   MODE="stop" ;;
    --host)   BACKEND_HOST="0.0.0.0"; FRONTEND_HOST_ARGS=(--host 0.0.0.0) ;;
    "" )      : ;;
    * ) die "unknown option '$arg' (use --sample | --test | --stop | --host)" ;;
  esac
done

# curl cannot meaningfully target 0.0.0.0 as a destination; probe loopback instead.
CHECK_HOST="$BACKEND_HOST"
[ "$CHECK_HOST" = "0.0.0.0" ] && CHECK_HOST="127.0.0.1"

if [ "$MODE" = "stop" ]; then
  say "Stopping anything on ports $BACKEND_PORT and $FRONTEND_PORT"
  free_port "$BACKEND_PORT"; free_port "$FRONTEND_PORT"
  ok "Ports cleared."
  exit 0
fi

# --------------------------------------------------------------------------- #
# 1. pre-flight: backend venv + deps
# --------------------------------------------------------------------------- #
say "Checking backend Python environment"
if [ ! -x "$VENV_PY" ]; then
  PY="$(find_python)" || die "no Python 3.11+ on PATH (Ubuntu has python3, not python). Run ./install-ubuntu.sh"
  info "Creating venv at dashboard/backend/.venv (using $PY) ..."
  "$PY" -m venv "$BACKEND/.venv" \
    || die "could not create venv. On Ubuntu: sudo apt-get install -y python3-venv, or run ./install-ubuntu.sh"
fi
[ -x "$VENV_PY" ] || die "venv exists but $VENV_PY is missing - delete dashboard/backend/.venv and re-run ./install-ubuntu.sh"
if ! "$VENV_PY" -c "import fastapi, uvicorn, modal, pydantic" >/dev/null 2>&1; then
  info "Installing backend dependencies (fastapi, uvicorn, modal, ...) ..."
  "$VENV_PY" -m pip install -q -r "$BACKEND/requirements.txt" || die "pip install failed (try ./install-ubuntu.sh)"
fi
ok "Backend env ready."

# --------------------------------------------------------------------------- #
# 2. pre-flight: frontend deps
# --------------------------------------------------------------------------- #
say "Checking frontend dependencies"
if [ ! -d "$DASH/node_modules" ]; then
  info "Installing frontend dependencies (npm install) ..."
  ( cd "$DASH" && npm install ) || die "npm install failed (is Node.js installed?)"
fi
ok "Frontend deps ready."

# --------------------------------------------------------------------------- #
# accounts.json check (real Modal data vs sample)
# --------------------------------------------------------------------------- #
if [ -n "${HWSCHED_DASH_SAMPLE:-}" ]; then
  warn "SAMPLE mode forced (--sample): the dashboard will NOT call Modal."
elif [ ! -f "$BACKEND/accounts.json" ]; then
  warn "dashboard/backend/accounts.json not found -> the dashboard will show SAMPLE data."
  warn "To use real Modal data: cp dashboard/backend/accounts.example.json dashboard/backend/accounts.json"
  warn "then add each account's token_id / token_secret."
else
  # Count configured Modal accounts by their token_id entries (path-safe under Git Bash).
  n=$(grep -c '"token_id"' "$BACKEND/accounts.json" 2>/dev/null); n=${n:-0}
  ok "accounts.json found ($n live Modal account(s) configured)."
fi

# --------------------------------------------------------------------------- #
# --test: run tests + typecheck, then exit
# --------------------------------------------------------------------------- #
if [ "$MODE" = "test" ]; then
  say "Running backend tests"
  # Test-only deps (pytest + an httpx-compatible client for starlette's TestClient)
  # are not runtime deps; install them on demand so --test works on a fresh venv.
  if ! "$VENV_PY" -c "import pytest, importlib.util as u; raise SystemExit(0 if any(u.find_spec(m) for m in ('httpx2','httpx')) else 1)" >/dev/null 2>&1; then
    info "Installing test dependencies (pytest, httpx) ..."
    "$VENV_PY" -m pip install -q -r "$BACKEND/requirements-dev.txt" \
      || die "could not install test dependencies (try ./install-ubuntu.sh)"
  fi
  "$VENV_PY" -m pytest "$BACKEND/tests/" -q || die "backend tests failed"
  say "Typechecking frontend"
  ( cd "$DASH" && npx tsc --noEmit ) || die "frontend typecheck failed"
  ok "All checks passed."
  exit 0
fi

# --------------------------------------------------------------------------- #
# 3. free ports + start servers
# --------------------------------------------------------------------------- #
say "Freeing ports $BACKEND_PORT and $FRONTEND_PORT"
free_port "$BACKEND_PORT"; free_port "$FRONTEND_PORT"
sleep 0.5
mkdir -p "$LOG_DIR"

say "Starting backend  ->  http://$BACKEND_HOST:$BACKEND_PORT"
( cd "$REPO_ROOT" && exec "$VENV_PY" -m uvicorn dashboard.backend.app:app \
    --host "$BACKEND_HOST" --port "$BACKEND_PORT" --log-level warning ) \
    > "$LOG_DIR/backend.log" 2>&1 &
BACK_PID=$!

say "Starting frontend ->  http://localhost:$FRONTEND_PORT"
( cd "$DASH" && exec npm run dev -- "${FRONTEND_HOST_ARGS[@]}" ) > "$LOG_DIR/frontend.log" 2>&1 &
FRONT_PID=$!

# --------------------------------------------------------------------------- #
# cleanup on exit
# --------------------------------------------------------------------------- #
cleanup() {
  printf '\n'
  say "Shutting down"
  kill "$BACK_PID" "$FRONT_PID" >/dev/null 2>&1
  free_port "$BACKEND_PORT"; free_port "$FRONTEND_PORT"
  ok "Stopped backend + frontend."
  exit 0
}
trap cleanup INT TERM

# --------------------------------------------------------------------------- #
# 4. wait for readiness + report
# --------------------------------------------------------------------------- #
say "Waiting for services to come up"
if wait_for_http "http://$CHECK_HOST:$BACKEND_PORT/api/health" 60; then
  src=$(curl -s --max-time 8 "http://$CHECK_HOST:$BACKEND_PORT/api/health" \
        | "$VENV_PY" -c "import sys,json; d=json.load(sys.stdin); print(d.get('mode'),d.get('source'),len(d.get('accounts',[])))" 2>/dev/null || echo "? ? ?")
  read -r MODE_ SRC_ NACC_ <<< "$src"
  ok "Backend healthy  ($MODE_ / $SRC_, $NACC_ account(s))."
  if [ "$SRC_" = "modal" ]; then ok "Serving REAL Modal data."; else warn "Serving $SRC_ data (no live Modal source)."; fi
else
  warn "Backend did not answer in time - check $LOG_DIR/backend.log"
fi

if wait_for_http "http://localhost:$FRONTEND_PORT/" 60; then
  ok "Frontend healthy."
else
  warn "Frontend did not answer in time - check $LOG_DIR/frontend.log"
fi

printf '\n'
say "hwsched dashboard is running"
if [ "$BACKEND_HOST" = "0.0.0.0" ]; then
  info "${BOLD}Open:${RESET}     ${GREEN}http://<this-host>:$FRONTEND_PORT${RESET}  (bound to all interfaces)"
  warn "--host exposes the dashboard - including real spend figures - to anyone who can"
  warn "reach this machine on port $FRONTEND_PORT. Firewall it, or prefer an SSH tunnel:"
  warn "  ssh -N -L $FRONTEND_PORT:localhost:$FRONTEND_PORT -L $BACKEND_PORT:localhost:$BACKEND_PORT <user>@<host>"
else
  info "${BOLD}Open:${RESET}     ${GREEN}http://localhost:$FRONTEND_PORT${RESET}"
  info "${DIM}Headless box? Either ./run.sh --host, or tunnel:${RESET}"
  info "${DIM}  ssh -N -L $FRONTEND_PORT:localhost:$FRONTEND_PORT -L $BACKEND_PORT:localhost:$BACKEND_PORT <user>@<host>${RESET}"
fi
info "API:      http://$CHECK_HOST:$BACKEND_PORT/api/health   (docs at /docs)"
info "Logs:     $LOG_DIR/backend.log , $LOG_DIR/frontend.log"
info "${DIM}Press Ctrl+C to stop both.${RESET}"
printf '\n'

# --------------------------------------------------------------------------- #
# 5. keep running; stream logs until Ctrl+C (or a server dies)
# --------------------------------------------------------------------------- #
tail -n 0 -f "$LOG_DIR/backend.log" "$LOG_DIR/frontend.log" &
TAIL_PID=$!
wait "$BACK_PID" "$FRONT_PID"
kill "$TAIL_PID" >/dev/null 2>&1
cleanup

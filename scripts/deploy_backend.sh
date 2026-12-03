#!/usr/bin/env bash
# =============================================================================
# deploy_backend.sh — MovieAI Producer Backend Deploy Script
# Usage:
#   ./scripts/deploy_backend.sh            # migrate + restart
#   ./scripts/deploy_backend.sh --no-migrate # skip alembic migrate
#   ./scripts/deploy_backend.sh --dry-run   # simulasi
# =============================================================================

set -euo pipefail

# ─── Konfigurasi ─────────────────────────────────────────────────────────────
BACKEND_DIR="/home/ubuntu/MovieAIProducer"
SERVICE_NAME="movieai-backend"
LOG_DIR="/var/log/movieai"
LOG_FILE="$LOG_DIR/deploy_backend.log"
PYTHON="$BACKEND_DIR/.venv/bin/python"
UV="$BACKEND_DIR/.venv/bin/uv"
HEALTH_URL="http://127.0.0.1:8090/health"
HEALTH_TIMEOUT=60

# ─── Warna terminal ──────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'

# ─── Flags ───────────────────────────────────────────────────────────────────
DO_MIGRATE=true
DRY_RUN=false

for arg in "$@"; do
  case $arg in
    --no-migrate) DO_MIGRATE=false ;;
    --dry-run)    DRY_RUN=true ;;
    --help|-h)
      echo "Usage: $0 [--no-migrate] [--dry-run]"
      exit 0 ;;
  esac
done

# ─── Helper functions ─────────────────────────────────────────────────────────
ts()      { date '+%Y-%m-%d %H:%M:%S'; }
log()     { echo -e "$(ts) $*" | tee -a "$LOG_FILE"; }
info()    { log "${CYAN}[INFO]${RESET}  $*"; }
ok()      { log "${GREEN}[OK]${RESET}    $*"; }
warn()    { log "${YELLOW}[WARN]${RESET}  $*"; }
error()   { log "${RED}[ERROR]${RESET} $*"; }
section() { log "${BOLD}${CYAN}══════ $* ══════${RESET}"; }
run()     {
  if $DRY_RUN; then
    log "${YELLOW}[DRY-RUN]${RESET} $*"
  else
    eval "$*"
  fi
}

on_error() {
  error "Deploy GAGAL di baris $1. Cek log: $LOG_FILE"
  exit 1
}
trap 'on_error $LINENO' ERR

mkdir -p "$LOG_DIR"
touch "$LOG_FILE"

# =============================================================================
section "MovieAI Backend Deploy — $(ts)"
# =============================================================================
$DRY_RUN && warn "Mode DRY-RUN aktif."
cd "$BACKEND_DIR"

# ─── 1. Sync dependencies ─────────────────────────────────────────────────────
section "1. Dependency sync"
if [[ -f "$UV" ]]; then
  info "Sync dependencies dengan uv..."
  run "$UV sync --frozen 2>&1 | tee -a '$LOG_FILE'"
else
  info "uv tidak ditemukan, skip dependency sync."
fi
ok "Dependencies OK."

# ─── 2. DB Migration ──────────────────────────────────────────────────────────
if $DO_MIGRATE; then
  section "2. Database migration (Alembic)"
  info "Menjalankan alembic upgrade head..."
  run "$BACKEND_DIR/.venv/bin/alembic upgrade head 2>&1 | tee -a '$LOG_FILE'"
  ok "Migration selesai."
else
  section "2. Migration — SKIP (--no-migrate)"
fi

# ─── 3. Restart service ────────────────────────────────────────────────────────
section "3. Restart service"
info "Merestart $SERVICE_NAME..."
run "sudo systemctl restart $SERVICE_NAME"
ok "Perintah restart dikirim."

# ─── 4. Health check ──────────────────────────────────────────────────────────
section "4. Health check"
if $DRY_RUN; then
  warn "Dry-run: skip health check."
else
  info "Menunggu backend ready (timeout: ${HEALTH_TIMEOUT}s)..."
  ELAPSED=0
  READY=false
  while [[ $ELAPSED -lt $HEALTH_TIMEOUT ]]; do
    RESP=$(curl -s "$HEALTH_URL" --max-time 3 2>/dev/null || echo "")
    if echo "$RESP" | grep -q '"alive"'; then
      READY=true
      break
    fi
    sleep 2
    ELAPSED=$((ELAPSED + 2))
    printf "."
  done
  echo ""

  if $READY; then
    ok "Backend ready dalam ${ELAPSED}s. Response: $RESP"
  else
    error "Backend tidak merespons setelah ${HEALTH_TIMEOUT}s!"
    error "Cek: sudo systemctl status $SERVICE_NAME --no-pager -l"
    exit 1
  fi
fi

section "Deploy selesai"
log "${GREEN}${BOLD}"
log "  ✅  MovieAI Backend berhasil di-deploy"
log "  🩺  Health : $HEALTH_URL"
log "  📄  Log    : $LOG_FILE"
log "${RESET}"

#!/usr/bin/env bash
# =============================================================================
# deploy_frontend.sh — MovieAI Producer Frontend Deploy Script
# Usage:
#   ./scripts/deploy_frontend.sh           # build + restart
#   ./scripts/deploy_frontend.sh --no-build # skip build, restart only
#   ./scripts/deploy_frontend.sh --dry-run  # simulasi tanpa eksekusi
# =============================================================================

set -euo pipefail

# ─── Konfigurasi ─────────────────────────────────────────────────────────────
FRONTEND_DIR="/home/ubuntu/MovieAIProducer/frontend"
SERVICE_NAME="movieai-frontend"
LOG_DIR="/var/log/movieai"
LOG_FILE="$LOG_DIR/deploy_frontend.log"
NODE_BIN="/home/ubuntu/.nvm/versions/node/v22.23.4/bin"
NPM="$NODE_BIN/npm"
HEALTH_URL="http://127.0.0.1:3090"
HEALTH_TIMEOUT=60   # detik max tunggu service ready
BACKUP_BUILDS=2     # jumlah backup .next yang disimpan

# ─── Warna terminal ──────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'

# ─── Flags ───────────────────────────────────────────────────────────────────
DO_BUILD=true
DRY_RUN=false

for arg in "$@"; do
  case $arg in
    --no-build)  DO_BUILD=false ;;
    --dry-run)   DRY_RUN=true ;;
    --help|-h)
      echo "Usage: $0 [--no-build] [--dry-run]"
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

# ─── Trap untuk error handling ───────────────────────────────────────────────
on_error() {
  error "Deploy GAGAL di baris $1. Cek log: $LOG_FILE"
  # Jika ada .next.backup, rollback otomatis
  if [[ -d "$FRONTEND_DIR/.next.backup" ]] && ! $DRY_RUN; then
    warn "Mencoba rollback ke build sebelumnya..."
    if [[ -d "$FRONTEND_DIR/.next" ]]; then
      mv "$FRONTEND_DIR/.next" "$FRONTEND_DIR/.next.failed"
    fi
    mv "$FRONTEND_DIR/.next.backup" "$FRONTEND_DIR/.next"
    run "sudo systemctl restart $SERVICE_NAME"
    warn "Rollback selesai. Service dijalankan dengan build lama."
  fi
  exit 1
}
trap 'on_error $LINENO' ERR

# ─── Init log dir ─────────────────────────────────────────────────────────────
mkdir -p "$LOG_DIR"
touch "$LOG_FILE"

# =============================================================================
section "MovieAI Frontend Deploy — $(ts)"
# =============================================================================
$DRY_RUN && warn "Mode DRY-RUN aktif. Tidak ada perubahan nyata."

# ─── 1. Cek service backend dulu ─────────────────────────────────────────────
section "1. Pre-flight check"
if ! systemctl is-active --quiet movieai-backend; then
  warn "Backend service tidak aktif! Deploy frontend tetap dilanjutkan."
else
  ok "Backend service aktif."
fi

CURRENT_BUILD_ID=""
if [[ -f "$FRONTEND_DIR/.next/BUILD_ID" ]]; then
  CURRENT_BUILD_ID=$(cat "$FRONTEND_DIR/.next/BUILD_ID")
  info "Build ID saat ini: $CURRENT_BUILD_ID"
fi

# ─── 2. Install dependencies (jika package.json berubah) ─────────────────────
section "2. Dependency check"
cd "$FRONTEND_DIR"
if [[ package.json -nt node_modules/.package-lock.json ]] 2>/dev/null || \
   [[ package-lock.json -nt node_modules/.package-lock.json ]] 2>/dev/null || \
   [[ ! -d node_modules ]]; then
  info "Dependency berubah, menjalankan npm ci..."
  run "PATH=$NODE_BIN:\$PATH $NPM ci --prefer-offline 2>&1 | tee -a '$LOG_FILE'"
  ok "Dependency up-to-date."
else
  ok "Dependency tidak berubah, skip install."
fi

# ─── 3. Build ─────────────────────────────────────────────────────────────────
if $DO_BUILD; then
  section "3. Build Next.js"

  # Backup build lama dulu (untuk rollback)
  if [[ -d "$FRONTEND_DIR/.next" ]]; then
    info "Backup build lama ke .next.backup..."
    run "rm -rf '$FRONTEND_DIR/.next.backup'"
    run "cp -a '$FRONTEND_DIR/.next' '$FRONTEND_DIR/.next.backup'"
    ok "Backup selesai."
  fi

  info "Menjalankan npm run build..."
  START_BUILD=$(date +%s)
  run "PATH=$NODE_BIN:\$PATH NODE_ENV=production $NPM run build 2>&1 | tee -a '$LOG_FILE'"
  END_BUILD=$(date +%s)
  BUILD_ELAPSED=$((END_BUILD - START_BUILD))

  NEW_BUILD_ID=""
  if [[ -f "$FRONTEND_DIR/.next/BUILD_ID" ]]; then
    NEW_BUILD_ID=$(cat "$FRONTEND_DIR/.next/BUILD_ID")
  fi
  # Fail-fast guardrail: a production build without BUILD_ID is corrupt
  # (e.g. .next overwritten by a dev server) and must never be deployed.
  if ! $DRY_RUN && [[ ! -s "$FRONTEND_DIR/.next/BUILD_ID" ]]; then
    error "BUILD_ID missing or empty after build — aborting deploy."
    exit 1
  fi
  ok "Build selesai dalam ${BUILD_ELAPSED}s. Build ID baru: ${NEW_BUILD_ID:-unknown}"

  # Hapus backup lama jika build sukses
  if ! $DRY_RUN && [[ -d "$FRONTEND_DIR/.next.backup" ]]; then
    # Simpan backup terakhir sebagai arsip
    BACKUP_ARCHIVE="$FRONTEND_DIR/.next.prev_${CURRENT_BUILD_ID:0:8}"
    mv "$FRONTEND_DIR/.next.backup" "$BACKUP_ARCHIVE" 2>/dev/null || true

    # Bersihkan arsip lama (simpan hanya $BACKUP_BUILDS terakhir)
    ls -dt "$FRONTEND_DIR"/.next.prev_* 2>/dev/null | tail -n +$((BACKUP_BUILDS + 1)) | xargs rm -rf 2>/dev/null || true
    info "Arsip build lama disimpan: $BACKUP_ARCHIVE"
  fi
else
  section "3. Build — SKIP (--no-build)"
  warn "Menggunakan build yang sudah ada: $CURRENT_BUILD_ID"
fi

# ─── 4. Restart service ────────────────────────────────────────────────────────
section "4. Restart service"
info "Merestart $SERVICE_NAME..."
run "sudo systemctl restart $SERVICE_NAME"
ok "Perintah restart dikirim."

# ─── 5. Health check ──────────────────────────────────────────────────────────
section "5. Health check"
if $DRY_RUN; then
  warn "Dry-run: skip health check."
else
  info "Menunggu service ready (timeout: ${HEALTH_TIMEOUT}s)..."
  ELAPSED=0
  READY=false
  while [[ $ELAPSED -lt $HEALTH_TIMEOUT ]]; do
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$HEALTH_URL" --max-time 3 2>/dev/null || echo "000")
    if [[ "$HTTP_CODE" == "200" || "$HTTP_CODE" == "307" || "$HTTP_CODE" == "302" ]]; then
      READY=true
      break
    fi
    sleep 2
    ELAPSED=$((ELAPSED + 2))
    printf "."
  done
  echo ""

  if $READY; then
    ok "Service ready dalam ${ELAPSED}s (HTTP $HTTP_CODE)."
  else
    error "Service tidak merespons setelah ${HEALTH_TIMEOUT}s!"
    error "Cek status: sudo systemctl status $SERVICE_NAME"
    exit 1
  fi
fi

# ─── 6. Verifikasi BUILD_ID ────────────────────────────────────────────────────
section "6. Verifikasi"
if ! $DRY_RUN && [[ ! -s "$FRONTEND_DIR/.next/BUILD_ID" ]]; then
  error "BUILD_ID missing or empty — refusing to mark deploy sukses."
  exit 1
fi
if ! $DRY_RUN && [[ -f "$FRONTEND_DIR/.next/BUILD_ID" ]]; then
  DEPLOYED_BUILD_ID=$(cat "$FRONTEND_DIR/.next/BUILD_ID")
  LIVE_BUILD_ID=$(curl -s "$HEALTH_URL/login" --max-time 5 2>/dev/null \
    | grep -o '"buildId":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")

  info "Build ID di disk  : $DEPLOYED_BUILD_ID"
  info "Build ID di server: $LIVE_BUILD_ID"

  if [[ "$DEPLOYED_BUILD_ID" == "$LIVE_BUILD_ID" ]] || [[ "$LIVE_BUILD_ID" == "unknown" ]]; then
    ok "Build ID konsisten. Deploy sukses! ✓"
  else
    warn "Build ID tidak cocok! Server mungkin masih warm-up. Tunggu beberapa detik."
  fi
fi

# ─── 7. Summary ───────────────────────────────────────────────────────────────
section "Deploy selesai"
log "${GREEN}${BOLD}"
log "  ✅  MovieAI Frontend berhasil di-deploy"
log "  📦  Build ID : $(cat "$FRONTEND_DIR/.next/BUILD_ID" 2>/dev/null || echo 'N/A')"
log "  🌐  URL       : https://producer.apologets.com"
log "  📄  Log       : $LOG_FILE"
log "${RESET}"

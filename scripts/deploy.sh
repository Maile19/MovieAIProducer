#!/usr/bin/env bash
# =============================================================================
# deploy.sh — MovieAI Producer Full-Stack Deploy (Frontend + Backend)
# Usage:
#   ./scripts/deploy.sh                   # deploy semua
#   ./scripts/deploy.sh --frontend-only   # hanya frontend
#   ./scripts/deploy.sh --backend-only    # hanya backend
#   ./scripts/deploy.sh --no-build        # skip build (frontend)
#   ./scripts/deploy.sh --no-migrate      # skip migrate (backend)
#   ./scripts/deploy.sh --dry-run         # simulasi semua
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'

# ─── Flags ───────────────────────────────────────────────────────────────────
DO_FRONTEND=true
DO_BACKEND=true
EXTRA_ARGS=()

for arg in "$@"; do
  case $arg in
    --frontend-only) DO_BACKEND=false ;;
    --backend-only)  DO_FRONTEND=false ;;
    --no-build|--no-migrate|--dry-run) EXTRA_ARGS+=("$arg") ;;
    --help|-h)
      echo "Usage: $0 [--frontend-only|--backend-only] [--no-build] [--no-migrate] [--dry-run]"
      exit 0 ;;
  esac
done

ts()      { date '+%Y-%m-%d %H:%M:%S'; }
log()     { echo -e "$(ts) $*"; }
section() { log "${BOLD}${CYAN}╔══════════════════════════════════════════╗${RESET}"; \
            log "${BOLD}${CYAN}║  $*"; \
            log "${BOLD}${CYAN}╚══════════════════════════════════════════╝${RESET}"; }

START=$(date +%s)

section "MovieAI Producer Full Deploy — $(ts)"
log "  Frontend : $( $DO_FRONTEND && echo 'YA' || echo 'SKIP')"
log "  Backend  : $( $DO_BACKEND  && echo 'YA' || echo 'SKIP')"
[[ ${#EXTRA_ARGS[@]} -gt 0 ]] && log "  Options  : ${EXTRA_ARGS[*]}"
echo ""

# ─── Backend dulu (supaya DB migration selesai sebelum frontend naik) ─────────
if $DO_BACKEND; then
  section "BACKEND DEPLOY"
  BACKEND_ARGS=()
  for a in "${EXTRA_ARGS[@]}"; do
    [[ "$a" == "--no-migrate" || "$a" == "--dry-run" ]] && BACKEND_ARGS+=("$a")
  done
  bash "$SCRIPT_DIR/deploy_backend.sh" "${BACKEND_ARGS[@]+"${BACKEND_ARGS[@]}"}"
  echo ""
fi

# ─── Lalu frontend ────────────────────────────────────────────────────────────
if $DO_FRONTEND; then
  section "FRONTEND DEPLOY"
  FRONTEND_ARGS=()
  for a in "${EXTRA_ARGS[@]}"; do
    [[ "$a" == "--no-build" || "$a" == "--dry-run" ]] && FRONTEND_ARGS+=("$a")
  done
  bash "$SCRIPT_DIR/deploy_frontend.sh" "${FRONTEND_ARGS[@]+"${FRONTEND_ARGS[@]}"}"
  echo ""
fi

END=$(date +%s)
TOTAL=$((END - START))
MIN=$((TOTAL / 60))
SEC=$((TOTAL % 60))

echo ""
log "${GREEN}${BOLD}╔══════════════════════════════════════════════════════╗${RESET}"
log "${GREEN}${BOLD}║  🚀  DEPLOY SELESAI — Total waktu: ${MIN}m ${SEC}s${RESET}"
log "${GREEN}${BOLD}║  🌐  https://producer.apologets.com${RESET}"
log "${GREEN}${BOLD}╚══════════════════════════════════════════════════════╝${RESET}"

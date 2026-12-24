#!/usr/bin/env bash
set -e

# ==============================================================================
# Helper Login Profil Google Flow (1 - 12) via noVNC (Port 6080)
# ==============================================================================

if [ -z "$1" ]; then
    echo "============================================================"
    echo "Penggunaan: $0 <nomor_akun_1_sampai_12>"
    echo "Contoh    : $0 6"
    echo "============================================================"
    exit 1
fi

ACCOUNT_NUM="$1"
if ! [[ "$ACCOUNT_NUM" =~ ^([1-9]|1[0-2])$ ]]; then
    echo "Error: Nomor akun harus berupa angka antara 1 sampai 12."
    exit 1
fi

PROFILE_DIR="/opt/flow-profiles/akun_${ACCOUNT_NUM}"
mkdir -p "$PROFILE_DIR"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${ROOT_DIR}/.env"
DB_FILE="${ROOT_DIR}/data/movieai.db"
DEFAULT_SOCKS5_URL="socks5://127.0.0.1:10808"

PROXY_SERVER=""
if command -v sqlite3 >/dev/null 2>&1 && [ -f "$DB_FILE" ]; then
    DB_PROXY=$(sqlite3 "$DB_FILE" "SELECT value FROM flow_settings WHERE key='socks5_proxy';" 2>/dev/null || true)
    if [ -n "$DB_PROXY" ]; then
        PROXY_SERVER="$DB_PROXY"
    fi
fi

if [ -z "$PROXY_SERVER" ] && [ -f "$ENV_FILE" ]; then
    PROXY_VAL=$(grep -E "^(FLOW_SOCKS5_PROXY|SOCKS5_PROXY)=" "$ENV_FILE" | head -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" | tr -d '[:space:]' || true)
    if [ -n "$PROXY_VAL" ]; then
        PROXY_SERVER="$PROXY_VAL"
    fi
fi

if [ -z "$PROXY_SERVER" ]; then
    PROXY_SERVER="$DEFAULT_SOCKS5_URL"
fi
EGRESS_MODE="socks5"

echo "============================================================"
echo ">> Menyiapkan sesi login untuk Akun #${ACCOUNT_NUM}..."
echo ">> Direktori Profil: ${PROFILE_DIR}"
echo ">> Egress Mode     : ${EGRESS_MODE} (SOCKS5 tunnel)"
echo ">> Proxy Server    : ${PROXY_SERVER}"
echo "============================================================"

# 1. Hentikan sementara flow-image-worker jika sedang berjalan
if systemctl is-active --quiet flow-image-worker.service; then
    echo ">> Menghentikan sementara flow-image-worker.service..."
    sudo systemctl stop flow-image-worker.service || true
fi

# Pastikan Xvfb :99 aktif
if ! systemctl is-active --quiet xvfb-flow.service; then
    echo ">> Menjalankan xvfb-flow.service..."
    sudo systemctl start xvfb-flow.service || true
    sleep 1
fi

export DISPLAY=:99

# Bersihkan lock / proses x11vnc, websockify, fluxbox lama jika tertinggal
pkill -f "x11vnc.*:99" || true
pkill -f "websockify.*6080" || true
pkill -f "fluxbox" || true
sleep 1

# 2. Jalankan fluxbox, x11vnc (127.0.0.1:5900), dan websockify (127.0.0.1:6080)
echo ">> Menjalankan Window Manager (fluxbox)..."
fluxbox > /dev/null 2>&1 &
FLUXBOX_PID=$!

echo ">> Menjalankan VNC Server (x11vnc pada 127.0.0.1:5900)..."
x11vnc -display :99 -listen 127.0.0.1 -rfbport 5900 -nopw -forever -shared > /tmp/x11vnc.log 2>&1 &
X11VNC_PID=$!

echo ">> Menjalankan noVNC Websockify (127.0.0.1:6080)..."
websockify --web /usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900 > /tmp/websockify.log 2>&1 &
WEBSOCKIFY_PID=$!

# Handler Cleanup saat script dihentikan (Ctrl+C atau SIGTERM)
cleanup() {
    trap - SIGINT SIGTERM EXIT
    echo ""
    echo "============================================================"
    echo ">> Menerima sinyal keluar, membersihkan sesi login..."
    echo "============================================================"
    if [ -n "$CHROME_PID" ] && kill -0 "$CHROME_PID" 2>/dev/null; then
        echo ">> Menutup Google Chrome secara graceful agar cookie tersimpan..."
        kill -TERM "$CHROME_PID" 2>/dev/null || true
        for i in 1 2 3 4 5; do
            if ! kill -0 "$CHROME_PID" 2>/dev/null; then
                break
            fi
            sleep 1
        done
        if kill -0 "$CHROME_PID" 2>/dev/null; then
            echo ">> Chrome belum berhenti setelah 5 detik, mengirim SIGKILL..."
            kill -9 "$CHROME_PID" 2>/dev/null || true
        fi
    fi
    if [ -n "$WEBSOCKIFY_PID" ] && kill -0 "$WEBSOCKIFY_PID" 2>/dev/null; then
        kill "$WEBSOCKIFY_PID" 2>/dev/null || true
    fi
    if [ -n "$X11VNC_PID" ] && kill -0 "$X11VNC_PID" 2>/dev/null; then
        kill "$X11VNC_PID" 2>/dev/null || true
    fi
    if [ -n "$FLUXBOX_PID" ] && kill -0 "$FLUXBOX_PID" 2>/dev/null; then
        kill "$FLUXBOX_PID" 2>/dev/null || true
    fi

    # Sinkronkan status DB hanya jika cookie auth Google terdeteksi setelah login manual
    DB_FILE="${ROOT_DIR}/data/movieai.db"
    PY_BIN="${ROOT_DIR}/.venv/bin/python"
    if [ ! -x "$PY_BIN" ]; then
        PY_BIN="python3"
    fi
    if [ -f "$DB_FILE" ]; then
        "$PY_BIN" - "$PROFILE_DIR" "$DB_FILE" "$ACCOUNT_NUM" <<'PYEOF' || true
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys

profile_dir = Path(sys.argv[1])
db_path = Path(sys.argv[2])
acc_id = int(sys.argv[3])
cookies_path = profile_dir / "Default" / "Cookies"

has_auth = False
if cookies_path.exists() and cookies_path.stat().st_size > 0:
    try:
        cconn = sqlite3.connect(f"file:{cookies_path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = cconn.execute(
                "SELECT COUNT(*) FROM cookies "
                "WHERE host_key LIKE '%google%' "
                "AND name IN ('SID', 'SSID', 'HSID', 'SAPISID', '__Secure-1PSID')"
            ).fetchone()
            has_auth = bool(row and row[0] > 0)
        finally:
            cconn.close()
    except Exception:
        has_auth = False

if has_auth:
    now_iso = datetime.now(timezone.utc).isoformat()
    dconn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        dconn.execute("PRAGMA busy_timeout=10000;")
        cur = dconn.execute(
            "UPDATE flow_accounts "
            "SET status = 'active', cooldown_until = NULL, consecutive_failures = 0, last_error = NULL, updated_at = ? "
            "WHERE id = ? AND status IN ('need_relogin', 'disabled')",
            (now_iso, acc_id),
        )
        dconn.commit()
        if cur.rowcount > 0:
            print(f">> Status Akun #{acc_id} di database otomatis diaktifkan ('active').")
        else:
            print(f">> Cookie login Google Akun #{acc_id} terverifikasi.")
    finally:
        dconn.close()
else:
    print(f">> Belum terdeteksi cookie login Google pada Akun #{acc_id}; status tetap 'Needs Login' (dilewati worker).")
PYEOF
    fi

    # Pastikan worker kembali aktif jika service ada
    if systemctl list-unit-files | grep -q "flow-image-worker.service"; then
        echo ">> Menghidupkan kembali flow-image-worker.service..."
        sudo systemctl start flow-image-worker.service || true
    fi
    echo ">> Selesai. Profil Akun #${ACCOUNT_NUM} tersimpan rapi."
    exit 0
}

trap cleanup SIGINT SIGTERM EXIT

# 3. Jalankan Google Chrome Stable
CHROME_ARGS=(
    "--user-data-dir=${PROFILE_DIR}"
    "--disable-blink-features=AutomationControlled"
    "--no-first-run"
    "--no-default-browser-check"
    "--window-size=1920,1080"
    "--start-maximized"
)

CHROME_ARGS+=("--proxy-server=${PROXY_SERVER}")

echo ">> Membuka Google Chrome di DISPLAY=:99..."
/usr/bin/google-chrome-stable "${CHROME_ARGS[@]}" "https://labs.google/fx/tools/flow" > /tmp/chrome_flow_login.log 2>&1 &
CHROME_PID=$!

echo ""
echo "============================================================"
echo "         INSTRUKSI AKSES LOGIN PROFIL GOOGLE FLOW           "
echo "============================================================"
echo "1. Di komputer lokal Anda, buat SSH tunnel:"
echo "   ssh -N -L 6080:127.0.0.1:6080 ubuntu@<IP_VPS>"
echo ""
echo "2. Buka browser di komputer lokal:"
echo "   http://127.0.0.1:6080/vnc.html"
echo ""
echo "3. Klik 'Connect' (tanpa password). Anda akan melihat Google Chrome."
echo "4. Silakan login akun Google Anda di web Google Flow hingga selesai."
echo "5. Setelah login selesai, kembali ke terminal ini dan tekan Ctrl + C."
echo "============================================================"
echo "Menunggu Anda menyelesaikan proses login (Tekan Ctrl+C untuk selesai)..."

wait "$CHROME_PID" 2>/dev/null || true

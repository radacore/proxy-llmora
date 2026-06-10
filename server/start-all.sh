#!/bin/bash
# LLMora — launcher STACK SERVER (bot + webhook + proxy auto-start oleh bot).
# Catatan: app.py (client) TIDAK dijalankan di sini — itu jalan di mesin user.
set -u

# ── Lokasi ───────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BOT_DIR="$SCRIPT_DIR/telegram_bot"
WEBHOOK_PORT=8080          # webhook + halaman admin (/admin)
PROXY_PORT=8000            # proxy di-auto-start oleh bot (lihat catatan di bawah)

# ── Aktifkan venv kalau ada (opsional) ──────────────────────
for _v in "$SCRIPT_DIR/.venv/bin/activate" "$SCRIPT_DIR/venv/bin/activate"; do
    if [ -f "$_v" ]; then
        # shellcheck disable=SC1090
        source "$_v"
        break
    fi
done

command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 tidak ditemukan."; exit 1; }

# ── Helper: bunuh apa pun yang LISTEN di port (safety net) ──
_kill_port() {
    local port="$1" pids
    pids="$(lsof -ti :"$port" 2>/dev/null || true)"
    [ -n "$pids" ] && kill -9 $pids 2>/dev/null || true
}

# ── Helper: bunuh main.py milik PROYEK INI saja (pakai path absolut,
#    jadi tidak mengganggu main.py/app.py project lain di mesin) ──
_kill_project() {
    local pids
    pids="$(pgrep -f "$BOT_DIR/main.py" 2>/dev/null || true)"
    if [ -n "$pids" ]; then
        kill -TERM $pids 2>/dev/null || true
        sleep 1
        kill -KILL $pids 2>/dev/null || true
    fi
}

BOT_PID=""
BOT_PGID=""

# ── Cleanup: TERM dulu (shutdown rapi) -> tunggu -> KILL ─────
cleanup() {
    local ec=$?
    echo ""
    echo "Menghentikan stack server..."
    # 1) Matikan seluruh process-group bot (termasuk webhook child + proxy subprocess).
    if [ -n "$BOT_PGID" ]; then
        kill -TERM -"$BOT_PGID" 2>/dev/null || true
        sleep 2
        kill -KILL -"$BOT_PGID" 2>/dev/null || true
    fi
    # 2) Safety net: pastikan port & orphan main.py proyek ini bersih.
    _kill_project
    _kill_port "$WEBHOOK_PORT"
    _kill_port "$PROXY_PORT"
    echo "Selesai."
    trap - EXIT
    exit "$ec"
}
trap cleanup INT TERM EXIT

# ── Bersihkan instance lama (proyek ini) sebelum start ─────
echo "Membersihkan proses lama..."
_kill_project
_kill_port "$WEBHOOK_PORT"
_kill_port "$PROXY_PORT"
sleep 1

# ── Info ────────────────────────────────────────────────────
echo "============================================"
echo " LLMora -- Stack server"
echo " Bot     : $BOT_DIR/main.py"
echo " Webhook : http://127.0.0.1:$WEBHOOK_PORT"
echo " Admin   : http://127.0.0.1:$WEBHOOK_PORT/admin   (login email+password dari .env)"
echo " Proxy   : http://127.0.0.1:$PROXY_PORT           (auto-start oleh bot)"
echo "============================================"
echo "Tekan Ctrl+C untuk menghentikan semuanya."
echo ""

# ── Jalankan bot di process-group sendiri ───────────────────
# cd ke BOT_DIR supaya path relatif (mis. ../proxy.py, ../accounts.txt) benar,
# TAPI panggil dengan path absolut supaya _kill_project (pgrep -f) presisi.
cd "$BOT_DIR"
set -m                       # job control: background job dapat process-group sendiri
python3 "$BOT_DIR/main.py" &
BOT_PID=$!
BOT_PGID="$(ps -o pgid= "$BOT_PID" 2>/dev/null | tr -d ' ')"

wait "$BOT_PID" 2>/dev/null || true
echo "Proses bot berhenti."

"""
client_config.py — Konfigurasi alamat SERVER untuk aplikasi desktop LLMora
(app.py = client user, admin_app.py = panel admin).

Aplikasi desktop berjalan di mesin USER/ADMIN, BUKAN di VPS, jadi tidak bisa
membaca .env milik server. Karena itu alamat server dibaca berlapis:

    1. Environment variable  LLMORA_SERVER_URL       (prioritas tertinggi; utk dev)
    2. File config.json      {"server_url": "..."}    (ganti URL tanpa rebuild)
    3. Default bake-in        _DEFAULT_SERVER_URL      (nilai pabrik saat build)

Saat deploy ke VPS, pilih salah satu:
  - Ubah _DEFAULT_SERVER_URL di bawah ke domain publik VPS sebelum build, ATAU
  - Sediakan file config.json di samping executable (lihat config.json.example), ATAU
  - Set environment variable LLMORA_SERVER_URL.
"""

import os
import sys
import json

# ⬇️  GANTI ke domain VPS produksi sebelum build distribusi ke user,
#     contoh: "https://api.domainmu.com".
#     Untuk pengembangan lokal, biarkan localhost (webhook default :8080).
_DEFAULT_SERVER_URL = "http://127.0.0.1:8080"

_ENV_VAR = "LLMORA_SERVER_URL"
_CONFIG_FILENAME = "config.json"


def _base_dirs() -> list[str]:
    """Direktori yang dicek untuk config.json (urut prioritas)."""
    dirs = []
    # 1. Direktori executable (saat di-bundle PyInstaller)
    if getattr(sys, "frozen", False):
        dirs.append(os.path.dirname(sys.executable))
    # 2. Direktori file skrip ini
    dirs.append(os.path.dirname(os.path.abspath(__file__)))
    # 3. Current working directory
    dirs.append(os.getcwd())

    seen, out = set(), []
    for d in dirs:
        if d and d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _from_config_json() -> str:
    for d in _base_dirs():
        path = os.path.join(d, _CONFIG_FILENAME)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f) or {}
                url = (data.get("server_url") or "").strip()
                if url:
                    return url
            except Exception:
                # config.json rusak -> abaikan, lanjut ke default
                pass
    return ""


def get_server_url() -> str:
    """URL dasar server (tanpa trailing slash). Berlapis: env > config.json > default."""
    url = (os.getenv(_ENV_VAR) or "").strip()      # 1. ENV
    if not url:
        url = _from_config_json()                  # 2. config.json
    if not url:
        url = _DEFAULT_SERVER_URL                   # 3. default bake-in
    return url.rstrip("/")


def get_activation_url() -> str:
    """Endpoint aktivasi lisensi (POST license_key + hwid)."""
    return f"{get_server_url()}/api/activate"


def get_admin_api_base() -> str:
    """Base URL admin API (untuk admin_app.py)."""
    return f"{get_server_url()}/api/admin"

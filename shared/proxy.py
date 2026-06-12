#!/usr/bin/env python3
"""
Zenmux API Proxy Server (FastAPI + httpx) dengan AUTO-LOGIN + AUTO-RENEW.

Proxy OpenAI-compatible untuk Zenmux. Cocok untuk Cline / Roocode / OpenCode.

Konsep RENEW (cukup 1 email pun bisa):
  - Saat upstream balas 402 (kuota HABIS):
      1) DELETE akun via API (/api/account/delete) pakai ctoken aktif.
      2) Kalau delete SUKSES   -> login ulang email sama -> ambil cookie -> retry.
      3) Kalau delete ERROR    -> login ulang dulu (ambil cookie/ctoken fresh),
                                  lalu DELETE lagi sampai sukses, baru retry.
     => email sama, quota ke-reset/fresh.
  - Saat upstream balas 401 / 5xx (mis. 502) -> login ulang -> ambil cookie -> retry.

Kalau ada banyak akun di accounts.txt, akun di-pakai secara cyclic (berputar),
tapi 1 akun saja sudah cukup karena di-renew lewat delete+relogin.

Cara pakai:
    python proxy.py
    python proxy.py --port 8080
    python proxy.py --accounts accounts.txt

Format accounts.txt (1 akun per baris):
    email@gmail.com|password
"""

import os
import json
import uuid
import time
import asyncio
import logging
import argparse
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse


import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from playwright.async_api import async_playwright, BrowserContext, Page, Playwright, Error as PlaywrightError


# ============================================================
#  Logging
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("zenmux-proxy")


# ============================================================
#  Konfigurasi
# ============================================================
ZENMUX_API_URL = "https://zenmux.ai/api/v1/chat/completions"
ZENMUX_DELETE_URL = "https://zenmux.ai/api/account/delete"
ZENMUX_URL = "https://zenmux.ai/"
ZENMUX_AUTH_URL = "https://zenmux.ai/api/login/auth/google"
ZENMUX_AUTH_CALLBACK_URL = "https://zenmux.ai/api/login/auth/google/callback"

# Base headers — shared antara chat & delete requests
_BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
    ),
    "Accept-Encoding": "gzip, deflate, br, zstd",
    "Content-Type": "application/json",
    "sec-ch-ua-platform": '"Windows"',
    "sec-ch-ua": '"Chromium";v="148", "Google Chrome";v="148", "Not/A)Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "origin": "https://zenmux.ai",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
    "accept-language": "en-US,en;q=0.9",
    "priority": "u=1, i",
}

ZENMUX_HEADERS = {
    **_BASE_HEADERS,
    "x-zenmux-apikey-source": "subscription",
    "x-zenmux-accept-processing": "true, true",
    "referer": "https://zenmux.ai/platform/chat?chatId=newChat",
}

# Header khusus untuk delete account (referer ke halaman subscription)
DELETE_HEADERS = {
    **_BASE_HEADERS,
    "Accept": "application/json, text/plain, */*",
    "x-api-version": "2026-04-20",
    "referer": "https://zenmux.ai/platform/subscription",
}

# Urutan cookie mulai dari locale
COOKIE_ORDER = [
    "locale", "_ga", "receive-cookie-deprecation", "__stripe_mid",
    "ctoken", "__stripe_sid", "_gcl_au", "sessionId", "sessionId.sig",
    "acw_tc", "_ga_PV8J0P36S8",
]

# Cookies KOSONG di awal. WAJIB diisi lewat auto-login sebelum melayani request.
ZENMUX_COOKIES = ""

# CATATAN: Cache cookie ke DISK (zenmux_cookies.json) SUDAH DIHAPUS.
# Alasannya: cookie sesi Zenmux berumur SANGAT pendek, jadi menyimpannya ke disk
# justru sering bikin proxy start dengan cookie BASI -> langsung kena 302/401.
# Persistensi yang kita andalkan sekarang HANYA profil Chrome (chrome_profile/):
# sesi Google tersimpan di sana, sehingga login berikutnya cukup reuse sesi
# profil (klik akun/consent) TANPA ketik ulang email/password.



DEFAULT_MODEL = "anthropic/claude-opus-4.8:amazon-bedrock"

MODEL_MAP = {
    "claude-opus-4.8": "anthropic/claude-opus-4.8:amazon-bedrock",
}

REQUEST_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=30.0)

# Timing constants (detik) — dioptimasi untuk kecepatan
PAGE_LOAD_BUFFER = 0.5        # buffer ekstra setelah page load complete (dikurangi)
PAGE_LOAD_TIMEOUT = 3         # max tunggu document.readyState == complete (dikurangi)
NETWORK_IDLE_WAIT = 0.2       # tunggu network idle setelah page load (dikurangi)
GOOGLE_REDIRECT_WAIT = 1.5    # tunggu redirect ke Google OAuth
POST_LOGIN_WAIT = 1.5         # tunggu setelah klik Next (password)
CLICK_DELAY = 0.2             # delay setelah klik tombol Sign In
TAB_SEARCH_INTERVAL = 0.3     # interval cari tab Google
ELEMENT_INNER_TIMEOUT = 0.3   # timeout per-selector dalam _find_element_any
CTOKEN_POLL_INTERVAL = 1      # interval poll cookie ctoken (fallback)
CTOKEN_POLL_ROUNDS = 5        # berapa kali poll ctoken (dikurangi, CDP jadi utama)

# Polling cookie DINAMIS: tunggu sampai set cookie lengkap & stabil,
# bukan berdasarkan durasi tetap. Ini mencegah 302 akibat cookie setengah jadi.
COOKIE_POLL_INTERVAL = 0.25   # interval poll cepat saat menunggu cookie (detik)
# Set cookie WAJIB ada agar sesi dianggap valid. ctoken + sessionId adalah
# kombinasi minimum sesi; KEDUANYA harus ada (bukan salah satu) supaya request
# ke Zenmux tidak di-redirect (302) karena cookie masih setengah jadi.
# Catatan: sessionId.sig sengaja TIDAK diwajibkan agar tidak menggagalkan login
# bila kebetulan belum/tidak terbaca; tapi tetap ikut tersimpan kalau muncul.
REQUIRED_COOKIES = {"ctoken", "sessionId"}
# Berapa kali pembacaan berturut-turut harus identik agar cookie dianggap "stabil"
# (memastikan JS/XHR sudah selesai menulis semua cookie, tidak ada yang berubah lagi).
COOKIE_STABLE_READS = 3
# Berapa kali login diulang kalau cookie belum lengkap/gagal. Membuat login
# "sampai dapat" — bukan menyerah setelah 1 percobaan (cegah proxy start tanpa sesi).
LOGIN_MAX_ATTEMPTS = 3
LOGIN_RETRY_DELAY = 2.0       # jeda antar percobaan login (detik)
RETRY_BASE_DELAY = 0.5        # base delay untuk exponential backoff (detik)
RETRY_MAX_DELAY = 8.0         # max delay untuk backoff
MAX_RETRIES = 3               # max retry saat upstream error

# Khusus 429 (rate limit): butuh jeda lebih panjang karena upstream
# membatasi frekuensi request. Backoff dimulai lebih besar & cap lebih tinggi.
RATE_LIMIT_BASE_DELAY = 3.0   # base delay backoff untuk 429 (detik)
RATE_LIMIT_MAX_DELAY = 30.0   # max delay backoff untuk 429
RATE_LIMIT_MAX_RETRIES = 5    # max retry khusus 429 (lebih banyak dari error biasa)

# Max waktu tunggu cookie ctoken muncul setelah Google login
COOKIE_WAIT_TIMEOUT = 50      # max detik tunggu cookies muncul di browser



# Auto-login WAJIB saat start.
# HEADLESS mengatur apakah browser nodriver berjalan tanpa GUI:
#   - False  -> browser TERLIHAT. DISARANKAN, karena Google OAuth sering
#               memblokir / memicu CAPTCHA pada browser headless.
#   - True   -> browser TERSEMBUNYI. Lebih ringan, tapi login Google bisa GAGAL.
HEADLESS = False

# User-Agent realistis untuk browser (dipakai juga saat headless supaya
# Google OAuth tidak langsung mendeteksi sebagai bot/headless).
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)

# Profil Chrome PERSISTEN: dengan menyimpan user-data-dir di satu folder tetap,
# sesi login Google (cookie/akun) ikut tersimpan di profil ini. Jadi setelah
# sekali login Google, OAuth berikutnya tidak perlu ketik email/password lagi
# (Google langsung "remember" akun di profil ini). Folder dibuat di samping
# file ini supaya tidak berserakan di temp.
CHROME_PROFILE_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "chrome_profile"
)
# Set False kalau ingin kembali ke perilaku lama (temp profile sekali pakai).
USE_PERSISTENT_PROFILE = True

# JANGAN langsung ambil cookie sesi zenmux yang tersimpan di profil.
# Sesuai permintaan: SELALU lakukan alur LOGIN (Google OAuth) dulu, lalu pada
# halaman Google pilih AKUN yang SUDAH login di profil (account chooser) —
# bukan main pintas dengan menyalin cookie sesi lama (yang sering sudah basi
# -> 302/401). Set True = selalu login; False = boleh reuse cookie sesi lama.
SKIP_DIRECT_COOKIE_GRAB = True




ACCOUNTS_FILE = "accounts.txt"
ACCOUNTS: List[Tuple[str, str]] = []
ACCOUNT_INDEX = 0                 # index akun yang SEDANG dipakai (cyclic)
ACTIVE_ACCOUNT: Optional[Tuple[str, str]] = None  # (email, password) aktif sekarang
COOKIES_LOCK = threading.Lock()
LOGIN_LOCK = threading.Lock()     # cegah login paralel (browser bentrok)

# Profil Chrome PERSISTEN: sesi login Google ikut tersimpan di folder profil,
# jadi setelah sekali login Google tidak perlu ketik email/password lagi.

# Lock global proses: pastikan TIDAK ada dua _start_browser jalan barengan
# memakai folder profil yang SAMA. Satu user-data-dir hanya boleh dipakai
# oleh SATU Chrome dalam satu waktu (kalau tidak -> SingletonLock crash).
_BROWSER_PROFILE_LOCK = threading.Lock()


def _cleanup_profile_locks() -> None:
    """
    Hapus file lock sisa milik Chrome di folder profil.

    PENTING (penyebab critical error): kalau Chrome sebelumnya crash / di-kill
    tanpa sempat melepas lock, file SingletonLock/SingletonCookie/SingletonSocket
    tertinggal. Chrome berikutnya yang memakai user-data-dir SAMA akan menolak
    start ("profile is already in use") atau hang. Maka sebelum start, kita
    bersihkan lock yang basi ini.
    """
    lock_names = ["SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"]
    for name in lock_names:
        path = os.path.join(CHROME_PROFILE_DIR, name)
        try:
            if os.path.islink(path) or os.path.exists(path):
                os.remove(path)
                logger.info("[BROWSER] Lock sisa dihapus: %s", name)
        except Exception as e:
            # Kalau gagal hapus (mis. masih dipakai proses lain), jangan fatal.
            logger.warning("[BROWSER] Tidak bisa hapus lock %s: %s", name, e)


def _consolidate_to_default() -> None:
    """
    Pastikan folder profil HANYA punya SATU profil: "Default".

    Penyebab Google login "tidak tersimpan / minta login lagi": nodriver kadang
    membuat profil baru ("Profile 1", "Profile 2", ...) sehingga login Google
    tersimpan di profil yang BERBEDA dari yang kita buka berikutnya (kita selalu
    paksa "Default"). Akibatnya sesi Google seolah hilang & muncul profile picker.

    Maka sebelum start, kita HAPUS semua folder profil selain "Default" supaya
    login Google selalu konsisten tersimpan & dipakai dari profil "Default".
    """
    import shutil
    try:
        if not os.path.isdir(CHROME_PROFILE_DIR):
            return
        for name in os.listdir(CHROME_PROFILE_DIR):
            full = os.path.join(CHROME_PROFILE_DIR, name)
            # Hanya proses folder profil pengguna: "Profile 1", "Profile 2", dst.
            if os.path.isdir(full) and name.lower().startswith("profile "):
                try:
                    shutil.rmtree(full, ignore_errors=True)
                    logger.info("[BROWSER] Profil liar dihapus (konsolidasi): %s", name)
                except Exception as e:
                    logger.warning("[BROWSER] Gagal hapus profil %s: %s", name, e)
    except Exception as e:
        logger.warning("[BROWSER] Konsolidasi profil gagal: %s", e)


def _disable_profile_picker() -> None:
    """
    Patch file 'Local State' Chrome supaya TIDAK menampilkan profile picker
    ("Who's using Chrome?") saat startup, DAN pastikan hanya profil "Default"
    yang terdaftar (info_cache) supaya Chrome langsung membukanya.
    """
    local_state_path = os.path.join(CHROME_PROFILE_DIR, "Local State")
    try:
        data: Dict[str, Any] = {}
        if os.path.exists(local_state_path):
            with open(local_state_path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}

        browser_section = data.setdefault("browser", {})
        browser_section["show_profile_picker_on_startup"] = False

        profile_section = data.setdefault("profile", {})
        profile_section["last_used"] = "Default"
        # Daftar profil HANYA "Default" -> Chrome tidak menampilkan picker.
        profile_section["profiles_order"] = ["Default"]
        info_cache = profile_section.get("info_cache")
        if isinstance(info_cache, dict):
            # Buang entri profil selain Default dari cache.
            for key in list(info_cache.keys()):
                if key != "Default":
                    info_cache.pop(key, None)

        with open(local_state_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        logger.info("[BROWSER] Profile picker dimatikan & profil dikunci ke Default.")
    except Exception as e:
        logger.warning("[BROWSER] Gagal mematikan profile picker: %s", e)


class PlaywrightBrowser:
    def __init__(self, p, context):
        self.p = p
        self.context = context

    @property
    def tabs(self):
        return self.context.pages

    async def get(self, url):
        if not self.tabs:
            page = await self.context.new_page()
        else:
            page = self.tabs[0]
        await page.goto(url, wait_until="commit")
        return page

    async def stop(self):
        try:
            await self.context.close()
            await self.p.stop()
        except Exception:
            pass

async def _start_browser():
    browser_args = [
        "--window-size=1280,800",
        "--start-maximized",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
        "--disable-gpu",
    ]

    p = await async_playwright().start()

    if not USE_PERSISTENT_PROFILE:
        browser = await p.chromium.launch(headless=HEADLESS, channel="chrome", args=browser_args, ignore_default_args=["--enable-automation", "--no-first-run"])
        context = await browser.new_context(user_agent=BROWSER_UA)
        await context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        return PlaywrightBrowser(p, context)

    with _BROWSER_PROFILE_LOCK:
        try:
            os.makedirs(CHROME_PROFILE_DIR, exist_ok=True)
            _cleanup_profile_locks()
            _consolidate_to_default()
            _disable_profile_picker()
            logger.info("[BROWSER] Pakai profil Chrome PERSISTEN: %s", CHROME_PROFILE_DIR)
            context = await p.chromium.launch_persistent_context(
                user_data_dir=CHROME_PROFILE_DIR,
                headless=HEADLESS,
                channel="chrome",
                args=browser_args,
                user_agent=BROWSER_UA,
                viewport={"width": 1280, "height": 800},
                ignore_default_args=["--enable-automation", "--no-first-run"]
            )
            await context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            return PlaywrightBrowser(p, context)
        except Exception as e:
            logger.error(
                "[BROWSER] GAGAL start dengan profil persisten (%s). "
                "Fallback ke temp profile sekali pakai.", e
            )

    browser = await p.chromium.launch(headless=HEADLESS, args=browser_args)
    context = await browser.new_context(user_agent=BROWSER_UA)
    return PlaywrightBrowser(p, context)




def _cookies_complete(cmap: Dict[str, str], old_ctoken: Optional[str] = None) -> bool:
    """
    True kalau SEMUA cookie wajib (REQUIRED_COOKIES) sudah ada & non-kosong.
    Kalau old_ctoken diberikan, pastikan ctoken yang baru BERBEDA dari yang lama.
    Ini syarat agar sesi valid -> tidak kena 302 (redirect ke error page).
    """
    if not all(cmap.get(name) for name in REQUIRED_COOKIES):
        return False
    if old_ctoken and cmap.get("ctoken") == old_ctoken:
        return False
    return True


async def _wait_for_cookies(browser, timeout: int = 30, old_ctoken: Optional[str] = None) -> Optional[Dict[str, str]]:
    """
    Tunggu sampai SET cookie LENGKAP & STABIL muncul di browser.

    Berbeda dari versi lama yang langsung return begitu ctoken ATAU sessionId
    muncul (sering menyebabkan 302 karena cookie masih setengah jadi), versi ini
    DINAMIS berbasis KONDISI, bukan durasi:

      1. Tunggu redirect ke zenmux.ai (sambil cek apakah cookie sudah lengkap).
      2. Tunggu halaman zenmux.ai ter-load penuh.
      3. Poll cepat sampai REQUIRED_COOKIES lengkap DAN nilainya tidak berubah
         lagi selama COOKIE_STABLE_READS pembacaan berturut-turut (artinya
         JS/XHR sudah selesai menulis semua cookie).

    `timeout` hanya berfungsi sebagai SAFETY NET (batas atas), bukan penentu
    kapan cookie dianggap siap. Begitu cookie lengkap & stabil -> langsung return,
    seberapa cepat pun itu terjadi.
    """
    end = time.time() + timeout

    # --- Step 1: Tunggu redirect ke zenmux.ai ---
    logger.info("[LOGIN] Menunggu redirect ke zenmux.ai (max %ds)...", timeout)
    zenmux_tab = None
    while time.time() < end:
        for t in browser.tabs:
            try:
                url = await t.evaluate("location.href")
                if url and "zenmux.ai" in urlparse(url).netloc:
                    logger.info("[LOGIN] Redirect ke zenmux.ai terdeteksi: %s", url[:100])
                    zenmux_tab = t
                    break
            except Exception:
                continue
        if zenmux_tab:
            break
        await asyncio.sleep(COOKIE_POLL_INTERVAL)

    # --- Step 2: Tunggu page load (kalau sudah redirect) ---
    # PENTING: jangan blok sampai sisa timeout penuh. zenmux.ai itu SPA yang
    # kadang tidak pernah lapor readyState=complete cepat, sehingga blocking
    # lama bisa bikin websocket CDP mati ("no close frame received"). Cukup
    # tunggu sebentar (PAGE_LOAD_TIMEOUT), lalu lanjut poll cookie.
    if zenmux_tab:
        short = min(PAGE_LOAD_TIMEOUT, max(1, int(end - time.time())))
        logger.info("[LOGIN] Menunggu zenmux.ai ter-load (max %ds)...", short)
        await _wait_page_load(zenmux_tab, "post-oauth", timeout=short)

    # --- Step 3: Poll DINAMIS sampai cookie LENGKAP, STABIL & AVATAR MUNCUL ---
    logger.info("[LOGIN] Menunggu cookie lengkap, stabil & avatar (wajib=%s)...",
                sorted(REQUIRED_COOKIES))
    last_snapshot: Optional[str] = None
    stable_count = 0
    poll_interval = 0.1
    while time.time() < end:
        cmap = await _get_cookie_map(browser)
        try:
            is_avatar = await zenmux_tab.evaluate("!!document.querySelector('.ant-avatar')") if zenmux_tab else False
        except Exception:
            is_avatar = False

        if _cookies_complete(cmap, old_ctoken) and is_avatar:
            # Snapshot nilai cookie wajib untuk deteksi perubahan antar-poll.
            snapshot = "|".join(f"{n}={cmap.get(n)}" for n in sorted(REQUIRED_COOKIES))
            if snapshot == last_snapshot:
                stable_count += 1
                if stable_count >= COOKIE_STABLE_READS:
                    logger.info("[LOGIN] Cookie LENGKAP & VALID (Avatar)! keys=%s",
                                list(cmap.keys()))
                    return cmap
            else:
                # Nilai masih berubah -> reset hitungan stabil.
                stable_count = 1
                last_snapshot = snapshot
        else:
            # Belum lengkap atau avatar belum muncul -> reset penstabilan.
            stable_count = 0
            last_snapshot = None

        await asyncio.sleep(poll_interval)
        poll_interval = min(1.0, poll_interval * 1.5)

    # Safety net: timeout. Kalau minimal ctoken sudah ada, kembalikan apa adanya
    # supaya tidak menggagalkan login total; kalau tidak, return None.
    cmap = await _get_cookie_map(browser)
    if cmap.get("ctoken"):
        logger.warning(
            "[LOGIN] Timeout %ds tapi cookie wajib belum lengkap/stabil. "
            "Pakai yang ada (keys=%s)", timeout, list(cmap.keys()))
        return cmap

    logger.warning("[LOGIN] Timeout menunggu cookies setelah %ds (ctoken tidak ada)", timeout)
    return None


# Berapa kali coba (delete<->login) saat renew kalau delete gagal
RENEW_MAX_TRIES = 3

# Field yang SELALU di-override oleh proxy (tidak diteruskan dari client)
_CORE_FIELDS = {"model", "max_tokens", "messages", "stream", "reasoning", "stream_options"}

# Field yang TIDAK boleh diteruskan ke Zenmux (internal OpenAI client, bukan API params)
_SKIP_FIELDS = {
    "api_key", "organization", "base_url", "timeout", "extra_headers",
}


# ============================================================
#  HTTP Client (httpx — thread-safe, connection pooling)
# ============================================================
_HTTP_CLIENT: Optional[httpx.Client] = None
_HTTP_CLIENT_LOCK = threading.Lock()


def get_client() -> httpx.Client:
    """Ambil shared httpx client (thread-safe, lazy singleton)."""
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        # Double-checked locking: cegah dua thread membuat client sekaligus
        # (yang bisa membuat connection pool ganda & kebocoran resource).
        with _HTTP_CLIENT_LOCK:
            if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
                _HTTP_CLIENT = httpx.Client(
                    http2=True,
                    follow_redirects=False,
                    timeout=REQUEST_TIMEOUT,
                )
    return _HTTP_CLIENT



# ============================================================
#  Helper umum
# ============================================================
def resolve_model(name: Optional[str]) -> str:
    if not name:
        return DEFAULT_MODEL
    return MODEL_MAP.get(name, name)


def build_zenmux_payload(client_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Bangun payload untuk Zenmux. Forward parameter dari client
    KECUALI tools/tool_choice (Zenmux tidak support native function calling).
    Roo/Cline akan otomatis fallback ke XML-based tool calling.
    """
    payload: Dict[str, Any] = {
        "model": resolve_model(client_data.get("model")),
        "max_tokens": client_data.get("max_tokens", 1000000),
        "messages": client_data.get("messages", []),
        "stream": bool(client_data.get("stream", True)),
        "reasoning": {"enabled": True},
    }
    if payload["stream"]:
        payload["stream_options"] = {"include_usage": False}

    # Teruskan parameter dari client yang bukan core/skip fields
    # Ini termasuk: temperature, top_p, top_k, presence_penalty,
    # frequency_penalty, stop, response_format, system, seed, dll.
    # TIDAK termasuk: tools, tool_choice (Zenmux tidak support)
    for key, value in client_data.items():
        if key not in _CORE_FIELDS and key not in _SKIP_FIELDS and value is not None:
            payload[key] = value

    # Log parameter tambahan yang diteruskan (untuk debugging)
    extra_keys = [k for k in payload if k not in _CORE_FIELDS and k != "stream_options"]
    if extra_keys:
        logger.info("Payload extra params forwarded: %s", extra_keys)

    return payload


_CACHED_HEADERS: Optional[Dict[str, str]] = None
_CACHED_COOKIES: str = ""

def build_headers() -> Dict[str, str]:
    global _CACHED_HEADERS, _CACHED_COOKIES
    with COOKIES_LOCK:
        current_cookies = ZENMUX_COOKIES

    if _CACHED_HEADERS is None or _CACHED_COOKIES != current_cookies:
        _CACHED_HEADERS = ZENMUX_HEADERS.copy()
        _CACHED_HEADERS["Cookie"] = current_cookies
        _CACHED_COOKIES = current_cookies

    headers = _CACHED_HEADERS.copy()
    headers["chat-request-id"] = uuid.uuid4().hex
    return headers


def warmup_client() -> None:
    """
    Lakukan 1x GET ke zenmux.ai supaya connection pool sudah terbuka
    sebelum API call pertama.
    """
    try:
        logger.info("[WARMUP] GET %s ...", ZENMUX_URL)
        resp = get_client().get(ZENMUX_URL, headers=_BASE_HEADERS)
        logger.info(
            "[WARMUP] status=%s server=%s cf-ray=%s",
            resp.status_code,
            resp.headers.get("server", "?"),
            resp.headers.get("cf-ray", "?"),
        )
    except Exception as e:
        logger.warning("[WARMUP] Error (non-fatal): %s", e)


def error_response(status_code: int, message: str, error_type: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": error_type, "code": status_code}},
    )


def has_cookies() -> bool:
    with COOKIES_LOCK:
        return bool(ZENMUX_COOKIES) and "ctoken=" in ZENMUX_COOKIES


# ============================================================
#  Akun & cookie management
# ============================================================
def load_accounts(path: str) -> List[Tuple[str, str]]:
    accounts: List[Tuple[str, str]] = []
    if not os.path.exists(path):
        return accounts
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line:
                email, pwd = line.split("|", 1)
            elif ":" in line:
                email, pwd = line.split(":", 1)
            else:
                continue
            accounts.append((email.strip(), pwd.strip()))
    return accounts


def order_cookies(cookie_map: Dict[str, str]) -> str:
    parts: List[str] = []
    used = set()
    for name in COOKIE_ORDER:
        if name in cookie_map:
            parts.append(f"{name}={cookie_map[name]}")
            used.add(name)
    for name, val in cookie_map.items():
        if name not in used:
            parts.append(f"{name}={val}")
    return "; ".join(parts)


# CATATAN: save_cookies_to_disk() & load_cookies_from_disk() SUDAH DIHAPUS.
# Cookie sesi Zenmux berumur sangat pendek, jadi caching ke disk justru
# bikin cookie basi -> 302/401. Persistensi diandalkan dari profil Chrome saja.


def set_cookies(cookie_str: str) -> None:
    global ZENMUX_COOKIES
    with COOKIES_LOCK:
        ZENMUX_COOKIES = cookie_str
    # Cookie hanya disimpan di MEMORI (tidak ke disk). Profil Chrome persisten
    # yang menjaga sesi Google supaya tidak perlu login ulang.




def get_ctoken(cookie_str: Optional[str] = None) -> Optional[str]:
    """Ambil nilai ctoken dari cookies aktif (atau cookie_str yang diberikan)."""
    if cookie_str is None:
        with COOKIES_LOCK:
            cookie_str = ZENMUX_COOKIES
    for part in cookie_str.split(";"):
        part = part.strip()
        if part.startswith("ctoken="):
            return part[len("ctoken="):]
    return None


def log_upstream_error(status_code: int, body_text: str) -> None:
    """Tampilkan detail error dari upstream supaya tahu penyebabnya kenapa."""
    message = body_text
    try:
        parsed = json.loads(body_text)
        # Format umum Zenmux: {"success": false, "message": "Unauthorized", "data": null}
        if isinstance(parsed, dict):
            if parsed.get("message"):
                message = parsed.get("message")
            elif isinstance(parsed.get("error"), dict):
                message = parsed["error"].get("message") or body_text
            elif parsed.get("error"):
                message = parsed.get("error")
    except Exception:
        pass
    logger.warning(
        "Upstream error %s -> %s | raw: %s",
        status_code, message, (body_text or "")[:300],
    )


# ============================================================
#  DELETE ACCOUNT (via API) -> untuk RENEW quota
# ============================================================
def delete_account() -> bool:
    """
    Hapus akun yang SEDANG aktif via API /api/account/delete.
    Memakai ctoken + cookies aktif sekarang.

    Return True kalau delete SUKSES (2xx), False kalau ERROR.
    """
    with COOKIES_LOCK:
        cookies = ZENMUX_COOKIES
    ctoken = get_ctoken(cookies)
    if not ctoken:
        logger.warning("delete_account: ctoken tidak ada -> delete dianggap ERROR")
        return False

    headers = DELETE_HEADERS.copy()
    headers["Cookie"] = cookies

    try:
        logger.info("DELETE akun (renew) ... ctoken=%s", ctoken[:20])
        resp = get_client().post(
            ZENMUX_DELETE_URL,
            params={"ctoken": ctoken},
            content=json.dumps({"confirmation": "DELETE"}),
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        logger.info(
            "Delete status: %s | body: %s",
            resp.status_code, (resp.text or "")[:200],
        )
        if 200 <= resp.status_code < 300:
            logger.info("DELETE SUKSES.")
            return True
        logger.warning("DELETE ERROR (status %s).", resp.status_code)
        return False
    except Exception as e:
        logger.error("delete_account error: %s", e)
        return False


# ============================================================
#  nodriver auto-login (terlihat / headless sesuai konstanta HEADLESS)
#  FAST FLOW: HTTP API → Google OAuth langsung → intercept callback
# ============================================================
async def _find_element_any(tab, selectors: List[str], timeout: int = 15):
    end = time.time() + timeout
    while time.time() < end:
        for sel in selectors:
            if time.time() >= end:
                break
            try:
                if sel.startswith("text:"):
                    text = sel[5:]
                    locator = tab.get_by_text(text, exact=False).first
                else:
                    locator = tab.locator(sel).first
                
                if await locator.count() > 0 and await locator.is_visible():
                    return locator
            except Exception:
                continue
        await asyncio.sleep(0.5)
    return None


async def _get_cookie_map(browser) -> Dict[str, str]:
    cookies = await browser.context.cookies()
    cookie_map: Dict[str, str] = {}
    for c in cookies:
        domain = c.get("domain", "").lstrip(".")
        if "zenmux.ai" in domain:
            cookie_map[c["name"]] = c["value"]
    return cookie_map


def _get_google_oauth_url() -> Optional[str]:
    """
    Panggil API Zenmux untuk dapat Google OAuth redirect URL.
    SKIP membuka browser ke zenmux.ai → langsung dapat URL Google.
    """
    try:
        logger.info("[FAST] GET %s ...", ZENMUX_AUTH_URL)
        resp = get_client().get(
            ZENMUX_AUTH_URL,
            headers=_BASE_HEADERS,
            timeout=httpx.Timeout(30.0),
            follow_redirects=False,
        )
        if resp.status_code == 200:
            data = resp.json()
            if data.get("success") and data.get("data"):
                url = data["data"]
                logger.info("[FAST] Google OAuth URL didapat: %s...", url[:80])
                return url
        # Kadang server langsung redirect (302)
        if resp.status_code in (301, 302, 303, 307, 308):
            url = resp.headers.get("Location", "")
            if "accounts.google.com" in url:
                logger.info("[FAST] Google OAuth URL (redirect): %s...", url[:80])
                return url
        logger.warning("[FAST] Gagal dapat OAuth URL: status=%s body=%s",
                       resp.status_code, (resp.text or "")[:200])
    except Exception as e:
        logger.warning("[FAST] Error get OAuth URL: %s", e)
    return None


def _exchange_callback_for_cookies(code: str, state: str) -> Optional[str]:
    """
    Tukar OAuth code + state ke session cookies via API callback.
    Return cookie string atau None.
    """
    try:
        logger.info("[FAST] Exchange code→cookies via callback API...")
        resp = get_client().get(
            ZENMUX_AUTH_CALLBACK_URL,
            params={"code": code, "state": state},
            headers=_BASE_HEADERS,
            timeout=httpx.Timeout(30.0),
            follow_redirects=True,
        )
        # Extract cookies dari response (httpx Cookies is dict-like)
        cookie_map: Dict[str, str] = {}

        # Cek Set-Cookie dari semua response history (redirects)
        for hist_resp in resp.history:
            for name, value in hist_resp.cookies.items():
                cookie_map[name] = value
        # Cookies dari final response
        for name, value in resp.cookies.items():
            cookie_map[name] = value

        if cookie_map.get("sessionId") or cookie_map.get("ctoken"):
            cookie_str = order_cookies(cookie_map)
            logger.info("[FAST] Cookies didapat via callback: %s...", cookie_str[:60])
            return cookie_str

        logger.warning("[FAST] Callback tidak return session cookies. status=%s",
                       resp.status_code)
    except Exception as e:
        logger.warning("[FAST] Error exchange callback: %s", e)
    return None


async def _fill_input_js(tab, element, value: str, label: str = "input") -> bool:
    try:
        await element.click()
        await element.fill(value)
        logger.info("[LOGIN] %s berhasil terisi (%d chars)", label, len(value))
        return True
    except Exception as e:
        logger.warning("[LOGIN] %s error: %s, fallback ke press_sequentially...", label, e)
        try:
            await element.press_sequentially(value)
            await asyncio.sleep(0.3)
            return True
        except Exception as e2:
            logger.error("[LOGIN] %s press_sequentially juga gagal: %s", label, e2)
            return False


async def _already_authenticated(tab) -> bool:
    """
    True kalau halaman OAuth sudah TIDAK di accounts.google.com lagi
    (artinya Google sudah ingat akun di profil persisten -> langsung redirect
    balik ke zenmux.ai tanpa perlu isi email/password).
    """
    try:
        url = await tab.evaluate("location.href")
        if url and "accounts.google.com" not in url:
            logger.info("[LOGIN] Sudah terautentikasi (URL: %s), skip isi form.", url[:80])
            return True
    except Exception:
        pass
    return False


async def _detect_oauth_state(tab) -> str:
    """
    Deteksi DINAMIS: halaman OAuth Google saat ini sedang menampilkan apa?

    Karena alurnya sangat dinamis (kadang langsung login, kadang pilih akun,
    kadang minta password saja, kadang minta email+password), kita TIDAK
    mengasumsikan urutan. Cukup tanya "sekarang lagi di layar apa?" lalu
    bereaksi sesuai.

    Return salah satu:
      - "authenticated" : sudah keluar dari accounts.google.com (login sukses /
                          redirect balik ke zenmux.ai).
      - "chooser"       : halaman "Pilih akun" (ada tile akun yang sudah login).
      - "password"      : field password terlihat (akun sudah dipilih).
      - "email"         : field email terlihat (perlu ketik email).
      - "consent"       : layar persetujuan OAuth (tombol Continue/Allow).
      - "unknown"       : belum jelas (masih loading / transisi).
    """
    # 1) Sudah keluar dari accounts.google.com = sudah login.
    try:
        url = await tab.evaluate("location.href")
        if url and "accounts.google.com" not in url:
            return "authenticated"
    except Exception:
        try:
            url = tab.url
            if url and "accounts.google.com" not in url:
                return "authenticated"
        except Exception:
            pass
        return "unknown"

    # 2) Tanya DOM via 1x JS: prioritas password > chooser > consent > email.
    try:
        js = r"""
        (() => {
            const vis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            // password field?
            const pwd = document.querySelector(
                'input[type="password"], input[name="Passwd"], input[name="password"]'
            );
            if (vis(pwd)) return 'password';

            // account chooser? cari tile akun (data-identifier email / teks email)
            const skip = ['use another account','gunakan akun lain','add account',
                          'tambahkan akun','sign in with another'];
            const emailRe = /[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}/;
            let tiles = Array.from(document.querySelectorAll('[data-identifier],[data-email]'));
            for (const n of tiles) {
                const id = (n.getAttribute('data-identifier')||n.getAttribute('data-email')||'').trim();
                const txt = (n.textContent||'').trim().toLowerCase();
                if (id && id.includes('@') && !skip.some(s=>txt.includes(s)) && vis(n)) return 'chooser';
            }
            let links = Array.from(document.querySelectorAll('li,[role="link"],a,div[jsname]'));
            for (const n of links) {
                const txt = (n.textContent||'').trim();
                const low = txt.toLowerCase();
                if (skip.some(s=>low.includes(s))) continue;
                if (emailRe.test(txt) && vis(n)) return 'chooser';
            }

            // email field?
            const em = document.querySelector(
                'input[type="email"], #identifierId, input[name="identifier"]'
            );
            if (vis(em)) return 'email';

            // consent screen?
            const btns = Array.from(document.querySelectorAll(
                'button, [role="button"], #submit_approve_access'
            ));
            for (const b of btns) {
                const t = (b.textContent||'').trim().toLowerCase();
                if (b.id === 'submit_approve_access' ||
                    t === 'continue' || t === 'allow' || t === 'izinkan' ||
                    t === 'lanjutkan' || t.startsWith('continue as')) {
                    if (vis(b)) return 'consent';
                }
            }
            return 'unknown';
        })()
        """
        state = await tab.evaluate(js)
        return str(state) if state else "unknown"
    except Exception:
        return "unknown"


async def _click_chooser_account(tab, preferred_email: str = "") -> bool:
    """
    Klik akun di halaman "Pilih akun". Prioritaskan email yang cocok dengan
    `preferred_email` (kalau diberikan & valid), kalau tidak ambil akun PERTAMA
    yang sudah login. HINDARI baris "Use another account".

    Return True kalau berhasil klik sebuah akun.
    """
    pref = preferred_email if (preferred_email and "@" in preferred_email
                               and preferred_email != "profile@chrome") else ""
    try:
        js = r"""
        (() => {
            const pref = %s;
            const skip = ['use another account','gunakan akun lain','add account',
                          'tambahkan akun','sign in with another'];
            const emailRe = /[A-Za-z0-9._%%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}/;
            const vis = (el) => { const r = el.getBoundingClientRect();
                                  return r.width > 0 && r.height > 0; };

            // Kumpulkan kandidat tile akun (punya email).
            const cands = [];
            const seen = new Set();
            const push = (n, email) => {
                if (!n || seen.has(n)) return; seen.add(n);
                const txt = (n.textContent||'').trim().toLowerCase();
                if (skip.some(s => txt.includes(s))) return;
                if (!vis(n)) return;
                cands.push({ n, email });
            };
            document.querySelectorAll('[data-identifier],[data-email]').forEach(n => {
                const id = (n.getAttribute('data-identifier')||n.getAttribute('data-email')||'').trim();
                if (id && id.includes('@')) push(n, id);
            });
            document.querySelectorAll('li,[role="link"],a,div[jsname]').forEach(n => {
                const m = (n.textContent||'').match(emailRe);
                if (m) push(n, m[0]);
            });

            if (!cands.length) return 'NONE';
            // Prioritas: email yang cocok dgn pref.
            let chosen = null;
            if (pref) chosen = cands.find(c => c.email.toLowerCase() === pref.toLowerCase());
            if (!chosen) chosen = cands[0];
            chosen.n.click();
            return 'CLICKED:' + chosen.email;
        })()
        """ % json.dumps(pref)
        res = await tab.evaluate(js)
        s = str(res)
        if s.startswith("CLICKED"):
            logger.info("[LOGIN] Klik akun chooser -> %s", s)
            return True
        logger.info("[LOGIN] Chooser: tidak ada tile akun yang bisa diklik (%s)", s)
    except Exception as e:
        logger.warning("[LOGIN] _click_chooser_account error: %s", e)
    return False


async def _do_google_login(tab, email: str, password: str, allow_creds: bool = True, browser=None, old_ctoken=None) -> bool:
    """
    LOGIN GOOGLE OAUTH — SMART STATE-MACHINE (dinamis, tanpa asumsi urutan).

    Alur Google OAuth sangat dinamis tergantung sesi profil Chrome:
      - Pernah login & auto-consent -> LANGSUNG redirect ke zenmux.ai.
      - Pernah login -> tampil "Pilih akun" -> klik akun -> (consent / redirect).
      - Pernah pilih akun -> minta PASSWORD saja.
      - Belum pernah -> minta EMAIL lalu PASSWORD.

    Daripada mengikuti langkah kaku (email->password) yang gampang "nyangkut",
    kita LOOP: tiap iterasi cek "layar sekarang apa?" lalu tangani. Ini membuat
    login tahan banting terhadap variasi urutan.

    `allow_creds`:
      - True  : boleh KETIK email+password (login PERTAMA, profil belum ada sesi).
      - False : DILARANG ketik kredensial. Hanya reuse sesi profil (pilih akun /
                consent / sudah login). Dipakai relogin/renew supaya tidak
                memicu deteksi abuse Google.
    """
    deadline = time.time() + 60          # batas total proses login
    email_typed = False                  # cegah ketik email berulang
    password_typed = False               # cegah ketik password berulang
    consent_clicks = 0
    last_state = ""

    while time.time() < deadline:
        if browser:
            try:
                cmap = await _get_cookie_map(browser)
                if _cookies_complete(cmap, old_ctoken):
                    logger.info("[LOGIN] Cookies lengkap terdeteksi saat OAuth state-machine!")
                    return True
            except Exception:
                pass

        state = await _detect_oauth_state(tab)
        if state != last_state:
            logger.info("[LOGIN] State OAuth sekarang: %s", state)
            last_state = state

        # === Sudah login (redirect keluar accounts.google.com) ===
        if state == "authenticated":
            return True

        # === Halaman "Pilih akun" -> klik akun yang SUDAH login ===
        if state == "chooser":
            if await _click_chooser_account(tab, email):
                await asyncio.sleep(2)
            else:
                # Chooser ada tapi tak ada tile valid (mis. hanya "akun lain").
                if not allow_creds:
                    logger.warning("[LOGIN] Chooser tanpa akun cocok & allow_creds=False -> batal.")
                    return False
                # Boleh ketik kredensial: klik "Use another account" untuk masuk
                # ke form email manual.
                other = await _find_element_any(
                    tab, ["text:Use another account", "text:Gunakan akun lain",
                          "text:Add account", "text:Tambahkan akun"], 2
                )
                if other:
                    await other.click()
                    await asyncio.sleep(2)
            continue

        # === Field PASSWORD -> isi password ===
        if state == "password":
            if password_typed:
                # Sudah pernah ketik password tapi masih di sini -> beri waktu.
                await asyncio.sleep(1)
                continue
            if not allow_creds:
                # Akun sudah terpilih (tinggal password). Kalau tidak boleh ketik
                # kredensial (relogin), kita TIDAK isi -> batal supaya tidak abuse.
                logger.warning("[LOGIN] Diminta password tapi allow_creds=False -> batal.")
                return False
            pwd_input = await _find_element_any(
                tab,
                ['input[type="password"]', 'input[name="Passwd"]', 'input[name="password"]'],
                5,
            )
            if pwd_input and await _fill_input_js(tab, pwd_input, password, "password"):
                password_typed = True
                pwd_next = await _find_element_any(
                    tab, ["#passwordNext", "text:Next", "text:Berikutnya"], 5
                )
                if pwd_next:
                    await pwd_next.click()
                    logger.info("Klik Next (password)")
                await asyncio.sleep(POST_LOGIN_WAIT)
            else:
                await asyncio.sleep(1)
            continue

        # === Field EMAIL -> isi email (hanya kalau boleh ketik kredensial) ===
        if state == "email":
            if not allow_creds:
                logger.warning("[LOGIN] Diminta email tapi allow_creds=False -> batal "
                               "(cegah abuse/ban Google).")
                return False
            if email_typed:
                await asyncio.sleep(1)
                continue
            if not email or "@" not in email or email == "profile@chrome":
                logger.warning("[LOGIN] Diminta email tapi email tidak valid (%s) -> batal.", email)
                return False
            email_input = await _find_element_any(
                tab,
                ['input[type="email"]', "#identifierId", 'input[name="identifier"]'],
                5,
            )
            if email_input and await _fill_input_js(tab, email_input, email, "email"):
                email_typed = True
                next_btn = await _find_element_any(
                    tab, ["#identifierNext", "text:Next", "text:Berikutnya"], 5
                )
                if next_btn:
                    await next_btn.click()
                    logger.info("Klik Next (email)")
                await asyncio.sleep(3)
            else:
                await asyncio.sleep(1)
            continue

        # === Layar CONSENT -> klik Continue/Allow ===
        if state == "consent":
            if consent_clicks < 4:
                consent_btn = await _find_element_any(
                    tab,
                    ['#submit_approve_access', 'button[type="submit"]',
                     "text:Continue", "text:Allow", "text:Izinkan", "text:Lanjutkan"],
                    2,
                )
                if consent_btn:
                    logger.info("[LOGIN] Layar consent -> klik 'Continue/Allow'.")
                    try:
                        await consent_btn.click()
                        consent_clicks += 1
                    except Exception as ce:
                        logger.warning("[LOGIN] Gagal klik consent: %s", ce)
                    await asyncio.sleep(2)
            else:
                await asyncio.sleep(1)
            continue

        # === unknown -> masih transisi/loading, tunggu sebentar ===
        await asyncio.sleep(0.7)

    # Timeout: cek terakhir kali apakah sudah login.
    if await _already_authenticated(tab):
        return True
    logger.warning("[LOGIN] Timeout state-machine login (60s) tanpa sukses.")
    return False



async def _wait_page_load(tab, label: str = "", timeout: int = PAGE_LOAD_TIMEOUT) -> bool:
    """
    Tunggu halaman fully loaded (document.readyState == 'complete')
    + extra wait untuk network idle (JS selesai set cookies).
    Return True kalau berhasil load, False kalau timeout.
    """
    tag = f"[WAIT-LOAD {label}]" if label else "[WAIT-LOAD]"
    logger.info("%s Menunggu halaman terload penuh (max %ds)...", tag, timeout)
    try:
        for i in range(timeout):
            try:
                state = await tab.evaluate("document.readyState")
                if state in ("interactive", "complete"):
                    logger.info("%s document.readyState=%s setelah %ds", tag, state, i)
                    # Tunggu network idle: beri waktu JS/XHR selesai set cookies
                    logger.info("%s Menunggu network idle (%ds)...", tag, NETWORK_IDLE_WAIT)
                    await asyncio.sleep(NETWORK_IDLE_WAIT)
                    return True
            except Exception:
                pass
            await asyncio.sleep(1)
    except Exception as e:
        logger.warning("%s Error saat tunggu page load: %s", tag, e)
    logger.warning("%s Timeout setelah %ds (page mungkin belum fully loaded)", tag, timeout)
    # Tetap beri buffer waktu meskipun timeout
    await asyncio.sleep(PAGE_LOAD_BUFFER)
    return False


async def _try_existing_session(browser) -> Optional[Dict[str, str]]:
    """
    Cek apakah PROFIL PERSISTEN sudah punya sesi zenmux.ai yang valid.

    Caranya: buka zenmux.ai (cookie profil otomatis terpakai), lalu cek apakah
    cookie wajib (ctoken + sessionId) sudah ada. Kalau ya -> kita TIDAK perlu
    login Google OAuth sama sekali (langsung pakai cookie tersimpan).

    Return cookie map kalau sesi masih valid, None kalau tidak ada/expired.
    """
    try:
        logger.info("[SESSION] Cek sesi tersimpan di profil (buka zenmux.ai)...")
        tab = await browser.get(ZENMUX_URL)
        await _wait_page_load(tab, "session-check", timeout=PAGE_LOAD_TIMEOUT)

        # Poll singkat: beri waktu cookie ke-load dari profil.
        deadline = time.time() + 6
        while time.time() < deadline:
            cmap = await _get_cookie_map(browser)
            try:
                is_avatar = await tab.evaluate("!!document.querySelector('.ant-avatar')")
            except Exception:
                is_avatar = False

            # HARUS cek visual (avatar). Jika false, cookie yang ada adalah cookie expired/invalid!
            if is_avatar:
                logger.info("[SESSION] Sesi tersimpan VALID! (avatar=True) -> skip OAuth.")
                stable = await _wait_for_cookies(browser, COOKIE_WAIT_TIMEOUT)
                if stable:
                    return stable
                return cmap
            await asyncio.sleep(COOKIE_POLL_INTERVAL)
        logger.info("[SESSION] Tidak ada sesi valid di profil -> perlu login.")
    except Exception as e:
        logger.warning("[SESSION] Error cek sesi tersimpan: %s", e)
    return None


async def _login_one(email: str, password: str, force_fresh: bool = False, old_ctoken: Optional[str] = None, allow_creds: bool = True) -> Optional[str]:

    """
    Login 1 akun lewat Google OAuth (tanpa CDP).

    URUTAN (sesuai temuan log nyata):
      UTAMA  = LEGACY: buka zenmux.ai -> klik "Continue with Google".
               Ini TERBUKTI paling andal: kalau profil Chrome sudah pernah
               login Google, klik tombol itu membuat Google LANGSUNG redirect
               balik ke zenmux.ai dalam keadaan SUDAH login (authenticated),
               tanpa nyangkut di halaman "pilih akun" yang dinamis.
      FALLBACK = FAST: GET /api/login/auth/google -> buka URL OAuth mentah ->
               tangani via state-machine. Dipakai HANYA kalau LEGACY gagal.

    PENTING (cookie pasca-delete): setelah akun di-DELETE (renew), sesi/cookie
    zenmux LAMA sudah TIDAK valid. Maka kita TIDAK pernah memakai cookie lama —
    selalu login OAuth fresh (SKIP_DIRECT_COOKIE_GRAB / force_fresh menjamin ini).
    """
    # --- Step 0: cek sesi tersimpan HANYA kalau diizinkan & bukan fresh ---
    # Catatan: setelah delete (force_fresh=True) atau saat SKIP_DIRECT_COOKIE_GRAB,
    # langkah ini DILEWATI supaya tidak pakai cookie basi/invalid.
    if USE_PERSISTENT_PROFILE and not force_fresh and not SKIP_DIRECT_COOKIE_GRAB:
        browser = None
        try:
            browser = await _start_browser()
            cmap = await _try_existing_session(browser)
            if cmap:
                return order_cookies(cmap)
        except Exception as e:
            logger.warning("[SESSION] Error cek sesi: %s", e)
        finally:
            if browser is not None:
                try:
                    await browser.stop()
                except Exception:
                    pass

    # --- UTAMA: alur LEGACY (zenmux.ai -> Continue with Google) ---
    logger.info("[LOGIN] Alur UTAMA = LEGACY (zenmux.ai -> Continue with Google)...")
    legacy_cookie = await _login_one_legacy(email, password, force_fresh, old_ctoken, allow_creds)
    if legacy_cookie and _cookie_str_complete(legacy_cookie):
        return legacy_cookie
    logger.info("[LOGIN] LEGACY belum dapat cookie lengkap -> coba FAST (OAuth URL mentah)...")

    # --- FALLBACK: FAST flow (OAuth URL mentah + state-machine) ---
    browser = None
    try:
        google_url = _get_google_oauth_url()
        if not google_url:
            logger.warning("[FAST] OAuth URL tidak didapat & LEGACY gagal.")
            return legacy_cookie  # kembalikan apa adanya (mungkin None)

        browser = await _start_browser()
        logger.info("[FAST] Membuka Google OAuth langsung untuk: %s", email)
        tab = await browser.get(google_url)

        logger.info("[FAST] Menunggu halaman Google OAuth ter-load...")
        await _wait_page_load(tab, "google-oauth")

        if not await _do_google_login(tab, email, password, allow_creds=allow_creds, browser=browser, old_ctoken=old_ctoken):
            logger.warning("[FAST] Google login gagal juga.")
            return legacy_cookie

        cmap = await _wait_for_cookies(browser, COOKIE_WAIT_TIMEOUT, old_ctoken)
        if cmap:
            return order_cookies(cmap)

        logger.warning("[FAST] Gagal mendapatkan cookies")
        return legacy_cookie

    except Exception as e:
        logger.error("[FAST] Error di fast flow: %s", e)
        return legacy_cookie
    finally:
        if browser is not None:
            try:
                await browser.stop()
            except Exception:
                pass



async def _login_one_legacy(email: str, password: str, force_fresh: bool = False, old_ctoken: Optional[str] = None, allow_creds: bool = True) -> Optional[str]:
    """
    Login cara lama: buka zenmux.ai → klik Sign In → klik Google → isi form.
    Tanpa CDP — pakai polling cookies dari browser.
    allow_creds=False -> TIDAK ketik email/password (hanya reuse sesi profil).
    """
    logger.info("[LEGACY] Membuka browser untuk login: %s", email)
    browser = None

    try:
        browser = await _start_browser()
        tab = await browser.get(ZENMUX_URL)

        # Tunggu page load
        logger.info("[LEGACY] Menunggu halaman ter-load...")
        await _wait_page_load(tab, "zenmux")

        # Cek apakah langsung ter-login (sudah ada sesi aktif/baru)
        cmap = await _get_cookie_map(browser)
        try:
            is_avatar = await tab.evaluate("!!document.querySelector('.ant-avatar')")
        except Exception:
            is_avatar = False

        # JANGAN percaya cookie kalau avatar tidak ada (karena Zenmux menyimpan cookie expired)
        if is_avatar:
            logger.info("[LEGACY] Sudah terlogin secara visual (avatar=True) saat buka zenmux.ai!")
            stable = await _wait_for_cookies(browser, COOKIE_WAIT_TIMEOUT, old_ctoken)
            if stable:
                return order_cookies(stable)
            return order_cookies(cmap)

        # 1) Klik tombol "Sign In"
        logger.info("[LEGACY] Mencari tombol 'Sign In'...")
        login_btn = await _find_element_any(
            tab,
            ["text:Sign In", "text:Sign in", "text:Log in", "text:Login",
             "text:Get started"],
            10,
        )
        if login_btn:
            try:
                await login_btn.click()
                logger.info("[LEGACY] Tombol 'Sign In' diklik")
                await asyncio.sleep(CLICK_DELAY)
            except Exception:
                pass
        else:
            logger.info("[LEGACY] Tombol 'Sign In' tidak ketemu (mungkin sudah di halaman login)")

        # 2) Klik "Continue with Google"
        logger.info("[LEGACY] Mencari tombol 'Continue with Google'...")
        google_btn = await _find_element_any(
            tab,
            ["text:Continue with Google", "text:Sign in with Google",
             "text:Continue with google", "text:Google",
             'button[class*="ant-btn"]', 'button[class*="google" i]',
             'a[href*="google"]'],
            15,
        )
        if not google_btn:
            logger.warning("[LEGACY] Tombol 'Continue with Google' tidak ditemukan")
            return None

        await google_btn.click()
        logger.info("[LEGACY] Tombol 'Continue with Google' diklik, menunggu reaksi...")

        # PENTING (kasus paling umum saat profil sudah login):
        # Setelah klik "Continue with Google", Google TIDAK menampilkan halaman
        # OAuth — melainkan LANGSUNG redirect balik ke zenmux.ai dalam keadaan
        # SUDAH login. Maka kita BALAP (race) dua kemungkinan:
        #   (A) cookie zenmux (ctoken+sessionId) langsung muncul  -> SUDAH LOGIN.
        #   (B) muncul tab/halaman accounts.google.com            -> perlu OAuth.
        # Mana yang lebih dulu, itu yang kita tangani.
        g_tab = None
        race_deadline = time.time() + 15
        while time.time() < race_deadline:
            # (A) Cek apakah avatar sudah muncul -> berarti sudah login langsung ke zenmux.
            try:
                is_avatar = await tab.evaluate("!!document.querySelector('.ant-avatar')")
            except Exception:
                is_avatar = False

            if is_avatar:
                logger.info("[LEGACY] Sudah login LANGSUNG ke zenmux (tanpa OAuth)! (avatar=True)")
                # Stabilkan cookie dulu sebelum dipakai.
                stable = await _wait_for_cookies(browser, COOKIE_WAIT_TIMEOUT, old_ctoken)
                if stable:
                    return order_cookies(stable)
                return order_cookies(cmap)

            # (B) Cek apakah ada tab Google OAuth (perlu pilih akun / password).
            for t in browser.tabs:
                try:
                    url = await t.evaluate("location.href")
                    if url and "accounts.google.com" in url:
                        state = await _detect_oauth_state(t)
                        if state in ("chooser", "password", "email", "consent"):
                            g_tab = t
                            break
                except Exception:
                    continue
            if g_tab:
                logger.info("[LEGACY] Halaman Google OAuth butuh interaksi -> tangani via state-machine.")
                break
            await asyncio.sleep(TAB_SEARCH_INTERVAL)

        # Kalau ada halaman Google OAuth -> jalankan state-machine login.
        if g_tab is not None:
            if not await _do_google_login(g_tab, email, password, allow_creds=allow_creds, browser=browser, old_ctoken=old_ctoken):
                return None

        # Tunggu cookies muncul di browser (untuk kasus OAuth, atau race yang
        # belum sempat lengkap di atas).
        cmap = await _wait_for_cookies(browser, COOKIE_WAIT_TIMEOUT, old_ctoken)
        if cmap:
            return order_cookies(cmap)

        return None

    finally:
        if browser is not None:
            try:
                await browser.stop()
            except Exception:
                pass


def login_account_blocking(email: str, password: str, force_fresh: bool = False, old_ctoken: Optional[str] = None, allow_creds: bool = True) -> Optional[str]:
    """Jalankan login async nodriver di thread + event loop terpisah."""
    result: Dict[str, Optional[str]] = {"cookie": None}

    def _runner():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result["cookie"] = loop.run_until_complete(_login_one(email, password, force_fresh=force_fresh, old_ctoken=old_ctoken, allow_creds=allow_creds))
        except Exception as e:
            logger.error("Auto-login error untuk akun: %s", type(e).__name__)
        finally:
            try:
                loop.close()
            except Exception:
                pass

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join()
    return result["cookie"]


# quick_relogin dihapus — tanpa persistent browser profile,
# setiap login selalu full login (isi email + password).


def _cookie_str_complete(cookie_str: str) -> bool:
    """True kalau cookie string punya SEMUA cookie wajib (REQUIRED_COOKIES)."""
    names = {
        part.split("=", 1)[0].strip()
        for part in cookie_str.split(";")
        if "=" in part
    }
    return REQUIRED_COOKIES.issubset(names)


def _login_email_once(email: str, password: str, force_fresh: bool = False, old_ctoken: Optional[str] = None, allow_creds: bool = True) -> bool:
    """
    Satu kali percobaan login email + set jadi cookies aktif.
    Sesi dianggap valid HANYA kalau cookie WAJIB lengkap (cegah 302 belakangan).
    Return True kalau sukses & cookie lengkap, False kalau gagal/belum lengkap.
    allow_creds=False -> TIDAK ketik email/password (hanya reuse sesi profil).
    """
    global ACTIVE_ACCOUNT
    cookie_str = login_account_blocking(email, password, force_fresh=force_fresh, old_ctoken=old_ctoken, allow_creds=allow_creds)

    if cookie_str and _cookie_str_complete(cookie_str):
        set_cookies(cookie_str)
        with COOKIES_LOCK:
            ACTIVE_ACCOUNT = (email, password)
        logger.info("Login sukses & cookies LENGKAP aktif: %s", email)
        warmup_client()
        return True

    if cookie_str and "ctoken=" in cookie_str:
        # ctoken ada tapi cookie wajib belum lengkap -> jangan dipakai (rawan 302).
        logger.warning(
            "Login: cookie ada ctoken tapi BELUM lengkap (wajib=%s). keys=%s",
            sorted(REQUIRED_COOKIES),
            [c.split("=")[0].strip() for c in cookie_str.split(";") if "=" in c])
    elif cookie_str:
        logger.warning("Login: cookies didapat tapi TIDAK ada ctoken! keys=%s",
                       [c.split("=")[0].strip() for c in cookie_str.split(";") if "=" in c])
    else:
        logger.warning("Login gagal untuk %s (cookie_str kosong)", email)
    return False


def _login_email(email: str, password: str, force_fresh: bool = False, old_ctoken: Optional[str] = None, allow_creds: bool = True) -> bool:
    """
    Login email + set jadi cookies aktif, dengan RETRY otomatis sampai cookie
    benar-benar lengkap. Ini bikin login solid: kalau sekali gagal (cookie belum
    lengkap / browser error), diulang sampai LOGIN_MAX_ATTEMPTS kali.
    Return True kalau salah satu percobaan sukses, False kalau semua gagal.
    allow_creds=False -> TIDAK ketik email/password (hanya reuse sesi profil).
    """
    start_time = time.time()
    for attempt in range(1, LOGIN_MAX_ATTEMPTS + 1):
        if time.time() - start_time > 300:  # 5 menit max total
            logger.error("Login timeout total setelah 5 menit. Batal login.")
            return False
            
        logger.info("Login '%s' percobaan #%d/%d ...", email, attempt, LOGIN_MAX_ATTEMPTS)
        if _login_email_once(email, password, force_fresh=force_fresh, old_ctoken=old_ctoken, allow_creds=allow_creds):
            return True
        if attempt < LOGIN_MAX_ATTEMPTS:
            logger.warning("Login belum berhasil, ulang dalam %.1fs...", LOGIN_RETRY_DELAY)
            time.sleep(LOGIN_RETRY_DELAY)
    logger.error("Login GAGAL untuk '%s' setelah %d percobaan.", email, LOGIN_MAX_ATTEMPTS)
    return False


def _current_account() -> Optional[Tuple[str, str]]:
    with COOKIES_LOCK:
        if ACTIVE_ACCOUNT:
            return ACTIVE_ACCOUNT
        if ACCOUNTS:
            return ACCOUNTS[ACCOUNT_INDEX % len(ACCOUNTS)]
    return None


# ============================================================
#  Failure handling: 402 -> renew, 401/5xx -> relogin
# ============================================================
def renew_account() -> bool:
    """
    RENEW (saat 402 kuota habis), cukup 1 email pun bisa:
      - delete(SUKSES) -> login ulang email sama -> ambil cookie -> selesai.
      - delete(ERROR)  -> login ulang dulu (ambil cookie/ctoken fresh)
                          -> delete lagi sampai SUKSES -> login ulang -> selesai.

    Return True kalau akhirnya ada cookies fresh & siap retry.
    """
    acc = _current_account()
    if not acc:
        logger.error("renew_account: tidak ada akun")
        return False
    email, password = acc

    for attempt in range(1, RENEW_MAX_TRIES + 1):
        logger.info("RENEW '%s' percobaan #%d ...", email, attempt)

        # Kita perlu old_ctoken untuk memastikan login memberikan ctoken baru
        old_ctoken = get_ctoken()

        # 1) coba delete dengan cookies/ctoken yang ada sekarang
        if delete_account():
            # delete sukses -> login ulang email sama (quota fresh).
            # allow_creds=False: JANGAN ketik email/password lagi, cukup reuse
            # sesi Google di profil Chrome (cegah abuse/ban Google).
            logger.info("Delete sukses -> login ulang '%s' (renew quota)...", email)
            if _login_email(email, password, force_fresh=True, old_ctoken=old_ctoken, allow_creds=False):
                logger.info("RENEW SUKSES untuk '%s'.", email)
                return True
            logger.warning("Login ulang gagal setelah delete sukses, coba lagi...")
            continue

        # 2) delete ERROR -> login ulang dulu utk dapat cookie/ctoken fresh,
        #    lalu loop akan delete lagi di iterasi berikutnya.
        logger.info("Delete error -> login dulu utk ambil cookie/ctoken fresh...")
        if not _login_email(email, password, force_fresh=True, old_ctoken=old_ctoken, allow_creds=False):
            logger.warning("Login gagal saat renew, coba lagi...")
            continue
        # setelah login sukses, lanjut iterasi -> delete lagi
        if delete_account():
            logger.info("Delete sukses (setelah login) -> login ulang lagi...")
            # Kita baru saja login, jadi update old_ctoken ke ctoken yang baru didapat
            old_ctoken2 = get_ctoken()
            if _login_email(email, password, force_fresh=True, old_ctoken=old_ctoken2, allow_creds=False):
                logger.info("RENEW SUKSES untuk '%s'.", email)
                return True

    logger.error("RENEW GAGAL untuk '%s' setelah %d percobaan.", email, RENEW_MAX_TRIES)
    return False


def relogin_account() -> bool:
    """
    Login ulang akun aktif (saat 401 / 5xx seperti 502 atau 302):
    login -> ambil cookie -> retry. Return True kalau dapat cookies fresh.
    """
    acc = _current_account()
    if not acc:
        logger.error("relogin_account: tidak ada akun")
        return False
    email, password = acc
    logger.info("RELOGIN '%s' (login -> ambil cookie -> retry)...", email)
    old_ctoken = get_ctoken()
    # allow_creds=False: relogin cukup reuse sesi Google di profil Chrome,
    # JANGAN ketik email/password lagi (cegah abuse/ban Google).
    return _login_email(email, password, force_fresh=True, old_ctoken=old_ctoken, allow_creds=False)


def rotate_to_next_account() -> bool:
    """
    Rotasi ke akun BERIKUTNYA (cyclic) lalu login.

    Dipakai saat 429 (rate limit): re-login akun yang SAMA tidak akan
    mereset rate limit upstream, jadi kita pindah ke akun lain kalau ada.
    Kalau cuma 1 akun, return False supaya caller cukup tunggu backoff
    (tanpa login ulang yang sia-sia).

    Return True kalau berhasil pindah & login ke akun lain.
    """
    global ACCOUNT_INDEX
    with COOKIES_LOCK:
        total = len(ACCOUNTS)
        cur_idx = ACCOUNT_INDEX % total if total else 0
    if total <= 1:
        logger.info("Hanya ada %d akun -> tidak bisa rotasi (cukup tunggu backoff)", total)
        return False

    next_idx = (cur_idx + 1) % total
    with COOKIES_LOCK:
        ACCOUNT_INDEX = next_idx
        email, password = ACCOUNTS[next_idx]
    logger.info("ROTASI akun [#%d -> #%d]: %s (akibat rate limit 429)",
                cur_idx, next_idx, email)
    old_ctoken = get_ctoken()
    return _login_email(email, password, force_fresh=True, old_ctoken=old_ctoken)



def handle_failure(status_code: int, body_text: str = "") -> bool:
    """
    Dipanggil saat request chat gagal:
      - 402 (kuota HABIS)        -> RENEW (delete + relogin email sama).
      - 429 (RATE LIMIT)         -> ROTASI ke akun lain (kalau ada), lalu retry
                                    dengan backoff panjang. Kalau cuma 1 akun,
                                    cukup tunggu backoff (return True).
      - 401 / 5xx (mis. 502/503) -> RELOGIN (login + ambil cookie).
      - lainnya                  -> tidak melakukan apa-apa.

    Return True kalau boleh retry (cookies fresh / cukup tunggu backoff),
    False kalau tidak boleh retry.
    """
    log_upstream_error(status_code, body_text)

    if status_code == 302:
        # Zenmux redirect ke /500 = session/cookie expired/invalid.
        # Perlakukan sama seperti 401 -> relogin.
        logger.warning("Status 302 (redirect ke error page) -> RELOGIN akun (session expired)")
        with LOGIN_LOCK:
            return relogin_account()

    if status_code == 402:
        logger.warning("Status 402 (kuota HABIS) -> RENEW akun")
        with LOGIN_LOCK:
            return renew_account()

    if status_code == 429:
        logger.warning("Status 429 (RATE LIMIT) -> coba rotasi akun + backoff")
        with LOGIN_LOCK:
            rotated = rotate_to_next_account()
        # Walaupun rotasi gagal/tidak bisa (cuma 1 akun), tetap izinkan retry
        # supaya caller menunggu backoff panjang lalu coba lagi.
        if not rotated:
            logger.info("429 -> tidak rotasi, cukup tunggu backoff lalu retry")
        return True

    if status_code == 401 or 500 <= status_code < 600:
        logger.warning("Status %s -> RELOGIN akun", status_code)
        with LOGIN_LOCK:
            return relogin_account()

    logger.info("Status %s -> tidak ada aksi (tidak retry)", status_code)
    return False



def rotate_and_login() -> bool:
    """
    Login akun pada ACCOUNT_INDEX saat ini (dipakai saat start awal & fallback).
    """
    with LOGIN_LOCK:
        if not ACCOUNTS:
            logger.error("Tidak ada akun sama sekali")
            return False
        with COOKIES_LOCK:
            idx = ACCOUNT_INDEX % len(ACCOUNTS)
            email, password = ACCOUNTS[idx]
        logger.info("Auto-login akun [#%d]: %s", idx, email)
        return _login_email(email, password)


def ensure_cookies() -> bool:
    """Pastikan ada cookies valid; kalau belum, login dulu."""
    if has_cookies():
        return True
    return rotate_and_login()


# ============================================================
#  FastAPI app
# ============================================================
app = FastAPI(
    title="Zenmux API Proxy (auto-login + auto-renew)",
    description="OpenAI-compatible proxy for Zenmux dengan auto delete+relogin (renew)",
    version="4.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("shutdown")
def _shutdown():
    if _HTTP_CLIENT is not None and not _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT.close()


@app.middleware("http")
async def _collapse_double_slash(request: Request, call_next):
    """
    Toleransi double-slash di path (mis. client memberi base_url dengan trailing
    slash -> jadi '/v1//models'). Kita rapikan '//' jadi '/' supaya tidak 404.
    """
    scope = request.scope
    path = scope.get("path", "")
    if "//" in path:
        new_path = path
        while "//" in new_path:
            new_path = new_path.replace("//", "/")
        scope["path"] = new_path
        scope["raw_path"] = new_path.encode()
    return await call_next(request)


# ============================================================
#  AUTH + LIMIT (Model B) — proxy lokal minta izin ke SERVER (webhook)
# ============================================================
def _local_hwid() -> str:
    """HWID mesin ini (formula sama dgn app.get_hwid) — dipakai kalau request
    tidak menyertakan X-HWID (mis. dari Cline/Roo)."""
    import hashlib
    raw = str(uuid.getnode())
    return hashlib.sha256(raw.encode()).hexdigest()[:16].upper()


def _proxy_server_base() -> str:
    """Base URL server lisensi (webhook). Berlapis: client_config > env > default."""
    try:
        import client_config
        return client_config.get_server_url()
    except Exception:
        return os.environ.get("LLMORA_SERVER_URL", "http://127.0.0.1:8080").rstrip("/")


def _server_post(path: str, body: dict) -> Optional[dict]:
    """POST JSON ke server lisensi. Return dict atau None kalau gagal hubungi."""
    import urllib.request
    url = _proxy_server_base() + path
    data = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    secret = os.environ.get("PROXY_SHARED_SECRET", "").strip()
    if secret:
        headers["X-Proxy-Secret"] = secret
    req = urllib.request.Request(
        url, data=data, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        logger.warning("[AUTH] gagal hubungi server %s: %s", path, e)
        return None


_RL_HITS: Dict[str, List[float]] = {}
_RL_LOCK = threading.Lock()

# Cache license info dari server (di-update oleh middleware auth)
_LICENSE_INFO: Dict[str, object] = {
    "remaining_seconds": 0,
    "tier": None,
    "rate_limit_per_minute": 10,
    "session_number": 0,
    "duration_seconds": 0,
}
_LICENSE_INFO_LOCK = threading.Lock()


def _update_license_info(info: dict) -> None:
    """Simpan data authorize terbaru agar bisa diakses /license-info."""
    with _LICENSE_INFO_LOCK:
        _LICENSE_INFO["remaining_seconds"] = info.get("remaining_seconds", 0)
        _LICENSE_INFO["tier"] = info.get("tier")
        _LICENSE_INFO["rate_limit_per_minute"] = info.get("rate_limit_per_minute", 10)
        _LICENSE_INFO["session_number"] = info.get("session_number", 0)
        _LICENSE_INFO["duration_seconds"] = info.get("duration_seconds", 0)


def _rate_ok(key: str, rpm: int) -> bool:
    """True kalau request masih di bawah batas rpm (per 60 detik)."""
    now = time.time()
    with _RL_LOCK:
        hits = [t for t in _RL_HITS.get(key, []) if now - t < 60]
        if len(hits) >= max(1, rpm):
            _RL_HITS[key] = hits
            return False
        hits.append(now)
        _RL_HITS[key] = hits
        return True


PROXY_SKIP_AUTH = {"/health", "/v1/models", "/docs", "/openapi.json", "/redoc"}


@app.middleware("http")
async def _auth_limit_mw(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or path in PROXY_SKIP_AUTH:
        return await call_next(request)

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return error_response(401, "API key wajib (Authorization: Bearer ...)", "auth_error")
    api_key = auth[7:].strip()
    hwid = request.headers.get("X-HWID", "").strip() or _local_hwid()

    info = await asyncio.to_thread(
        _server_post, "/api/proxy/authorize", {"api_key": api_key, "hwid": hwid}
    )
    if info is None:
        return error_response(503, "Tidak bisa menghubungi server lisensi", "server_unreachable")
    if not info.get("success"):
        return error_response(403, info.get("message", "Akses ditolak"), "auth_error")
    if not info.get("allowed"):
        return error_response(403, info.get("message", "Durasi pemakaian habis"), "limit_reached")

    rpm = int(info.get("rate_limit_per_minute") or 10)
    if not _rate_ok(api_key, rpm):
        return error_response(429, f"Batas {rpm} request/menit terlampaui", "rate_limit_error")

    _update_license_info(info)

    request.state.api_key = api_key
    request.state.hwid = hwid
    return await call_next(request)


@app.get("/health")
async def health():
    with COOKIES_LOCK:
        has_active = ACTIVE_ACCOUNT is not None
        idx = ACCOUNT_INDEX
    return {
        "status": "ok",
        "has_cookies": has_cookies(),
        "has_active_account": has_active,
        "account_index": idx,
        "total_accounts": len(ACCOUNTS),
    }


@app.get("/license-info")
async def license_info():
    with _LICENSE_INFO_LOCK:
        return dict(_LICENSE_INFO)


@app.get("/v1/models")
async def list_models():
    return {
        "object": "list",
        "data": [
            {"id": "anthropic/claude-opus-4.8:amazon-bedrock", "object": "model",
             "created": 1677610602, "owned_by": "anthropic"},
            {"id": "claude-opus-4.8", "object": "model",
             "created": 1677610602, "owned_by": "anthropic"},
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    try:
        client_data = await request.json()
    except Exception as e:
        return error_response(400, f"Invalid JSON: {e}", "bad_request")

    logger.info(
        "Incoming request: model=%s stream=%s",
        client_data.get("model"), client_data.get("stream"),
    )

    # WAJIB: pastikan cookies ada sebelum melayani request
    if not ensure_cookies():
        return error_response(
            503, "Belum ada cookies valid & auto-login gagal",
            "no_credentials",
        )

    payload = build_zenmux_payload(client_data)

    # Jalankan blocking proxy di thread terpisah agar tidak memblokir event loop
    if payload["stream"]:
        return await asyncio.to_thread(stream_proxy, payload)
    _ak = getattr(request.state, "api_key", None)
    _hw = getattr(request.state, "hwid", None)
    return await asyncio.to_thread(non_stream_proxy, payload, _ak, _hw)


# ============================================================
#  Proxy handlers
#  402 -> renew (delete+relogin) ; 401/5xx -> relogin ; lalu retry
# ============================================================
def _do_post(payload: Dict[str, Any], stream: bool):
    headers = build_headers()
    logger.debug(
        "[_do_post] Cookie header (first 80): %s",
        headers.get("Cookie", "")[:80],
    )
    client = get_client()
    req = client.build_request(
        "POST",
        ZENMUX_API_URL,
        content=json.dumps(payload),
        headers=headers,
    )
    resp = client.send(req, stream=stream)

    # Log diagnostik: bedakan Cloudflare block vs upstream error
    server = resp.headers.get("server", "unknown")
    cf_ray = resp.headers.get("cf-ray", "none")
    content_type = resp.headers.get("content-type", "unknown")
    logger.info(
        "[_do_post] status=%s server=%s cf-ray=%s content-type=%s",
        resp.status_code, server, cf_ray, content_type,
    )
    if resp.status_code >= 400 and "text/html" in content_type:
        logger.warning(
            "[_do_post] ⚠ Response is HTML (kemungkinan Cloudflare block, bukan API error)"
        )
    return resp


def _should_retry(status_code: int) -> bool:
    return (
        status_code == 302  # redirect ke error page = session expired
        or status_code == 402
        or status_code == 401
        or status_code == 429
        or 500 <= status_code < 600
    )


def _retry_budget(status_code: int) -> int:
    """Berapa max retry untuk status tertentu. 429 dapat jatah lebih banyak."""
    if status_code == 429:
        return RATE_LIMIT_MAX_RETRIES
    return MAX_RETRIES


def _backoff_delay(status_code: int, tries: int) -> float:
    """
    Hitung delay backoff (detik). Untuk 429 pakai base & cap lebih besar
    karena rate limit butuh jeda lebih panjang.
    """
    if status_code == 429:
        return min(RATE_LIMIT_BASE_DELAY * (2 ** (tries - 1)), RATE_LIMIT_MAX_DELAY)
    return min(RETRY_BASE_DELAY * (2 ** (tries - 1)), RETRY_MAX_DELAY)



def non_stream_proxy(payload: Dict[str, Any], api_key: Optional[str] = None, hwid: Optional[str] = None) -> JSONResponse:
    try:
        resp = _do_post(payload, stream=False)
        logger.info("Zenmux status: %s", resp.status_code)

        tries = 0
        while _should_retry(resp.status_code) and tries < _retry_budget(resp.status_code):
            status = resp.status_code
            tries += 1
            if not handle_failure(status, resp.text):
                break
            # Backoff: 429 pakai jeda lebih panjang (rate limit)
            delay = _backoff_delay(status, tries)
            logger.info("Retry #%d (status %s) setelah %.1fs backoff...", tries, status, delay)
            time.sleep(delay)
            resp = _do_post(payload, stream=False)
            logger.info("Retry #%d status: %s", tries, resp.status_code)


        if resp.status_code != 200:
            log_upstream_error(resp.status_code, resp.text)
            return error_response(
                resp.status_code, f"Zenmux API error: {resp.text}", "upstream_error"
            )
        data = resp.json()
        # Lapor pemakaian token ke server (best-effort, non-blocking penting).
        try:
            if api_key:
                usage = (data or {}).get("usage") or {}
                _server_post("/api/proxy/usage", {
                    "api_key": api_key,
                    "hwid": hwid or _local_hwid(),
                    "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                    "completion_tokens": int(usage.get("completion_tokens") or 0),
                })
        except Exception as ex:
            logger.warning("[USAGE] gagal lapor token: %s", ex)
        return JSONResponse(content=data)

    except Exception as e:
        logger.error("non_stream_proxy error: %s", e)
        return error_response(500, str(e), "proxy_error")


def stream_proxy(payload: Dict[str, Any]) -> StreamingResponse:
    def event_stream():
        resp = None
        try:
            resp = _do_post(payload, stream=True)
            logger.info("Zenmux stream status: %s", resp.status_code)

            tries = 0
            while _should_retry(resp.status_code) and tries < _retry_budget(resp.status_code):
                status = resp.status_code
                tries += 1
                # httpx stream: baca body dulu sebelum close
                try:
                    resp.read()
                    body_text = resp.text
                except Exception:
                    body_text = ""
                if not handle_failure(status, body_text):
                    break
                try:
                    resp.close()
                except Exception:
                    pass
                resp = None
                # Backoff: 429 pakai jeda lebih panjang (rate limit)
                delay = _backoff_delay(status, tries)
                logger.info("Retry stream #%d (status %s) setelah %.1fs backoff...", tries, status, delay)
                time.sleep(delay)
                resp = _do_post(payload, stream=True)
                logger.info("Retry stream #%d status: %s", tries, resp.status_code)


            if resp.status_code != 200:
                try:
                    resp.read()
                    err_body = resp.text
                except Exception:
                    err_body = ""
                log_upstream_error(resp.status_code, err_body)
                err = {
                    "error": {
                        "message": f"Zenmux API error: {err_body}",
                        "type": "upstream_error",
                        "code": resp.status_code,
                    }
                }
                yield f"data: {json.dumps(err)}\n\n"
                yield "data: [DONE]\n\n"
                return

            # httpx iter_lines() returns strings (not bytes)
            for line in resp.iter_lines():
                if not line:
                    yield "\n"
                    continue
                yield line + "\n"

        except Exception as e:
            logger.error("stream_proxy error: %s", e)
            err = {"error": {"message": str(e), "type": "stream_error"}}
            yield f"data: {json.dumps(err)}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            # PENTING: selalu close response supaya connection pool tidak habis
            if resp is not None:
                try:
                    resp.close()
                    logger.debug("Stream response closed")
                except Exception:
                    pass

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ============================================================
#  Entrypoint
# ============================================================
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Zenmux API Proxy (FastAPI + httpx + auto-login + auto-renew)"
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Port bind (default: 8000)")
    parser.add_argument("--accounts", default=ACCOUNTS_FILE, help="File akun (email|password)")
    return parser.parse_args()


def main():
    global ACCOUNTS, ACCOUNTS_FILE, ACTIVE_ACCOUNT

    args = parse_args()


    ACCOUNTS_FILE = args.accounts
    ACCOUNTS = load_accounts(ACCOUNTS_FILE)

    if not ACCOUNTS:
        logger.error("Tidak ada akun di %s. Isi dulu (email|password).", ACCOUNTS_FILE)
        raise SystemExit(1)

    logger.info("Akun dimuat: %d dari %s", len(ACCOUNTS), ACCOUNTS_FILE)

    # TIDAK ADA cache cookie disk lagi (zenmux_cookies.json dihapus).
    # Saat start, kita SELALU pakai sesi dari PROFIL CHROME PERSISTEN:
    #   - Kalau profil sudah punya sesi Google (login pertama sudah pernah),
    #     _login_one() -> _try_existing_session() akan ambil cookie zenmux
    #     TANPA ketik email/password lagi (anti abuse/ban Google).
    #   - Kalau profil belum punya sesi (login pertama kali), barulah form
    #     email/password Google diisi SEKALI saja.
    logger.info("Auto-login saat start (reuse profil Chrome, HEADLESS=%s)...", HEADLESS)
    if not rotate_and_login():
        logger.error("Auto-login awal gagal. Pastikan akun benar & tidak kena verifikasi.")
        raise SystemExit(1)



    base = f"http://{args.host}:{args.port}"
    logger.info("Starting Zenmux Proxy on %s", base)
    logger.info("OpenAI endpoint : %s/v1/chat/completions", base)
    logger.info("Models endpoint : %s/v1/models", base)

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
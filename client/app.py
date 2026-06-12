#!/usr/bin/env python3
"""
LLMora — Desktop UI (Flet 0.80+)

Backend sudah terintegrasi: aktivasi lisensi ke server, deteksi HWID,
login Google via Playwright (proxy.py), dan proxy lokal (uvicorn thread).

Alur:
  1. Activation  : username/ID Telegram + HWID (auto) + License Key -> Activate
  2. Onboarding  : perkenalan LLMora -> input email Google (wajib @gmail.com)
                   -> "buka Gmail" (non-headless, untuk verifikasi)
  3. Home        : loading bulat besar + jam hitung mundur di tengah,
                   tombol Connect/Stop (menjalankan proxy.py), tab Log terpisah.

Jalankan:
    pip install flet
    python app.py
"""

import os
import json
import time
import uuid
import asyncio
import hashlib
import tempfile
import threading
from datetime import timedelta


import flet as ft


# Integrasi backend: pakai nodriver lewat helper yang sudah ada di proxy.py
import proxy
import uvicorn

# Konfigurasi alamat server berlapis (env > config.json > bake-in)
import client_config


# ============================================================
#  Proxy Server Manager — menjalankan FastAPI (proxy.app) di thread
# ============================================================
class ProxyServer:
    """
    Menjalankan server uvicorn (proxy.app) di THREAD background sehingga UI Flet
    tetap responsif. Server inilah yang melayani http://host:port/v1/...
    Tanpa ini, client (OpenAI/Cline) akan dapat 'Connection error' karena tidak
    ada yang listen di port tersebut.
    """

    def __init__(self):
        self._server = None
        self._thread = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, host: str, port: int, on_log=None) -> bool:
        if self.is_running():
            if on_log:
                on_log("Server sudah berjalan.")
            return True
        try:
            config = uvicorn.Config(
                proxy.app, host=host, port=port, log_level="warning"
            )
            self._server = uvicorn.Server(config)
            # install_signal_handlers=False WAJIB: signal hanya boleh di main thread.
            self._server.install_signal_handlers = lambda: None

            def _run():
                try:
                    self._server.run()
                except Exception as ex:
                    if on_log:
                        on_log(f"Server error: {ex}")

            self._thread = threading.Thread(target=_run, daemon=True)
            self._thread.start()

            # Tunggu sampai server benar-benar siap menerima koneksi (max ~10s).
            for _ in range(100):
                if getattr(self._server, "started", False):
                    return True
                if not self._thread.is_alive():
                    break
                time.sleep(0.1)
            if on_log:
                on_log("Server tidak siap menerima koneksi (timeout).")
            self.stop()
            return False
        except Exception as ex:
            if on_log:
                on_log(f"Gagal start server: {ex}")
            return False

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.should_exit = True
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=10)
        self._thread = None
        self._server = None


# Instance global server proxy (dipakai Connect/Stop).
PROXY_SERVER = ProxyServer()





# ============================================================
#  Konstanta tampilan — kecil seperti panel extension VS Code
# ============================================================
APP_TITLE = "LLMora"
WINDOW_W = 380
WINDOW_H = 600

# Palet warna (gelap, ala VS Code)
C_BG        = "#1e1e2e"
C_SURFACE   = "#27293d"
C_SURFACE_2 = "#2f3147"
C_PRIMARY   = "#7c5cff"
C_PRIMARY_2 = "#5b8cff"
C_TEXT      = "#e6e6f0"
C_MUTED     = "#9aa0b4"
C_OK        = "#4ade80"
C_ERR       = "#f87171"
C_WARN      = "#fbbf24"

# Durasi pemakaian default (countdown) — nanti datang dari lisensi
DEFAULT_USAGE_SECONDS = 2 * 60 * 60  # 2 jam

# Palet warna tombol per-variant: (background, foreground).
# SATU sumber kebenaran — dipakai _btn() dan _set_connect_btn().
BTN_COLORS = {
    "primary":   (C_PRIMARY,   "white"),
    "secondary": (C_SURFACE_2, C_TEXT),
    "danger":    (C_ERR,       "white"),
    "success":   (C_OK,        "#06281a"),
}


# Default pengaturan proxy (bisa diubah di tab Settings)
DEFAULT_PROXY_HOST = "127.0.0.1"
DEFAULT_PROXY_PORT = "8000"
DEFAULT_BASE_URL   = "http://127.0.0.1:8000/v1"

# Teks disclaimer (3 bahasa) yang ditampilkan sebelum login Gmail.
DISCLAIMER_TEXT = (
    "Bahasa Indonesia\n"
    "Jika Anda ingin melihat tarif kami, silakan login ke dalam Dashboard. "
    "Harap diperhatikan bahwa layanan yang kami sediakan tidak terikat "
    "langsung dengan kebijakan provider asli. Mohon gunakan layanan ini "
    "secukupnya dan dengan bijak. Kami tidak menanggung risiko atas tindakan "
    "ilegal apa pun dalam penggunaan model AI yang kami sediakan. Segala "
    "risiko ditanggung sepenuhnya 100% oleh Anda.\n\n"
    "English\n"
    "If you want to view our pricing, please log in to the Dashboard. Please "
    "note that the services we provide are not directly tied to the original "
    "provider's policies. Use this service responsibly and sufficiently. We do "
    "not bear any risk for any illegal actions in using the AI models we "
    "provide. All risks are 100% fully borne by you.\n\n"
    "中文\n"
    "如果您想查看我们的定价，请登录仪表板。请注意，我们提供的服务不直接受原提供商"
    "政策的约束。请合理使用本服务。对于使用我们提供的 AI 模型所产生的任何非法行为，"
    "我们不承担任何风险。所有风险由您 100% 完全承担。"
)



# ============================================================
#  Helper backend (STUB)
# ============================================================
def get_hwid() -> str:
    """
    Deteksi HWID. Untuk sekarang pakai uuid.getnode() (MAC) di-hash.
    # TODO(backend): ganti dengan HWID asli (mis. WMIC/registry/disk serial).
    """
    raw = str(uuid.getnode())
    return hashlib.sha256(raw.encode()).hexdigest()[:16].upper()


def verify_license(telegram: str, hwid: str, license_key: str) -> bool:
    """
    Verifikasi lisensi ke server.
    # TODO(backend): panggil API verifikasi lisensi sungguhan.
    Sekarang: anggap valid kalau semua field terisi & key minimal 6 char.
    """
    time.sleep(0.8)  # simulasi network
    return bool(telegram.strip()) and len(license_key.strip()) >= 6


def is_gmail(email: str) -> bool:
    email = email.strip().lower()
    return email.endswith("@gmail.com") and len(email) > len("@gmail.com")


# Halaman SIGN-IN PROFIL Chrome (browser-level), BUKAN web login biasa.
# Tujuannya: user MENAMBAH/MASUK ke profil Chrome SEKALI saja, lalu akun Google
# "diingat" di level browser (profil chrome_profile/). Dengan begitu OAuth
# berikutnya tinggal reuse profil — TIDAK pernah ketik email/password lagi,
# dan akun gmail yang sudah login TIDAK terhapus/terganti.
# CATATAN: chrome://chrome-signin/ TIDAK bisa dibuka via automation
# (ERR_INVALID_URL). Maka kita pakai halaman web Google langsung untuk sign-in
# ke akun pada profil ini. Ini tetap "login profil" — akun akan tersimpan di
# profil Chrome persisten (chrome_profile/), bukan ketik kredensial otomatis.
GOOGLE_ACCOUNTS_URL = "https://accounts.google.com/"
# Pengaturan akun Chrome (kadang bisa, kadang tidak via automation).
CHROME_SETTINGS_PEOPLE_URL = "chrome://profile-picker"


# File 'Preferences' profil Chrome "Default" — berisi info akun yang login
# (account_info -> email). Kita baca dari sini untuk MENGETAHUI email akun yang
# dipakai di profil, TANPA perlu user mengetik email/password.
CHROME_DEFAULT_PREFS = os.path.join(
    proxy.CHROME_PROFILE_DIR, "Default", "Preferences"
)


def detect_profile_email() -> str:
    """
    Baca email akun Google yang LOGIN di profil Chrome "Default".

    Sumber: chrome_profile/Default/Preferences -> account_info[].email
    (kadang juga di 'signin' / 'sync'). Return "" kalau tidak ketemu.
    Ini dipakai untuk menyimpan IDENTITAS profil (email) hasil sign-in manual.
    """
    try:
        if not os.path.exists(CHROME_DEFAULT_PREFS):
            return ""
        with open(CHROME_DEFAULT_PREFS, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        # 1) account_info: list akun yang login di profil.
        acc = data.get("account_info")
        if isinstance(acc, list):
            for a in acc:
                if isinstance(a, dict) and a.get("email"):
                    return a["email"]
        # 2) Fallback: sync/signin info.
        for path in (("signin", "allowed_username"),
                     ("google", "services", "username")):
            cur = data
            ok = True
            for k in path:
                if isinstance(cur, dict) and k in cur:
                    cur = cur[k]
                else:
                    ok = False
                    break
            if ok and isinstance(cur, str) and "@" in cur:
                return cur
    except Exception:
        pass
    return ""




# File sesi cookie Google (dipakai onboarding -> connect). Berisi cookie
# login Google supaya saat Connect tidak perlu login ulang.
SESSION_FILE = os.path.join(tempfile.gettempdir(), "llmora_session.dat")

# File profil: menyimpan data login terakhir supaya tidak perlu login ulang.
# Format: { username, hwid, license_key, email, password }
# Disimpan di samping app.py.
PROFILE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "profile.json")


def save_profile(data: dict) -> None:
    """Simpan data login terakhir ke profile.json."""
    try:
        with open(PROFILE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_profile() -> dict:
    """Muat data login terakhir. Return {} kalau belum ada / gagal."""
    try:
        if os.path.exists(PROFILE_FILE):
            with open(PROFILE_FILE, "r", encoding="utf-8") as f:
                return json.load(f) or {}
    except Exception:
        pass
    return {}


def _profile_complete(prof: dict) -> bool:
    """
    Profil dianggap lengkap kalau username, license_key, dan flag google_connected
    ada. Password Google TIDAK lagi diwajibkan — login dilakukan lewat profil
    Chrome (sign-in manual), bukan ketik kredensial.
    """
    return bool(
        prof.get("username") and
        prof.get("license_key") and
        prof.get("google_connected")
    )



# Berapa lama (detik) menunggu user menyelesaikan sign-in profil Chrome
# secara MANUAL pada jendela yang terbuka.
PROFILE_SIGNIN_WAIT = 240   # 4 menit


# JS untuk MENCARI & MENGKLIK tombol "Continue as ..." pada bubble
# "Make Chrome your own" (dice web sign-in intercept). Tombol ini berada di
# DALAM shadow DOM (cr-button id 'acceptSigninButton'), jadi kita harus
# menelusuri semua shadowRoot secara rekursif.
_AUTO_ACCEPT_JS = r"""
(function () {
  function findBtn(root) {
    if (!root) return null;
    try {
      var direct = root.querySelectorAll('cr-button, button, [role="button"]');
      for (var i = 0; i < direct.length; i++) {
        var b = direct[i];
        var t = (b.textContent || '').trim().toLowerCase();
        if (b.id === 'acceptSigninButton' ||
            b.id === 'signInButton' ||
            b.id === 'confirmButton' ||
            t === 'sign in' || t === 'sign in to chrome' ||
            t.indexOf('continue as') === 0 ||
            t === 'yes, i\'m in' || t === "yes, i'm in" ||
            t === 'turn on sync' || t === 'yes, turn on sync') {
          return b;
        }
      }
      var all = root.querySelectorAll('*');
      for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
          var r = findBtn(all[j].shadowRoot);
          if (r) return r;
        }
      }
    } catch (e) {}
    return null;
  }
  var btn = findBtn(document);
  if (btn) { btn.click(); return 'CLICKED'; }
  return 'NOT_FOUND';
})();
"""


# Flag untuk MENANDAI sudah pernah sukses auto-klik (hindari spam log).
_AUTO_ACCEPT_DONE = {"hit": False}


async def _auto_accept_profile_signin(browser_context, log=None) -> bool:
    """
    OTOMATIS klik tombol "Continue as ..." pada bubble "Make Chrome your own".

    PENTING: bubble "Make Chrome your own" adalah WebUI NATIVE Chrome di TARGET
    TERPISAH (URL chrome://signin-dice-web-intercept/ atau chrome://profile-*).
    Return True kalau salah satu target berhasil di-klik.
    """
    clicked = False

    # Kumpulkan SEMUA kandidat target/tab.
    candidates = []
    try:
        if hasattr(browser_context, "pages"):
            candidates.extend(browser_context.pages)
        if hasattr(browser_context, "background_pages"):
            candidates.extend(browser_context.background_pages)
    except Exception:
        pass

    for tab in candidates:
        try:
            res = await tab.evaluate(_AUTO_ACCEPT_JS)
            if res == "CLICKED":
                clicked = True
                if log and not _AUTO_ACCEPT_DONE["hit"]:
                    _AUTO_ACCEPT_DONE["hit"] = True
                    log("Auto-klik 'Continue as ...' BERHASIL.")
        except Exception:
            # Target native/chrome:// kadang menolak evaluate — abaikan, coba lain.
            continue
    return clicked




def login_google_visible(email: str = "", password: str = "", on_log=None,
                         should_stop=None) -> bool:
    """
    ONBOARDING — TAMBAH/MASUK akun ke PROFIL Chrome (browser-level), MANUAL.

    should_stop: opsional callable -> bool. Kalau mengembalikan True, loop tunggu
    dihentikan (dipakai tombol "Saya sudah melakukan" untuk lanjut manual).


    PENTING (sesuai permintaan):
      - TIDAK mengetik email/password lewat web login (itu yang bikin gmail
        ke-banned & bisa mengganti/menghapus akun yang sudah login).
      - Sebagai gantinya, kita BUKA jendela Chrome di profil persisten
        (chrome_profile/) lalu arahkan ke halaman SIGN-IN PROFIL Chrome
        ("Set up your new Chrome profile" -> Sign in). User cukup klik
        "Sign in" / pilih akun yang sudah ada SEKALI saja.
      - Akun yang ditambahkan akan "diingat" di level browser, sehingga OAuth
        Zenmux berikutnya tinggal reuse profil (klik akun/consent) TANPA ketik
        kredensial lagi, dan akun gmail lama TIDAK terhapus.

    Parameter email/password TIDAK dipakai untuk auto-fill lagi (dibiarkan demi
    kompatibilitas pemanggil lama). Login dilakukan MANUAL oleh user.

    Return True kalau jendela berhasil dibuka & user selesai (atau sudah login),
    False kalau gagal membuka browser.
    """
    def log(msg):
        if on_log:
            on_log(msg)

    async def _run():
        proxy.HEADLESS = False  # WAJIB terlihat: user login manual
        browser = None
        try:
            # Catat email profil SEBELUM buka jendela (untuk deteksi perubahan).
            before_email = detect_profile_email()

            # SELALU buka jendela Chrome (Playwright) — jangan di-skip walau profil
            # sudah punya akun, supaya user benar-benar melihat & bisa memilih.
            log("Membuka layar Setup Profile bawaan Chrome (Native)...")
            from playwright.async_api import async_playwright
            import os
            import shutil
            profile_dir = proxy.CHROME_PROFILE_DIR
            
            import time
            time.sleep(1)
            if os.path.exists(profile_dir):
                try:
                    backup_dir = f"{profile_dir}.bak.{time.strftime('%Y%m%d_%H%M%S')}"
                    shutil.move(profile_dir, backup_dir)
                    log(f"Profil lama dipindah ke {os.path.basename(backup_dir)} (tidak dihapus).")
                except Exception as e:
                    log(f"GAGAL MEMINDAHKAN PROFIL LAMA: {e}")
                    pass
            
            # Start Playwright
            playwright_instance = await async_playwright().start()
            
            # Use channel="chrome" to get real Google Chrome with profile sync features
            # Do NOT pass --no-first-run so the "Set up your new Chrome profile" screen appears natively.
            args = [
                "--window-size=1280,800",
                "--start-maximized",
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars"
            ]
            
            browser_context = await playwright_instance.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                headless=False,
                channel="chrome",
                args=args,
                no_viewport=True,
                ignore_default_args=["--enable-automation", "--no-first-run"]
            )
            
            # Anti-bot bypass script
            await browser_context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            
            log("Layar Chrome bawaan terbuka! Silakan login di layar tersebut.")
            
            # Get the first page
            tab = browser_context.pages[0] if browser_context.pages else await browser_context.new_page()

            try:
                # Buka accounts.google.com untuk memancing bubble 'Sign in to Chrome' 
                # (kalau user tidak lewat layar setup profil)
                await tab.goto(GOOGLE_ACCOUNTS_URL, wait_until="commit")
                log("Membuka halaman Sign in Google. Silakan masuk dengan "
                    "akun Anda, lalu klik 'Sign in to Chrome' agar tersimpan "
                    "di browser.")
            except Exception as e:
                log(f"Tidak bisa membuka halaman Google: {e}")

            log("Mendeteksi bubble 'Sign in to Chrome' & auto-klik "
                "(tidak perlu klik manual).")

            # Tunggu sampai sign-in selesai. Selesai = email profil BERUBAH
            # (atau muncul) dibanding sebelumnya. Deteksi murni dari file
            # Preferences profil Chrome — TIDAK menyentuh zenmux.ai.
            # Selama menunggu, kita OTOMATIS klik tombol "Continue as ..." pada
            # bubble sign-in profil Chrome supaya akun langsung tersimpan di
            # profil TANPA user perlu menekan tombolnya sendiri.
            import time as _t
            deadline = _t.time() + PROFILE_SIGNIN_WAIT
            while _t.time() < deadline:
                # User menekan tombol "Saya sudah melakukan" -> lanjut manual.
                try:
                    if should_stop and should_stop():
                        log("Dilanjutkan manual oleh user (sudah melakukan).")
                        return True
                except Exception:
                    pass

                # Coba auto-klik tombol "Continue as ..." setiap iterasi.
                try:
                    await _auto_accept_profile_signin(browser_context, log)
                except Exception:
                    pass


                now_email = detect_profile_email()
                if now_email and now_email != before_email:
                    log(f"Sign-in profil Chrome BERHASIL: {now_email}")
                    return True

                # [BARU] Cek apakah ada cookie sesi Google di web.
                # Jika user sudah login di web (walau belum klik 'Sign in to Chrome'),
                # itu sudah lebih dari cukup untuk proxy berjalan!
                try:
                    cookies = await browser_context.cookies()
                    for c in cookies:
                        domain = c.get("domain", "")
                        name = c.get("name", "")
                        if "google.com" in domain and name in ("SID", "OSID", "SSID"):
                            log("Login web Google terdeteksi via Cookie! Menunggu 3 detik agar Chrome menyimpan data...")
                            await asyncio.sleep(3)  # Memberi waktu Chrome flush data profil ke disk
                            log("Selesai otomatis.")
                            return True
                except Exception:
                    pass
                # Kalau jendela sudah ditutup user (tidak ada tab lagi) -> selesai.
                try:
                    if not browser_context.pages:
                        log("Jendela ditutup. Menganggap sign-in selesai.")
                        return True
                except Exception:
                    pass
                await asyncio.sleep(2)


            log("Selesai menunggu sign-in. Lanjut — profil akan dipakai saat Connect.")
            return True
        finally:
            try:
                if 'browser_context' in locals() and browser_context:
                    await browser_context.close()
                if 'playwright_instance' in locals() and playwright_instance:
                    await playwright_instance.stop()
            except Exception:
                pass

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_run())
    except Exception as ex:
        log(f"Error sign-in profil Chrome: {ex}")
        return False
    finally:
        try:
            loop.close()
        except Exception:
            pass



def connect_core_headless(email: str = "", password: str = "", on_log=None):
    """
    CONNECT — Login ke server inti via OAuth Google memakai NODRIVER.

    Memakai ALUR LOGIN YANG SAMA dengan proxy.py (terbukti bekerja):
      1. GET endpoint OAuth Google -> dapat URL Google OAuth.
      2. Buka URL itu di browser, isi email & password (dari profile.json).
      3. Tunggu redirect balik -> ambil cookie sesi (ctoken + sessionId).

    Kredensial diambil dari argumen; kalau kosong, dibaca dari profile.json.
    Berbeda dari versi lama yang mencoba memuat-ulang cookie Google antar
    browser (sering GAGAL karena cookie keamanan Google), versi ini login
    Google LANGSUNG di dalam konteks OAuth dalam SATU sesi browser.

    Return cookie string kalau sukses, None kalau gagal.
    """
    def log(msg):
        if on_log:
            on_log(msg)

    # Ambil identitas dari profile.json kalau tidak diberikan eksplisit.
    # password TIDAK lagi wajib: auth dilakukan dengan REUSE profil Chrome
    # (sesi Google sudah tersimpan di chrome_profile/ dari onboarding).
    if not email:
        prof = load_profile()
        email = email or prof.get("email", "")

    if not email:
        # email cuma untuk label/identitas; kalau kosong pun proxy tetap bisa
        # reuse profil. Pakai placeholder supaya alur tetap jalan.
        email = "profile@chrome"

    # Browser TERLIHAT lebih andal untuk Google OAuth (hindari blokir headless).
    proxy.HEADLESS = False

    try:
        log(f"Menyiapkan sesi inti (reuse profil Chrome) untuk {email} ...")

        # SELALU login sungguhan via Google OAuth (alur proxy.py).
        # Karena sesi Google sudah TERSIMPAN di profil Chrome persisten
        # (chrome_profile/) dari onboarding, langkah isi email/password Google
        # akan OTOMATIS DI-SKIP oleh _do_google_login() -> _already_authenticated().
        # Jadi user TIDAK perlu ketik ulang kredensial saat Connect.
        # login_account_blocking() menjalankan _login_one() di thread + event
        # loop terpisah, lalu mengembalikan cookie sesi zenmux (ctoken+sessionId).
        cookie_str = proxy.login_account_blocking(email, password="")
    except Exception as ex:
        log(f"Error connect inti: {ex}")
        return None



    if cookie_str and proxy._cookie_str_complete(cookie_str):
        proxy.set_cookies(cookie_str)
        # Simpan akun aktif supaya proxy bisa auto-renew/relogin nanti.
        try:
            with proxy.COOKIES_LOCK:
                proxy.ACTIVE_ACCOUNT = (email, "")
        except Exception:
            pass
        log("OK-CORE: sesi inti siap (cookie lengkap).")
        return cookie_str

    if cookie_str:
        log("E-CORE-02: cookie didapat tapi belum lengkap (ctoken/sessionId).")
    else:
        log("E-CORE-01: gagal login sesi inti (cookie kosong).")
    return None




# ============================================================
#  Aplikasi
# ============================================================
class LLMoraApp:
    def __init__(self, page: ft.Page):
        self.page = page

        # ---- state ----
        self.hwid     = get_hwid()
        self.username = ""          # username / ID Telegram
        self.api_key         = ""   # API key proxy (dari /api/activate)
        self.google_email    = ""
        self.google_connected = False  # True kalau profil Chrome sudah login Google
        self.license_key     = ""
        self.connected  = False

        self.remaining  = DEFAULT_USAGE_SECONDS
        self._timer_stop = threading.Event()

        # ---- settings (bisa diubah di tab Settings) ----
        self.proxy_host  = DEFAULT_PROXY_HOST
        self.proxy_port  = DEFAULT_PROXY_PORT
        self.base_url    = DEFAULT_BASE_URL
        self.log_visible = True
        self.active_tab  = 0  # 0=Dashboard, 1=Settings, 2=Profile
        self.log_view = ft.ListView(
            expand=True, spacing=2, auto_scroll=True,
            padding=ft.Padding.all(10),
        )
        self._log_buffer = []  # teks log mentah untuk fitur Copy Log

        # ---- muat profil terakhir ----
        prof = load_profile()
        if prof:
            self.username         = prof.get("username", "")
            self.license_key      = prof.get("license_key", "")
            self.api_key          = prof.get("api_key", "")
            self.hwid             = prof.get("hwid", self.hwid)   # bisa override
            self.google_email     = prof.get("email", "")
            self.google_connected = bool(prof.get("google_connected"))

        self._setup_window()


        # Kalau profil lengkap (sudah pernah login) -> langsung ke Home.
        if _profile_complete(prof):
            self.show_home()
        else:
            self.show_activation()

    # --------------------------------------------------------
    #  Persist profil — field: username, hwid, license_key, email
    # --------------------------------------------------------
    def _save_profile(self):
        save_profile({
            "username":         self.username,
            "hwid":             self.hwid,
            "license_key":      self.license_key,
            "api_key":          self.api_key,
            "email":            self.google_email,
            "google_connected": self.google_connected,
        })


    # --------------------------------------------------------
    #  Window
    # --------------------------------------------------------
    def _setup_window(self):
        p = self.page
        p.title      = APP_TITLE
        p.bgcolor    = C_BG
        p.padding    = 0
        p.theme_mode = ft.ThemeMode.DARK
        try:
            p.window.width      = WINDOW_W
            p.window.height     = WINDOW_H
            p.window.min_width  = WINDOW_W
            p.window.min_height = WINDOW_H
            p.window.resizable  = False
            p.window.maximizable = False
        except Exception:
            pass

    def _render(self, *controls):
        """Bersihkan halaman & tampilkan kontrol root baru."""
        self.page.clean()
        self.page.add(
            ft.Column(expand=True, spacing=0, controls=list(controls))
        )

    def _safe_update(self):
        try:
            self.page.update()
        except Exception:
            pass

    # --------------------------------------------------------
    #  Komponen reusable
    # --------------------------------------------------------
    def _header(self, subtitle: str) -> ft.Control:
        return ft.Container(
            padding=ft.Padding.only(left=20, right=20, top=22, bottom=8),
            content=ft.Column(
                spacing=2,
                controls=[
                    ft.Row(
                        spacing=8,
                        controls=[
                            ft.Container(
                                width=30, height=30, border_radius=8,
                                gradient=ft.LinearGradient(
                                    begin=ft.Alignment.TOP_LEFT,
                                    end=ft.Alignment.BOTTOM_RIGHT,
                                    colors=[C_PRIMARY, C_PRIMARY_2],
                                ),
                                content=ft.Icon(ft.Icons.AUTO_AWESOME,
                                                color="white", size=18),
                                alignment=ft.Alignment.CENTER,
                            ),
                            ft.Text(APP_TITLE, size=20,
                                    weight=ft.FontWeight.BOLD, color=C_TEXT),
                        ],
                    ),
                    ft.Text(subtitle, size=12, color=C_MUTED),
                ],
            ),
        )

    # ------------------------------------------------------------------
    #  _field — SATU definisi konsisten dipakai di seluruh aplikasi
    # ------------------------------------------------------------------
    def _field(self, label, hint, icon, password=False, read_only=False,
               value=""):
        return ft.TextField(
            label=label,
            hint_text=hint,
            value=value,
            password=password,
            can_reveal_password=password,
            read_only=read_only,
            prefix_icon=icon,
            border_color=C_SURFACE_2,
            focused_border_color=C_PRIMARY,
            color=C_TEXT,
            bgcolor=C_SURFACE,
            label_style=ft.TextStyle(color=C_MUTED, size=12),
            hint_style=ft.TextStyle(color=C_MUTED, size=12),
            text_size=13,
            content_padding=ft.Padding.symmetric(horizontal=12, vertical=14),
            border_radius=10,
        )

    # ------------------------------------------------------------------
    #  _btn — SATU helper tombol konsisten dipakai di SELURUH aplikasi.
    #         Menggantikan _primary_btn dan _action_btn lama.
    #
    #  Params:
    #    expand  — True  → tombol melebar mengisi ruang (ft.Row expand)
    #    width   — lebar eksplisit (default WINDOW_W - 40 kalau tidak expand)
    #    variant — "primary" | "secondary" | "danger" | "success"
    # ------------------------------------------------------------------
    def _btn(self, text, on_click, icon=None, *,
             variant="primary", expand=False, width=None, visible=True):
        bg, fg = BTN_COLORS.get(variant, BTN_COLORS["primary"])


        row_controls = []
        if icon:
            row_controls.append(ft.Icon(icon, size=18, color=fg))
        row_controls.append(
            ft.Text(text, size=14, weight=ft.FontWeight.W_600, color=fg)
        )

        # Lebar: kalau expand pakai expand=True, kalau tidak pakai explicit width.
        _width  = None if expand else (width or WINDOW_W - 40)
        _expand = expand

        return ft.Container(
            visible=visible,
            expand=_expand,
            width=_width,
            on_click=on_click,
            bgcolor=bg,
            border_radius=10,
            padding=ft.Padding.symmetric(vertical=14),
            alignment=ft.Alignment.CENTER,
            content=ft.Row(
                alignment=ft.MainAxisAlignment.CENTER, spacing=8,
                controls=row_controls,
            ),
        )

    def _toast(self, msg, color=C_ERR):
        """Notifikasi inline sederhana (kompatibel semua versi flet)."""
        if hasattr(self, "toast_text") and self.toast_text is not None:
            self.toast_box.bgcolor = color
            self.toast_text.value  = msg
            self.toast_box.visible = True
            self._safe_update()

            def hide():
                time.sleep(2.4)
                self.toast_box.visible = False
                self._safe_update()

            self.page.run_thread(hide)

    def _toast_holder(self):
        self.toast_text = ft.Text("", size=12, color="white")
        self.toast_box  = ft.Container(
            visible=False,
            margin=ft.Margin.symmetric(horizontal=20, vertical=4),
            padding=ft.Padding.symmetric(horizontal=14, vertical=10),
            border_radius=8,
            bgcolor=C_ERR,
            content=ft.Row(
                spacing=8,
                controls=[
                    ft.Icon(ft.Icons.INFO_OUTLINE, size=16, color="white"),
                    self.toast_text,
                ],
            ),
        )
        return self.toast_box

    def _footer(self):
        return ft.Container(
            padding=ft.Padding.only(bottom=12, top=4),
            alignment=ft.Alignment.CENTER,
            content=ft.Text("LLMora v0.1 • secured by HWID", size=10,
                            color=C_MUTED),
        )

    # --------------------------------------------------------
    #  PAGE 1: Activation
    # --------------------------------------------------------
    def show_activation(self):
        tg   = self._field("Username / ID Telegram", "@username atau 123456789",
                           ft.Icons.PERSON, value=self.username)
        hwid = self._field("HWID (otomatis terdeteksi)", "", ft.Icons.MEMORY,
                           read_only=True, value=self.hwid)
        key  = self._field("License Key", "Masukkan lisensi key Anda",
                           ft.Icons.VPN_KEY, password=True,
                           value=self.license_key)

        progress = ft.ProgressRing(width=18, height=18, stroke_width=2,
                                   color=C_PRIMARY, visible=False)

        def do_activate(e):
            if not (tg.value or "").strip():
                self._toast("Username/ID Telegram wajib diisi.")
                return
            if not (key.value or "").strip():
                self._toast("License Key wajib diisi.")
                return

            progress.visible = True
            self._safe_update()

            def worker():
                import urllib.request, urllib.error
                uname = (tg.value or "").strip().lstrip("@")
                lic = (key.value or "").strip()
                msg = "Aktivasi gagal."
                try:
                    payload = json.dumps({
                        "license_key": lic,
                        "hwid": self.hwid,
                        "telegram_username": uname,
                    }).encode("utf-8")
                    req = urllib.request.Request(
                        client_config.get_activation_url(),
                        data=payload,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    if data.get("success"):
                        self.username = uname
                        self.license_key = lic
                        self.api_key = data.get("api_key", "")
                        srv_base = (data.get("base_url") or "").strip().rstrip("/")
                        if srv_base:
                            self.base_url = f"{srv_base}/v1"
                        self._save_profile()
                        progress.visible = False
                        self._safe_update()
                        self.show_onboarding()
                        return
                    msg = (data.get("message") or data.get("error")
                           or "Lisensi tidak valid.")
                except urllib.error.HTTPError as ex:
                    try:
                        parsed = json.loads(ex.read().decode("utf-8", errors="replace"))
                        msg = parsed.get("message") or parsed.get("error") or str(ex)
                    except Exception:
                        msg = f"Server error: {ex}"
                except Exception as ex:
                    msg = f"Gagal hubungi server: {ex}"
                progress.visible = False
                self._toast(msg)
                self._safe_update()

            self.page.run_thread(worker)

        body = ft.Container(
            expand=True,
            padding=ft.Padding.symmetric(horizontal=20),
            content=ft.Column(
                spacing=14,
                scroll=ft.ScrollMode.AUTO,
                controls=[
                    ft.Container(height=4),
                    ft.Text("Aktivasi Perangkat", size=15,
                            weight=ft.FontWeight.W_600, color=C_TEXT),
                    ft.Text("Masukkan data berikut untuk mengaktifkan LLMora "
                            "di perangkat ini.", size=12, color=C_MUTED),
                    tg, hwid, key,
                    ft.Row([progress],
                           alignment=ft.MainAxisAlignment.CENTER),
                    self._btn("Activate", do_activate, ft.Icons.LOCK_OPEN),
                ],
            ),
        )

        self._render(
            self._header("Aktivasi lisensi"),
            self._toast_holder(),
            body,
            self._footer(),
        )

    # --------------------------------------------------------
    #  PAGE 2: Onboarding (perkenalan + email google)
    # --------------------------------------------------------
    def show_onboarding(self):
        # --- Step intro LLMora ---
        intro = ft.Container(
            visible=True,
            padding=ft.Padding.symmetric(horizontal=24),
            content=ft.Column(
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=16,
                controls=[
                    ft.Container(height=20),
                    ft.Container(
                        width=90, height=90, border_radius=24,
                        gradient=ft.LinearGradient(
                            begin=ft.Alignment.TOP_LEFT,
                            end=ft.Alignment.BOTTOM_RIGHT,
                            colors=[C_PRIMARY, C_PRIMARY_2],
                        ),
                        content=ft.Icon(ft.Icons.AUTO_AWESOME, color="white",
                                        size=46),
                        alignment=ft.Alignment.CENTER,
                    ),
                    ft.Text("Selamat datang di LLMora", size=18,
                            weight=ft.FontWeight.BOLD, color=C_TEXT,
                            text_align=ft.TextAlign.CENTER),
                    ft.Text(
                        "LLMora menghubungkan Anda ke model AI premium melalui "
                        "proxy lokal yang aman. Cukup login sekali, lalu nikmati "
                        "akses langsung dari editor favorit Anda.",
                        size=13, color=C_MUTED, text_align=ft.TextAlign.CENTER,
                    ),
                ],
            ),
        )

        # --- Step disclaimer (3 bahasa) ---
        disclaimer = ft.Container(
            visible=False,
            padding=ft.Padding.symmetric(horizontal=20),
            content=ft.Column(
                spacing=10,
                controls=[
                    ft.Row(
                        spacing=8,
                        controls=[
                            ft.Icon(ft.Icons.GAVEL, size=18, color=C_WARN),
                            ft.Text("Syarat & Ketentuan", size=15,
                                    weight=ft.FontWeight.W_600, color=C_TEXT),
                        ],
                    ),
                    ft.Container(
                        height=300,
                        bgcolor=C_SURFACE,
                        border_radius=10,
                        padding=ft.Padding.all(12),
                        content=ft.Column(
                            scroll=ft.ScrollMode.AUTO,
                            controls=[
                                ft.Text(DISCLAIMER_TEXT, size=11,
                                        color=C_MUTED, selectable=True),
                            ],
                        ),
                    ),
                ],
            ),
        )

        # --- Step CONNECT PROFIL GOOGLE (cukup 1 tombol, TANPA email/password) ---
        opening     = ft.ProgressRing(width=18, height=18, stroke_width=2,
                                      color=C_PRIMARY, visible=False)
        open_status = ft.Text("", size=12, color=C_MUTED)

        gmail_step = ft.Container(
            visible=False,
            padding=ft.Padding.symmetric(horizontal=20),
            content=ft.Column(
                spacing=14,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Container(
                        width=70, height=70, border_radius=18,
                        bgcolor=C_SURFACE,
                        content=ft.Icon(ft.Icons.ACCOUNT_CIRCLE, color=C_PRIMARY,
                                        size=40),
                        alignment=ft.Alignment.CENTER,
                    ),
                    ft.Text("Hubungkan Akun Google", size=15,
                            weight=ft.FontWeight.W_600, color=C_TEXT,
                            text_align=ft.TextAlign.CENTER),
                    ft.Text(
                        "Klik tombol di bawah. Jendela Chrome akan terbuka di "
                        "halaman sign-in PROFIL Chrome. Cukup klik 'Sign in' / "
                        "pilih akun Google Anda SEKALI saja — tidak perlu "
                        "mengetik email/password di sini. Akun Anda akan "
                        "tersimpan di profil browser untuk dipakai otomatis.",
                        size=12, color=C_MUTED, text_align=ft.TextAlign.CENTER,
                    ),
                    ft.Row([opening, open_status],
                           alignment=ft.MainAxisAlignment.CENTER, spacing=8),
                ],
            ),
        )

        def go_to_disclaimer(e):
            intro.visible      = False
            disclaimer.visible = True
            next_btn.visible   = False
            agree_btn.visible  = True
            self._safe_update()

        def go_to_gmail(e):
            disclaimer.visible = False
            gmail_step.visible = True
            agree_btn.visible  = False
            open_btn.visible   = True
            self._safe_update()

        # Flag untuk tombol "Saya sudah melakukan" (lanjut manual).
        self._signin_done_flag = {"done": False}

        def open_gmail(e):
            opening.visible    = True
            open_status.value  = "Membuka jendela sign-in profil Chrome..."
            open_status.color  = C_MUTED
            open_btn.visible   = False
            done_btn.visible   = True   # munculkan tombol "Saya sudah melakukan"
            self._signin_done_flag["done"] = False
            self._safe_update()

            def set_status(msg, color=C_MUTED):
                open_status.value = msg
                open_status.color = color
                self._safe_update()

            def worker():
                # ONBOARDING: buka sign-in PROFIL Chrome (auto-klik "Continue as").
                # Tombol "Saya sudah melakukan" -> should_stop True -> lanjut.
                ok = login_google_visible(
                    on_log=lambda m: set_status(m, C_MUTED),
                    should_stop=lambda: self._signin_done_flag["done"],
                )
                opening.visible = False
                done_btn.visible = False
                if ok:
                    # Ambil email akun dari profil Chrome (untuk identitas saja).
                    detected = detect_profile_email()
                    if detected:
                        self.google_email = detected
                    else:
                        self.google_email = "(Tersimpan di Chrome)"
                    self.google_connected = True
                    set_status(f"Akun terhubung: {self.google_email}", C_OK)
                    self._save_profile()  # simpan google_connected + email
                    self._safe_update()
                    time.sleep(0.8)
                    self.show_home()
                else:
                    set_status("Gagal membuka jendela. Coba lagi.", C_ERR)
                    open_btn.visible = True
                    self._safe_update()

            self.page.run_thread(worker)

        def signin_done(e):
            # User menandai sudah klik "Continue as ..." -> hentikan loop tunggu.
            self._signin_done_flag["done"] = True
            done_btn.visible = False
            open_status.value = "Menyelesaikan & menyimpan profil..."
            open_status.color = C_MUTED
            self._safe_update()

        next_btn  = self._btn("Mulai", go_to_disclaimer, ft.Icons.ARROW_FORWARD)
        agree_btn = self._btn("Saya Setuju", go_to_gmail,
                              ft.Icons.CHECK, visible=False)
        open_btn  = self._btn("Hubungkan Akun Google", open_gmail,
                              ft.Icons.OPEN_IN_BROWSER, visible=False)
        done_btn  = self._btn("Saya sudah melakukan", signin_done,
                              ft.Icons.CHECK_CIRCLE, variant="success",
                              visible=False)



        self._render(
            self._header("Perkenalan & login"),
            self._toast_holder(),
            ft.Container(
                expand=True,
                content=ft.Column(
                    expand=True,
                    controls=[intro, disclaimer, gmail_step],
                ),
            ),
            ft.Container(
                padding=ft.Padding.symmetric(horizontal=20, vertical=10),
                content=ft.Column([next_btn, agree_btn, open_btn, done_btn],
                                  spacing=8),

            ),
            self._footer(),
        )

    # --------------------------------------------------------
    #  PAGE 3: Home (loading + countdown + connect/stop + log)
    # --------------------------------------------------------
    def show_home(self):
        # ---- Ring + jam ----
        # Ring mulai PENUH (value=1.0) = waktu tersedia.
        # Saat countdown berjalan ring BERKURANG dari penuh → habis.
        # Jika belum connect, tetap tampilkan penuh (sesuai sisa waktu).
        init_ring = (self.remaining / DEFAULT_USAGE_SECONDS) if DEFAULT_USAGE_SECONDS else 1.0
        self.ring = ft.ProgressRing(
            width=150, height=150, stroke_width=8,
            color=C_PRIMARY, bgcolor=C_SURFACE_2,
            value=init_ring,   # 1.0 = penuh, 0.0 = habis
        )
        self.clock_text = ft.Text(
            self._fmt_time(self.remaining), size=28,
            weight=ft.FontWeight.BOLD, color=C_TEXT,
        )
        self.status_text = ft.Text("Disconnected", size=12, color=C_MUTED)

        ring_stack = ft.Stack(
            width=150, height=150,
            controls=[
                self.ring,
                ft.Container(
                    width=150, height=150, alignment=ft.Alignment.CENTER,
                    content=ft.Column(
                        alignment=ft.MainAxisAlignment.CENTER,
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                        spacing=0,
                        controls=[
                            self.clock_text,
                            ft.Text("tersisa", size=11, color=C_MUTED),
                        ],
                    ),
                ),
            ],
        )

        self.connect_btn = self._btn(
            "Connect", self.toggle_connect, ft.Icons.PLAY_ARROW,
            variant="success",
        )

        # ---- Kartu API Key + Base URL (untuk disalin ke Cline/Roo) ----
        self.api_key_visible = False

        def _mask(v):
            return (v[:10] + "…") if (v and len(v) > 12) else (v or "-")

        self.api_key_text = ft.Text(
            _mask(self.api_key), size=11, color=C_OK,
            selectable=True, font_family="monospace",
        )

        def toggle_api_key(e):
            self.api_key_visible = not self.api_key_visible
            self.api_key_text.value = self.api_key if self.api_key_visible else _mask(self.api_key)
            self.api_key_toggle_btn.content = "Sembunyikan" if self.api_key_visible else "Tampilkan"
            self._safe_update()

        self.api_key_toggle_btn = ft.TextButton(
            content="Tampilkan", on_click=toggle_api_key,
            style=ft.ButtonStyle(color={"": C_PRIMARY}, padding=ft.Padding.all(2)),
        )

        def _copy_icon(getter, label):
            return ft.Container(
                on_click=lambda e: self._copy_text(getter(), label),
                bgcolor=C_SURFACE_2, border_radius=6, padding=ft.Padding.all(4),
                content=ft.Icon(ft.Icons.CONTENT_COPY, size=14, color=C_TEXT),
            )

        apikey_card = ft.Container(
            bgcolor=C_SURFACE, border_radius=10, padding=ft.Padding.all(14),
            content=ft.Column(
                spacing=8,
                controls=[
                    ft.Row(
                        spacing=6,
                        controls=[
                            ft.Icon(ft.Icons.KEY, size=14, color=C_OK),
                            ft.Text("API Key", size=12, weight=ft.FontWeight.W_600,
                                    color=C_TEXT),
                            ft.Container(expand=True),
                            self.api_key_toggle_btn,
                            _copy_icon(lambda: self.api_key, "API Key"),
                        ],
                    ),
                    self.api_key_text,
                    ft.Row(
                        spacing=6,
                        controls=[
                            ft.Icon(ft.Icons.LINK, size=12, color=C_MUTED),
                            ft.Text("Base URL:", size=10, color=C_MUTED),
                            ft.Text(self.base_url, size=10, color=C_PRIMARY_2,
                                    selectable=True, font_family="monospace", expand=True),
                            _copy_icon(lambda: self.base_url, "Base URL"),
                        ],
                    ),
                ],
            ),
        )

        self.dashboard = ft.Container(
            padding=ft.Padding.symmetric(horizontal=20, vertical=10),
            content=ft.Column(
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=18,
                controls=[
                    ft.Container(height=10),
                    apikey_card,
                    ring_stack,
                    self.status_text,
                    ft.Container(height=6),
                    self.connect_btn,
                    ft.Row(
                        alignment=ft.MainAxisAlignment.CENTER, spacing=6,
                        controls=[
                            ft.Icon(ft.Icons.PERSON, size=14, color=C_MUTED),
                            ft.Text(self.username or "-", size=11,
                                    color=C_MUTED),
                            ft.Container(width=8),
                            ft.Icon(ft.Icons.MAIL, size=14, color=C_MUTED),
                            ft.Text(self.google_email or "-", size=11,
                                    color=C_MUTED),
                        ],
                    ),
                ],
            ),
        )

        # ---- Settings panel ----
        self.settings_panel = self._build_settings_panel()

        # ---- Profile panel ----
        self.profile_panel = self._build_profile_panel()

        # ---- Tab bar (Dashboard / Settings / Profile) ----
        self.tabs = []
        tab_defs = [
            (ft.Icons.SPACE_DASHBOARD, "Dashboard"),
            (ft.Icons.SETTINGS, "Settings"),
            (ft.Icons.PERSON, "Profile"),
        ]
        tab_row = []
        for i, (icon, label) in enumerate(tab_defs):
            active = (i == 0)
            tab = ft.Container(
                expand=True, alignment=ft.Alignment.CENTER,
                padding=ft.Padding.symmetric(vertical=8), border_radius=8,
                bgcolor=C_PRIMARY if active else C_SURFACE,
                on_click=lambda e, idx=i: self._switch_tab(idx),
                content=ft.Row(
                    alignment=ft.MainAxisAlignment.CENTER, spacing=5,
                    controls=[
                        ft.Icon(icon, size=14,
                                color="white" if active else C_MUTED),
                        ft.Text(label, size=11,
                                color="white" if active else C_MUTED,
                                weight=ft.FontWeight.W_600),
                    ],
                ),
            )
            self.tabs.append(tab)
            tab_row.append(tab)

        switch = ft.Container(
            margin=ft.Margin.symmetric(horizontal=20, vertical=4),
            padding=ft.Padding.all(4),
            border_radius=10, bgcolor=C_SURFACE,
            content=ft.Row(spacing=4, controls=tab_row),
        )

        self._render(
            self._header("Dashboard"),
            self._toast_holder(),
            switch,
            ft.Container(
                expand=True,
                content=ft.Stack(
                    expand=True,
                    controls=[self.dashboard, self.settings_panel,
                              self.profile_panel],
                ),
            ),
        )
        self._log("OK-INIT: UI siap. Klik Connect untuk memulai.", C_MUTED)

    # --------------------------------------------------------
    #  Settings panel
    # --------------------------------------------------------
    def _build_settings_panel(self):
        # Base URL otomatis dihitung dari Host + Port (read-only, tidak bisa edit).
        def compute_base_url():
            host = (self.host_field.value or "").strip() or DEFAULT_PROXY_HOST
            port = (self.port_field.value or "").strip() or DEFAULT_PROXY_PORT
            self.base_url = f"http://{host}:{port}/v1"
            return self.base_url

        def on_proxy_change(e):
            # Host/Port berubah -> Base URL ikut berubah otomatis.
            self.baseurl_field.value = compute_base_url()
            self._safe_update()

        self.host_field = self._field("Host", "127.0.0.1", ft.Icons.DNS,
                                      value=self.proxy_host)
        self.host_field.on_change = on_proxy_change

        self.port_field = self._field("Port", "8000", ft.Icons.SETTINGS_ETHERNET,
                                      value=self.proxy_port)
        self.port_field.on_change = on_proxy_change

        # Base URL: READ-ONLY (ikut Host/Port), dengan tombol Copy.
        self.baseurl_field = self._field("Base URL (otomatis)", DEFAULT_BASE_URL,
                                         ft.Icons.LINK, read_only=True,
                                         value=self.base_url)
        baseurl_row = ft.Row(
            spacing=8,
            controls=[
                ft.Container(expand=True, content=self.baseurl_field),
                ft.Container(
                    on_click=lambda e: self._copy_text(self.baseurl_field.value,
                                                       "Base URL"),
                    bgcolor=C_SURFACE_2, border_radius=10,
                    padding=ft.Padding.all(14),
                    alignment=ft.Alignment.CENTER,
                    content=ft.Icon(ft.Icons.CONTENT_COPY, size=18,
                                    color=C_TEXT),
                ),
            ],
        )

        self.set_email    = self._field("Email Google", "nama@gmail.com",
                                        ft.Icons.MAIL, value=self.google_email)
        self.test_status = ft.Text("", size=11, color=C_MUTED)
        test_ring = ft.ProgressRing(width=16, height=16, stroke_width=2,
                                    color=C_PRIMARY, visible=False)

        def save_settings(e):
            self.proxy_host      = (self.host_field.value or "").strip()
            raw_port             = (self.port_field.value or "").strip()
            if not raw_port.isdigit() or not (1 <= int(raw_port) <= 65535):
                self._toast("Port harus angka 1-65535.", C_ERR)
                return
            self.proxy_port      = raw_port
            self.base_url        = (self.baseurl_field.value or "").strip()
            self.google_email    = (self.set_email.value or "").strip()
            self._save_profile()  # persist perubahan email
            self._toast("Pengaturan disimpan.", C_OK)

        def test_login(e):
            if not is_gmail(self.set_email.value or ""):
                self._toast("Email harus @gmail.com")
                return
            test_ring.visible         = True
            self.test_status.value    = "Menguji login Google..."
            self.test_status.color    = C_MUTED
            self._safe_update()

            def worker():
                ok = login_google_visible(
                    self.set_email.value.strip(), "",
                    on_log=lambda m: self._set_test_status(m, C_MUTED),
                )
                test_ring.visible = False
                if ok:
                    self.google_email    = self.set_email.value.strip()
                    self._set_test_status("Test login BERHASIL.", C_OK)
                else:
                    self._set_test_status("Test login GAGAL.", C_ERR)

            self.page.run_thread(worker)

        def toggle_log(e):
            self.log_visible = not self.log_visible
            self.settings_log_box.visible = self.log_visible
            self.toggle_log_btn.content.controls[0].name = (
                ft.Icons.VISIBILITY_OFF if self.log_visible
                else ft.Icons.VISIBILITY
            )
            self.toggle_log_btn.content.controls[1].value = (
                "Sembunyikan Log" if self.log_visible else "Tampilkan Log"
            )
            self._safe_update()

        self.settings_log_box = ft.Container(
            visible=self.log_visible,
            height=140, bgcolor="#15151f", border_radius=8,
            content=self.log_view,
        )

        # Toggle log — konsisten: pakai padding vertikal 14 seperti _btn
        self.toggle_log_btn = ft.Container(
            on_click=toggle_log,
            bgcolor=C_SURFACE_2, border_radius=10,
            padding=ft.Padding.symmetric(vertical=14),
            alignment=ft.Alignment.CENTER,
            content=ft.Row(
                alignment=ft.MainAxisAlignment.CENTER, spacing=8,
                controls=[
                    ft.Icon(ft.Icons.VISIBILITY_OFF, size=18, color=C_TEXT),
                    ft.Text("Sembunyikan Log", size=14,
                            weight=ft.FontWeight.W_600, color=C_TEXT),
                ],
            ),
        )

        return ft.Container(
            visible=False,
            padding=ft.Padding.symmetric(horizontal=20, vertical=8),
            content=ft.Column(
                spacing=12,
                scroll=ft.ScrollMode.AUTO,
                controls=[
                    # --- Proxy ---
                    ft.Text("Proxy", size=13, weight=ft.FontWeight.W_600,
                            color=C_TEXT),
                    self.host_field,
                    self.port_field,
                    baseurl_row,
                    ft.Divider(height=1, color=C_SURFACE_2),

                    # --- Akun Google ---
                    ft.Text("Akun Google", size=13,
                            weight=ft.FontWeight.W_600, color=C_TEXT),
                    self.set_email,
                    ft.Row(
                        spacing=8,
                        controls=[
                            self._btn("Test Login", test_login, ft.Icons.LOGIN,
                                      variant="primary", expand=True),
                            self._btn("Simpan", save_settings, ft.Icons.SAVE,
                                      variant="secondary", expand=True),
                        ],
                    ),
                    ft.Row([test_ring, self.test_status], spacing=8),
                    ft.Divider(height=1, color=C_SURFACE_2),

                    # --- Log ---
                    ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            ft.Text("Log", size=13,
                                    weight=ft.FontWeight.W_600, color=C_TEXT),
                            ft.Container(
                                on_click=self._copy_log,
                                bgcolor=C_SURFACE_2, border_radius=8,
                                padding=ft.Padding.symmetric(
                                    horizontal=10, vertical=6),
                                content=ft.Row(
                                    spacing=4,
                                    controls=[
                                        ft.Icon(ft.Icons.CONTENT_COPY,
                                                size=14, color=C_TEXT),
                                        ft.Text("Copy", size=11, color=C_TEXT),
                                    ],
                                ),
                            ),
                        ],
                    ),
                    self.toggle_log_btn,
                    self.settings_log_box,
                ],
            ),
        )

    def _set_test_status(self, msg, color=C_MUTED):
        try:
            self.test_status.value = msg
            self.test_status.color = color
            self._safe_update()
        except Exception:
            pass

    # --------------------------------------------------------
    #  Profile panel — menampilkan semua field profile.json
    # --------------------------------------------------------
    def _build_profile_panel(self):
        def info_row(icon, label, value, secret=False):
            display = ("•" * min(len(value or ""), 16)) if secret else (value or "-")
            return ft.Container(
                bgcolor=C_SURFACE, border_radius=10,
                padding=ft.Padding.all(12),
                content=ft.Row(
                    spacing=10,
                    controls=[
                        ft.Icon(icon, size=20, color=C_PRIMARY),
                        ft.Column(
                            spacing=2,
                            controls=[
                                ft.Text(label, size=11, color=C_MUTED),
                                ft.Text(display, size=13, color=C_TEXT,
                                        weight=ft.FontWeight.W_600,
                                        selectable=not secret),
                            ],
                        ),
                    ],
                ),
            )

        def do_logout(e):
            """Hapus profil dan kembali ke halaman aktivasi."""
            try:
                if os.path.exists(PROFILE_FILE):
                    os.remove(PROFILE_FILE)
            except Exception:
                pass
            # Reset state
            self.username        = ""
            self.license_key     = ""
            self.google_email    = ""
            self.remaining       = DEFAULT_USAGE_SECONDS
            self._timer_stop.set()
            self.connected = False
            self.show_activation()

        return ft.Container(
            visible=False,
            padding=ft.Padding.symmetric(horizontal=20, vertical=12),
            content=ft.Column(
                spacing=12,
                scroll=ft.ScrollMode.AUTO,
                controls=[
                    # Avatar
                    ft.Container(
                        alignment=ft.Alignment.CENTER,
                        content=ft.Container(
                            width=70, height=70, border_radius=35,
                            gradient=ft.LinearGradient(
                                begin=ft.Alignment.TOP_LEFT,
                                end=ft.Alignment.BOTTOM_RIGHT,
                                colors=[C_PRIMARY, C_PRIMARY_2],
                            ),
                            content=ft.Icon(ft.Icons.PERSON, color="white",
                                            size=38),
                            alignment=ft.Alignment.CENTER,
                        ),
                    ),

                    # Info fields — semua 5 field profile.json
                    info_row(ft.Icons.PERSON, "Username / ID Telegram",
                             self.username),
                    info_row(ft.Icons.MEMORY, "HWID Device", self.hwid),
                    info_row(ft.Icons.VPN_KEY, "License Key",
                             self.license_key, secret=True),
                    info_row(ft.Icons.MAIL, "Email Google",
                             self.google_email),

                    ft.Container(height=4),

                    # Tombol logout — konsisten pakai _btn
                    self._btn("Logout / Ganti Akun", do_logout,
                              ft.Icons.LOGOUT, variant="danger"),
                ],
            ),
        )

    def _switch_tab(self, idx: int):
        self.active_tab = idx
        self.dashboard.visible      = (idx == 0)
        self.settings_panel.visible = (idx == 1)
        self.profile_panel.visible  = (idx == 2)
        for i, tab in enumerate(self.tabs):
            active = (i == idx)
            tab.bgcolor = C_PRIMARY if active else C_SURFACE
            tab.content.controls[0].color = "white" if active else C_MUTED
            tab.content.controls[1].color = "white" if active else C_MUTED
        self._safe_update()

    # --------------------------------------------------------
    #  Connect / Stop
    # --------------------------------------------------------
    def toggle_connect(self, e):
        if not self.connected:
            self._start_connection()
        else:
            self._stop_connection()

    def _set_connect_btn(self, text, icon, variant):
        bg, fg = BTN_COLORS.get(variant, BTN_COLORS["primary"])
        row = self.connect_btn.content

        row.controls[0].name  = icon
        row.controls[0].color = fg
        row.controls[1].value = text
        row.controls[1].color = fg
        self.connect_btn.bgcolor = bg

    def _start_connection(self):
        # Fase "connecting": login sesi inti (headless) dulu, baru proxy jalan.
        self.status_text.value = "Menghubungkan..."
        self.status_text.color = C_WARN
        self._set_connect_btn("Menghubungkan...", ft.Icons.HOURGLASS_TOP,
                              "secondary")
        self._safe_update()

        def worker():
            self._log("Menyiapkan sesi inti...", C_PRIMARY)
            # CONNECT: login sesi inti (OAuth Google) memakai email & password
            # dari profil (profile.json), dengan alur login yang sama persis
            # seperti proxy.py. (lihat CODES.md)
            cookie_str = connect_core_headless(
                email=self.google_email,
                password="",
                on_log=lambda m: self._log(f"[CORE] {m}", C_MUTED),
            )

            if not cookie_str:
                self._log("E-CONN: gagal menyiapkan sesi. Coba lagi.", C_ERR)
                self.connected = False
                self.status_text.value = "Gagal terhubung"
                self.status_text.color = C_ERR
                self._set_connect_btn("Connect", ft.Icons.PLAY_ARROW, "success")
                self._safe_update()
                return

            # Jalankan SERVER PROXY (FastAPI/uvicorn) di thread background.
            # INI yang melayani http://host:port/v1/... — tanpa ini client
            # (OpenAI/Cline) akan dapat 'Connection error'.
            self._log("Menjalankan service lokal...", C_PRIMARY)
            host = self.proxy_host or DEFAULT_PROXY_HOST
            try:
                port = int(self.proxy_port or DEFAULT_PROXY_PORT)
            except ValueError:
                port = int(DEFAULT_PROXY_PORT)

            ok_srv = PROXY_SERVER.start(
                host, port,
                on_log=lambda m: self._log(f"[SVC] {m}", C_MUTED),
            )
            if not ok_srv:
                self._log("E-SVC: gagal menjalankan server proxy.", C_ERR)
                self.connected = False
                self.status_text.value = "Gagal menjalankan service"
                self.status_text.color = C_ERR
                self._set_connect_btn("Connect", ft.Icons.PLAY_ARROW, "success")
                self._safe_update()
                return

            self.connected = True
            self.status_text.value = "Connected — service berjalan"
            self.status_text.color = C_OK
            self._set_connect_btn("Stop", ft.Icons.STOP, "danger")
            self._safe_update()

            self._log(f"OK-SVC: service aktif di {self.base_url}", C_OK)

            self._timer_stop.clear()
            self.page.run_thread(self._countdown)


        self.page.run_thread(worker)

    def _stop_connection(self):
        self.connected = False
        self.status_text.value = "Disconnected"
        self.status_text.color = C_MUTED
        self._set_connect_btn("Connect", ft.Icons.PLAY_ARROW, "success")
        self._safe_update()

        self._timer_stop.set()
        # Hentikan server proxy (uvicorn) yang berjalan di thread background.
        try:
            PROXY_SERVER.stop()
        except Exception as ex:
            self._log(f"Gagal menghentikan server: {ex}", C_ERR)
        self._log("Proxy dihentikan.", C_WARN)


    # --------------------------------------------------------
    #  Countdown — ring PENUH (1.0) → HABIS (0.0)
    # --------------------------------------------------------
    def _countdown(self):
        total = DEFAULT_USAGE_SECONDS
        poll_counter = 0
        while not self._timer_stop.is_set() and self.remaining > 0:
            self.clock_text.value = self._fmt_time(self.remaining)
            self.ring.value = (self.remaining / total) if total else 0
            self._safe_update()
            time.sleep(1)
            self.remaining -= 1
            poll_counter += 1

            if poll_counter >= 10:
                poll_counter = 0
                synced = self._fetch_license_info()
                if synced is not None:
                    self.remaining = synced
                    total = max(total, synced)

        if self.remaining <= 0:
            self.clock_text.value  = "00:00:00"
            self.ring.value        = 0
            self.status_text.value = "Waktu pemakaian habis"
            self.status_text.color = C_ERR

            self._log("E-TIME: waktu pemakaian habis — service dihentikan.",
                      C_ERR)
            self.connected = False
            try:
                PROXY_SERVER.stop()
            except Exception as ex:
                self._log(f"Gagal menghentikan server: {ex}", C_ERR)
            self._set_connect_btn("Connect", ft.Icons.PLAY_ARROW, "success")
            self._safe_update()

    def _fetch_license_info(self):
        import urllib.request, urllib.error
        host = self.proxy_host or DEFAULT_PROXY_HOST
        try:
            port = int(self.proxy_port or DEFAULT_PROXY_PORT)
        except ValueError:
            port = int(DEFAULT_PROXY_PORT)
        url = f"http://{host}:{port}/license-info"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode())
            rem = int(data.get("remaining_seconds") or 0)
            tier = data.get("tier")
            rpm = int(data.get("rate_limit_per_minute") or 10)
            if tier:
                self._log(f"Sync: {tier.upper()} | sisa {self._fmt_time(rem)} | {rpm} rpm", C_MUTED)
            return rem
        except Exception:
            return None

    # --------------------------------------------------------
    #  Util
    # --------------------------------------------------------
    def _fmt_time(self, seconds: int) -> str:
        return str(timedelta(seconds=max(0, int(seconds)))).rjust(8, "0")

    def _log(self, msg: str, color=C_TEXT):
        ts   = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        # Simpan ke buffer teks (untuk fitur Copy Log).
        self._log_buffer.append(line)
        self.log_view.controls.append(
            ft.Text(line, size=11, color=color,
                    font_family="Consolas", selectable=True)
        )
        self._safe_update()

    def _set_clipboard(self, text: str) -> bool:
        """
        Salin teks ke clipboard, kompatibel lintas versi flet.
        - flet >= 0.70: page.clipboard.set() (async) -> dijalankan via run_task.
        - fallback: clipboard OS (Windows 'clip' / tk) kalau API flet tak ada.
        Return True kalau berhasil dijadwalkan/ditulis.
        """
        text = text or ""
        # 1) API flet 0.80: page.clipboard.set (async)
        try:
            cb = getattr(self.page, "clipboard", None)
            if cb is not None and hasattr(cb, "set"):
                self.page.run_task(cb.set, text)
                return True
        except Exception:
            pass
        # 2) API lama: page.set_clipboard
        try:
            if hasattr(self.page, "set_clipboard"):
                self.page.set_clipboard(text)
                return True
        except Exception:
            pass
        # 3) Fallback OS (Windows): pipe ke 'clip'
        try:
            import subprocess
            p = subprocess.Popen("clip", stdin=subprocess.PIPE, shell=True)
            p.communicate(input=text.encode("utf-16le"))
            return True
        except Exception:
            return False

    def _copy_log(self, e=None):
        """Salin seluruh isi log ke clipboard."""
        if self._set_clipboard("\n".join(self._log_buffer)):
            self._toast("Log disalin ke clipboard.", C_OK)
        else:
            self._toast("Gagal menyalin log.")

    def _copy_text(self, text: str, label: str = "Teks"):
        """Salin teks apa pun ke clipboard."""
        if self._set_clipboard(text or ""):
            self._toast(f"{label} disalin.", C_OK)
        else:
            self._toast(f"Gagal menyalin {label.lower()}.")


def main(page: ft.Page):
    LLMoraApp(page)


if __name__ == "__main__":
    ft.run(main)

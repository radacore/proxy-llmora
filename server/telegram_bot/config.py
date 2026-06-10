import os
from dotenv import load_dotenv

load_dotenv()

_BOT_DIR = os.path.dirname(os.path.abspath(__file__))


class Config:
    # Telegram
    TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    ADMIN_IDS: list[int] = [
        int(x.strip())
        for x in os.getenv("ADMIN_IDS", "").split(",")
        if x.strip().isdigit()
    ]

    _DB_FILENAME: str = os.getenv("DB_FILENAME", "zenmux_bot.db")
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://localhost:5432/llmora_dev",
    )
    DATABASE_URL_SYNC: str = os.getenv(
        "DATABASE_URL_SYNC",
        DATABASE_URL.replace("postgresql+asyncpg", "postgresql+psycopg", 1),
    )

    # Proxy
    PROXY_DEFAULT_HOST: str = os.getenv("PROXY_DEFAULT_HOST", "127.0.0.1")
    PROXY_DEFAULT_PORT: int = int(os.getenv("PROXY_DEFAULT_PORT", "8000"))
    PROXY_SCRIPT_PATH: str = os.getenv("PROXY_SCRIPT_PATH", "../proxy.py")
    ACCOUNTS_FILE: str = os.getenv("ACCOUNTS_FILE", "../accounts.txt")
    PROXY_PUBLIC_URL: str = os.getenv(
        "PROXY_PUBLIC_URL",
        "http://127.0.0.1:8000",
    )

    # Payment — KlikQRIS
    PAYMENT_GATEWAY: str = os.getenv("PAYMENT_GATEWAY", "klikqris")
    KLIKQRIS_API_KEY: str = os.getenv("KLIKQRIS_API_KEY", "")
    KLIKQRIS_MERCHANT_ID: str = os.getenv("KLIKQRIS_MERCHANT_ID", "")
    KLIKQRIS_BASE_URL: str = os.getenv("KLIKQRIS_BASE_URL", "https://klikqris.com/api")
    KLIKQRIS_WEBHOOK_SECRET: str = os.getenv("KLIKQRIS_WEBHOOK_SECRET", "")
    PAYMENT_WEBHOOK_PORT: int = int(os.getenv("PAYMENT_WEBHOOK_PORT", "8080"))
    PAYMENT_WEBHOOK_URL: str = os.getenv("PAYMENT_WEBHOOK_URL", "")

    # Webhook server bind host (0.0.0.0 = dengarkan semua interface di VPS)
    WEBHOOK_HOST: str = os.getenv("WEBHOOK_HOST", "0.0.0.0")

    # Admin (panel web /api/admin) — kredensial awal WAJIB dari .env, tanpa default.
    # Dipakai _ensure_admin_seed() untuk seed baris pertama tabel admin_users.
    ADMIN_EMAIL: str = os.getenv("ADMIN_EMAIL", "")
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "")

    # Shared secret antar proxy lokal <-> server (lindungi /api/proxy/*)
    PROXY_SHARED_SECRET: str = os.getenv("PROXY_SHARED_SECRET", "")

    # Donate billing
    ADMIN_FEE: float = float(os.getenv("ADMIN_FEE", "2500"))

    # Sistem
    MAX_DEVICES_PER_USER: int = int(os.getenv("MAX_DEVICES_PER_USER", "2"))
    DEFAULT_TOKEN_LIMIT: int = int(os.getenv("DEFAULT_TOKEN_LIMIT", "128000"))
    DEFAULT_SESSION_DURATION: int = int(os.getenv("DEFAULT_SESSION_DURATION", "3600"))
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")


config = Config()

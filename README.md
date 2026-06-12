# LLMora

LLM proxy dengan sistem donasi berbasis paket harian. User membeli akses harian (Basic/Pro) melalui Telegram bot, menjalankan proxy lokal di desktop, dan menggunakannya sebagai endpoint OpenAI-compatible untuk tools AI seperti Cline, Roo Code, atau OpenCode.

## Arsitektur

```
┌─────────────────────────────────────────────────────────┐
│  USER DESKTOP                                           │
│  ┌──────────────┐    ┌──────────────────────────────┐   │
│  │  app.py       │───▶│  proxy.py (FastAPI :8000)    │   │
│  │  (Flet GUI)   │    │  OpenAI-compatible endpoint  │   │
│  └──────┬───────┘    └──────────────┬───────────────┘   │
│         │ activate                  │ authorize + forward│
└─────────┼───────────────────────────┼───────────────────┘
          │                           │
          ▼                           ▼
┌─────────────────────────────────────────────────────────┐
│  SERVER (VPS)                                           │
│  ┌──────────────────┐  ┌─────────────────────────────┐  │
│  │  bot.py           │  │  webhook.py (FastAPI :8080)  │  │
│  │  Telegram Bot     │  │  - Payment gateway (QRIS)   │  │
│  │  (python-telegram │  │  - Admin dashboard (HTML)   │  │
│  │   -bot polling)   │  │  - Proxy auth API           │  │
│  └────────┬─────────┘  └──────────────┬──────────────┘  │
│           │                           │                  │
│           └───────────┬───────────────┘                  │
│                       ▼                                  │
│              ┌─────────────────┐                         │
│              │  PostgreSQL DB   │                         │
│              │  (asyncpg/psycopg)│                        │
│              └─────────────────┘                         │
└─────────────────────────────────────────────────────────┘
```

## Komponen

### Client (Desktop User)

| File | Fungsi |
|------|--------|
| `client/app.py` | GUI desktop Flet (380x600px). 3 layar: Activation, Onboarding (input email Google), Home (connect/stop proxy + countdown). Poll `/license-info` setiap 10 detik untuk sync countdown dari server. |
| `client/proxy.py` | FastAPI proxy di `localhost:8000`. Endpoint OpenAI-compatible `/v1/chat/completions`. Autentikasi via Bearer API key, validasi ke server `/api/proxy/authorize`. Auto-renew saat 402 (delete akun + relogin via Playwright Google OAuth). Cyclic rotation saat 429. |
| `client/client_config.py` | Konfigurasi URL server berlapis: env `LLMORA_SERVER_URL` > `config.json` > default bake-in. |

### Server (VPS)

| File | Fungsi |
|------|--------|
| `server/telegram_bot/main.py` | Entry point. Spawn bot (PTB polling) + webhook server (multiprocessing). |
| `server/telegram_bot/bot.py` | Telegram bot user-only. Command: `/start`, `/login`, `/api_key`, `/status`, `/claim`, `/my_license`, `/devices`, `/reset_device`, `/buy`, `/boosters`, `/payment`, `/donate`, `/upgrade`. Tidak ada command admin. |
| `server/telegram_bot/webhook.py` | FastAPI `:8080`. Payment webhook (KlikQRIS), admin dashboard (SPA HTML), proxy auth API, admin REST API. Semua manajemen admin dilakukan di sini. |
| `server/telegram_bot/services.py` | Business logic: register/login, device management, billing, booster, promo, fuel account, proxy control. |
| `server/telegram_bot/billing.py` | Pure functions: kalkulasi harga Basic/Pro, upgrade prorate, promo engine. Harga dibaca dari DB (`site_config`), bukan hardcoded. |
| `server/telegram_bot/models.py` | SQLAlchemy ORM: User, Device, UsageSession, LimitConfig, Booster, BoosterPackage, Transaction, AIModel, FuelAccount, DonatePackage, Promo, PackageOrder, SiteConfig. |
| `server/telegram_bot/database.py` | Async SQLAlchemy engine + asyncpg untuk PostgreSQL. |
| `server/telegram_bot/config.py` | Konfigurasi dari `.env`: Telegram token, DB URL, KlikQRIS, admin credentials, proxy settings. |
| `server/telegram_bot/messages.py` | Template pesan bot Bahasa Indonesia. |

### Shared

| File | Fungsi |
|------|--------|
| `shared/proxy.py` | Salinan `client/proxy.py` — dipakai server untuk proxy management. |
| `shared/client_config.py` | Salinan `client/client_config.py`. |

## Model Bisnis

- **Paket harian**: Basic Rp15.000/hari, Pro Rp45.000/hari (harga dari DB, bisa diubah admin)
- **Token unlimited**: penegakan via durasi waktu aktif, bukan hitungan token
- **Max 2 device** per user
- **Free booster 1x** untuk user baru
- **Upgrade Basic→Pro**: sisa nilai Basic jadi kredit, bayar selisih + biaya upgrade 15% + admin fee
- **Promo engine**: percentage, nominal, bonus_duration, bonus_benefit. Support promo Jumat otomatis.
- **Payment gateway**: KlikQRIS (QRIS)

## Alur Proxy

```
AI Tool (Cline/OpenCode) → localhost:8000/v1/chat/completions
  → Bearer API key
  → proxy.py validasi ke server /api/proxy/authorize
  → Forward ke zenmux.ai dengan cookies
  → 402 → auto-delete akun + relogin → retry
  → 401/5xx → relogin → retry
  → 429 → cyclic rotation ke akun lain
```

## Admin Dashboard

Web dashboard di `http://server:8080/admin` (login required). Fitur:

- **Dashboard**: statistik, proxy status, global rate limit, recent activity, top users
- **Users**: daftar user, ban/unban, reset device, force pay
- **Promo**: CRUD promo
- **Fuel**: kelola akun Zenmux (email|password)
- **Models**: kelola AI model yang tersedia
- **Paket**: kelola harga Basic/Per
- **Booster**: kelola paket booster
- **Transactions**: riwayat transaksi
- **Active Clients**: user yang sedang terkoneksi, tier, sisa waktu
- **Tools**: force pay, reset device

## Setup

### Prerequisites

- Python 3.14+
- PostgreSQL
- Telegram Bot Token (dari @BotFather)
- KlikQRIS API key + merchant ID
- Zenmux.ai account(s) di `accounts.txt`

### Server

```bash
cd server/telegram_bot

# Install dependencies
pip install python-telegram-bot fastapi uvicorn sqlalchemy asyncpg psycopg httpx python-dotenv

# Buat .env
cp .env.example .env
# Isi: TELEGRAM_BOT_TOKEN, DATABASE_URL, KLIKQRIS_*, ADMIN_EMAIL, ADMIN_PASSWORD, PROXY_SHARED_SECRET

# Jalankan
python main.py
```

### Client (Desktop)

```bash
cd client

# Install dependencies
pip install flet fastapi uvicorn httpx playwright

# Install browser untuk Playwright
playwright install chromium

# Jalankan
python app.py
```

## Environment Variables

| Variable | Contoh | Keterangan |
|----------|--------|------------|
| `TELEGRAM_BOT_TOKEN` | `123456:ABC...` | Token bot Telegram |
| `DATABASE_URL` | `postgresql+asyncpg://user:pass@host/db` | URL database async |
| `DATABASE_URL_SYNC` | `postgresql+psycopg://user:pass@host/db` | URL database sync (webhook) |
| `KLIKQRIS_API_KEY` | `...` | API key KlikQRIS |
| `KLIKQRIS_MERCHANT_ID` | `...` | Merchant ID KlikQRIS |
| `KLIKQRIS_WEBHOOK_SECRET` | `...` | Secret untuk verifikasi webhook |
| `ADMIN_EMAIL` | `admin@llmora.id` | Email admin dashboard |
| `ADMIN_PASSWORD` | `...` | Password admin dashboard |
| `PROXY_SHARED_SECRET` | `...` | Shared secret proxy↔server |
| `MAX_DEVICES_PER_USER` | `2` | Max device per user |
| `DEFAULT_TOKEN_LIMIT` | `128000` | Default token limit per sesi |
| `PROXY_DEFAULT_PORT` | `8000` | Port proxy lokal |
| `PAYMENT_WEBHOOK_PORT` | `8080` | Port webhook server |
| `LLMORA_SERVER_URL` | `http://server:8080` | URL server (client-side) |

## Testing

```bash
cd server/telegram_bot
python -m pytest test_*.py -v
```

68 tests mencakup: billing, promo engine, proxy secret gate, admin auth, admin rate limit, donate activation, webhook security.

## Struktur File

```
.
├── client/
│   ├── app.py              # Desktop GUI (Flet)
│   ├── proxy.py             # Proxy OpenAI-compatible (FastAPI)
│   └── client_config.py     # Konfigurasi URL server
├── server/
│   └── telegram_bot/
│       ├── main.py          # Entry point
│       ├── bot.py           # Telegram bot (user commands only)
│       ├── webhook.py       # Payment webhook + admin dashboard + proxy auth
│       ├── services.py      # Business logic
│       ├── billing.py       # Pricing calculations (pure functions)
│       ├── models.py        # SQLAlchemy ORM models
│       ├── database.py      # DB engine & session
│       ├── config.py        # Config dari .env
│       ├── messages.py      # Template pesan bot
│       └── test_*.py        # Tests
├── shared/
│   ├── proxy.py             # Shared proxy module
│   └── client_config.py     # Shared client config
└── README.md
```

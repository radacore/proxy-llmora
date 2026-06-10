# LLMora Client Flow

## Arsitektur

```
┌──────────────────────┐     ┌──────────────────────────────────────┐
│   Client App (app.py)│     │         Backend (start-all.sh)        │
│   Flet Desktop       │     │                                      │
│                      │     │  ┌──────────┐  ┌──────────────────┐  │
│   Activation:        │     │  │ Bot      │  │ Webhook (FastAPI) │  │
│   License + HWID ────┼─────┼──┤ (PTB)    │  │ :8080             │  │
│   -> API Key         │     │  │ polling  │  │                  │  │
│                      │     │  └──────────┘  │ /api/activate    │  │
│   Proxy call:        │     │                │ /api/admin/*     │  │
│   API Key + HWID ────┼─────┼──► Proxy ──────┤ /admin (HTML)    │  │
│   -> Chat completions│     │  │ :8000       │ /api/qris-callback│  │
│                      │     │  │ (Flask)     └──────────────────┘  │
│                      │     │  └────────────┘                      │
│                      │     │  DB: zenmux_bot.db                   │
└──────────────────────┘     └──────────────────────────────────────┘

Admin Panel (browser)       Telegram Bot
http://:8080/admin           @LLMoraBot
email/password login         /start, /login, /status
users table + rate limit     /devices, /reset_device
dashboard stats              /my_license
change password
```

---

## 1. License Key

User membeli License Key melalui pembayaran QRIS.

| Contoh License Key |
|---|
| `LLMORA-A558CBC343BB4D70` |

Format: `LLMORA-` + 16 karakter hex. Disimpan di kolom `users.license_key`.

---

## 2. Aktivasi (app.py)

### Layar Activation

User membuka `app.py` — muncul form activation:

```
┌──────────────────────────────┐
│         🔐 Aktivasi          │
│                              │
│  HWID (otomatis)             │
│  ┌──────────────────────────┐│
│  │ a1b2c3d4e5f6... (MAC)   ││
│  └──────────────────────────┘│
│                              │
│  License Key                 │
│  ┌──────────────────────────┐│
│  │ LLMORA-A558CBC343BB4D70  ││
│  └──────────────────────────┘│
│                              │
│  [ Aktivasi ]                │
│                              │
│  Punya akun? Login           │
└──────────────────────────────┘
```

### Alur Aktivasi

```
app.py                          Backend (:8080)
  │                                  │
  │  POST /api/activate              │
  │  { license_key, hwid } ──────────┤
  │                                  │
  │                    Cek license di DB
  │                    Cek max 2 device
  │                    Hash HWID (SHA256)
  │                    Register device
  │                    Generate API key
  │                                  │
  │  ←─ { success, api_key,          │
  │         base_url }               │
  │                                  │
  │  Simpan api_key ke profil        │
  │  Navigasi ke Home                │
```

### Layar Home (setelah aktivasi)

```
┌──────────────────────────────┐
│  Dashboard           Profile │
│                              │
│  🔑 API Key Anda             │
│  ┌──────────────────────────┐│
│  │ llmora_DVBuafAfa...  👁  ││
│  │               [ Copy ]   ││
│  └──────────────────────────┘│
│                              │
│  Base URL:                   │
│  http://127.0.0.1:8000      │
│                              │
│  ──────────────────────────  │
│  **Cara Penggunaan:**       │
│  curl ... -H "Authorization: │
│  Bearer llmora_..."          │
│  -H "X-HWID: [hwid]"       │
└──────────────────────────────┘
```

### Profile Panel

| Field | Isi |
|---|---|
| API Key | `llmora_...` (bisa toggle show/hide) |
| HWID | Hash MAC address |
| License Key | `LLMORA-...` |
| Telegram ID | ID dari `/start` di bot |

---

## 3. Proxy API (:8000)

### Request dengan HWID Binding (dari app.py / client resmi)

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer llmora_DVBuafAfaMXZlA9Yx_OScM-Lu-9-JRk13HqunngdSl4" \
  -H "X-HWID: a1b2c3d4e5f6..." \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-opus-4.8",
    "messages": [{"role": "user", "content": "Hello"}]
  }'
```

### Response (streaming)

```
data: {"id":"...","model":"anthropic/claude-opus-4.8",
       "choices":[{"delta":{"content":"Hello"},"index":0}],
       "created":...,"object":"chat.completion.chunk"}
data: [DONE]
```

### Tanpa HWID (backward compat, client lain)

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer llmora_..." \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-opus-4.8","messages":[...]}'
```

> Tanpa `X-HWID` tetap jalan tapi tidak divalidasi HWID binding-nya.

### Error Responses

| HTTP | Body | Penyebab |
|---|---|---|
| 401/403 | `{"error":"Invalid or banned API key"}` | API key salah, banned, atau HWID tidak cocok |
| 429 | `{"error":"Rate limit exceeded..."}` | Melebihi global rate limit (default 10 req/min) |
| 500 | - | Proxy error (cookies expired, server down) |

### Rate Limit

- **Global**: 10 request per menit untuk SEMUA user (default)
- Diubah via admin panel `http://:8080/admin` → Dashboard
- Sliding window 60 detik

---

## 4. Telegram Bot (@LLMoraBot)

| Command | Fungsi |
|---|---|
| `/start` | Sambutan + menu |
| `/login` | Registrasi/login via Telegram ID |
| `/status` | Sisa kuota + pemakaian |
| `/my_license` | Info license key (jika sudah diaktivasi) |
| `/devices` | Daftar device terdaftar (max 2) |
| `/reset_device` | Reset device (2x/minggu) |
| `/help` | Bantuan |

### Alur Registrasi

```
User                   Bot
  │                     │
  │  /login             │
  │─────────────────────▶
  │                     │
  │  ✅ Login berhasil  │
  │  Telegram: Rahmat   │
  │  ID: 1685808389     │
  │                     │
  │  🎯 Aktivasi app:   │
  │  Buka app.py        │
  │  Masukin license    │
  │  key untuk dapat    │
  │  API Key.           │
  │◀─────────────────────│
```

### Alur Device Reset

```
/devices ──▶ Daftar device + tombol Reset
/reset_device ──▶ Konfirmasi (Ya/Tidak)
Ya ──▶ Semua device dihapus (max 2x per minggu)
Tidak ──▶ Batal
```

---

## 5. Admin Panel (http://:8080/admin)

### Login

| Field | Default |
|---|---|
| Email | `admin@llmora.id` |
| Password | `Indonesi@12` |

Disimpan di `admin_auth.json` (hash SHA256). Bisa diganti lewat tab Password.

### Dashboard Tab

| Card | Data |
|---|---|
| Users | Total user terdaftar |
| Active Licenses | License yang aktif |
| Devices | Total device terdaftar |
| Sessions | Session aktif sekarang |
| Minutes | Total menit pemakaian |

| Section | Detail |
|---|---|
| Proxy Status | Online/Offline + jumlah akun + cookies |
| Global Rate Limit | Input angka + Save (default 10) |
| Recent Activity | 5 session terakhir (user, tokens, waktu) |
| Top Users | 5 user dengan token terbanyak |

### Users Tab

| Kolom | Isi |
|---|---|
| ID | User ID |
| Telegram | Telegram ID |
| Username | @username |
| License | License key (truncated) |
| Status | Active/Inactive/Banned (dengan dot warna) |
| Dev | Jumlah device terdaftar |
| Key | Ada/tidak API key |
| Ban | Ya/Tidak |

### Password Tab

Ganti password admin (current + new + confirm).

---

## 6. Database Schema

### `users`

| Column | Type | Description |
|---|---|---|
| id | INTEGER PK | Auto increment |
| telegram_id | BIGINT | ID Telegram |
| telegram_username | VARCHAR | @username |
| api_key | VARCHAR | API key untuk proxy |
| license_key | VARCHAR | License key pembelian |
| license_is_active | BOOLEAN | Status license |
| is_banned | BOOLEAN | Status banned |
| rate_limit_per_minute | INTEGER | (not used, deprecated) |
| is_admin | BOOLEAN | Flag admin |
| created_at | DATETIME | Waktu registrasi |
| last_login | DATETIME | Last seen |

### `devices`

| Column | Type | Description |
|---|---|---|
| id | INTEGER PK | Auto increment |
| user_id | INTEGER FK | Relasi ke users |
| hwid_hash | VARCHAR | SHA256(hwid) |
| label | VARCHAR | Opsional nama device |
| last_seen | DATETIME | Last active |
| created_at | DATETIME | Waktu registrasi |

### `usage_sessions`

| Column | Type | Description |
|---|---|---|
| id | INTEGER PK | Auto increment |
| user_id | INTEGER FK | Relasi ke users |
| session_number | INTEGER | Counter session |
| prompt_tokens | INTEGER | Token prompt |
| completion_tokens | INTEGER | Token completion |
| total_tokens | INTEGER | Total tokens |
| started_at | DATETIME | Waktu mulai |
| ended_at | DATETIME | Waktu selesai |
| is_active | BOOLEAN | Status session |

---

## 7. File Structure

```
proxy ted/
├── app.py              # Client desktop (Flet) — dijalankan manual
├── admin_app.py        # Admin desktop (Flet, alternatif)
├── proxy.py            # Proxy LLM (Flask, port 8000)
├── proxy_auth.py       # Auth middleware + HWID + rate limit
├── accounts.txt        # Akun Anthropic/OpenAI
├── start-all.sh        # Start semua service backend
│
├── telegram_bot/
│   ├── main.py         # Entry point bot + webhook
│   ├── bot.py          # Telegram bot handlers (PTB)
│   ├── webhook.py      # FastAPI (port 8080): payment + admin + activation
│   ├── models.py       # SQLAlchemy models
│   ├── services.py     # Business logic
│   ├── messages.py     # Bot message templates
│   ├── config.py       # Konfigurasi
│   ├── admin_auth.json # Email/password hash admin
│   ├── admin_config.json # Global rate limit + settings
│   └── zenmux_bot.db   # SQLite database
│
└── docs/
    └── FLOW_CLIENT.md  # Dokumen ini
```

---

## 8. Quick Start

```bash
# 1. Start backend
cd /Users/rada/Desktop/proxy\ ted
./start-all.sh

# 2. Buka admin panel (browser)
#    http://127.0.0.1:8080/admin
#    Email: admin@llmora.id
#    Password: Indonesi@12

# 3. Buka client app (desktop)
python3 app.py

# 4. Buka Telegram, kirim /start
#    @LLMoraBot

# 5. Test proxy langsung
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer llmora_DVBuafAfaMXZlA9Yx_OScM-Lu-9-JRk13HqunngdSl4" \
  -H "X-HWID: MY-MACBOOK-PRO" \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-opus-4.8","messages":[{"role":"user","content":"Hi"}]}'
```

# Alur Kerja LLMora — Donate System

Dokumen ini memetakan cara kerja keseluruhan sistem LLMora (proxy LLM + Telegram bot + sistem donate/booster), beserta simulasi sisi **Admin** dan sisi **User/Client**. Kanal admin utama sekarang ada di panel web, user bot punya menu tombol, dan semua diagram dibuat sesuai implementasi kode nyata.

---

## 1. Arsitektur Komponen

```mermaid
graph TB
    subgraph CLIENT["CLIENT SIDE - Mesin User"]
        APP["app.py<br/>Flet Desktop GUI"]
        PROXY["proxy.py -> shared/proxy.py<br/>FastAPI :8000<br/>OpenAI-compatible"]
        PROFILE["profile.json<br/>state aktivasi"]
        CHROME["chrome_profile/<br/>sesi Google persisten"]
        TOOLS["AI Tools<br/>Cline / Roo / OpenCode"]

        TOOLS -->|"OpenAI API + Bearer api_key"| PROXY
        APP -->|"start/stop"| PROXY
        APP -->|"load/save"| PROFILE
        PROXY -->|"Playwright OAuth"| CHROME
    end

    subgraph SERVER["SERVER SIDE - VPS"]
        BOT["bot.py<br/>Telegram Bot (polling + tombol)"]
        WEBHOOK["webhook.py<br/>FastAPI :8080<br/>activate + payment + admin + proxy"]
        MAIN["main.py<br/>entry point"]
        DB[("PostgreSQL<br/>asyncpg + psycopg")]

        MAIN -->|spawn| BOT
        MAIN -->|"spawn process"| WEBHOOK
        BOT -->|"async SQLAlchemy (asyncpg)"| DB
        WEBHOOK -->|"sync engine (psycopg)"| DB
    end

    subgraph EXT["Layanan Eksternal"]
        ZEN["Zenmux.ai<br/>chat/completions + Google OAuth"]
        KQ["KlikQRIS<br/>payment gateway"]
        TG["Telegram API"]
    end

    PROXY -->|"chat (cookies)"| ZEN
    PROXY -->|"X-Proxy-Secret<br/>/api/proxy/authorize + usage"| WEBHOOK
    APP -->|"/api/activate"| WEBHOOK
    BOT <-->|polling| TG
    WEBHOOK -->|"create / status QRIS"| KQ
    KQ -->|"/webhook/payment"| WEBHOOK
```

---

## 2. Model Data Inti (Donate)

```mermaid
erDiagram
    users ||--o{ devices : "punya (max 2)"
    users ||--o{ package_orders : "beli/aktif"
    users ||--o{ transactions : "bayar"
    users ||--o{ usage_sessions : "legacy session"
    promos ||--o{ package_orders : "diterapkan"
    transactions ||--o| package_orders : "memicu aktivasi"

    users {
        int id PK
        int telegram_id
        string telegram_username
        string license_key
        bool license_is_active
        string api_key
        int rate_limit_per_minute
        bool is_banned
    }
    devices {
        int id PK
        int user_id FK
        string hwid_hash
    }
    donate_packages {
        int id PK
        string tier "basic|pro"
        float price_per_day "15000|45000"
    }
    promos {
        int id PK
        string code
        string discount_type "percentage|nominal|bonus_duration|bonus_benefit"
        float discount_value
        string eligible_package "basic|pro|all"
        string day_of_week
        int usage_limit
        int used_count
        bool is_active
    }
    package_orders {
        int id PK
        int user_id FK
        string tier
        int days
        float duration_hours
        float package_price
        float admin_fee
        float total_paid
        int promo_id FK
        bool is_upgrade
        int transaction_id FK
        string status "pending|active|upgraded"
        datetime active_at
        datetime expires_at
    }
    transactions {
        int id PK
        int user_id FK
        string reference
        float amount
        string status "pending|paid|failed"
        string gateway_ref "JSON: order_id, qris_url, signature"
    }
```

---

## 3. Alur Keseluruhan (End-to-End)

```mermaid
flowchart TD
    A["User /login di Telegram bot"] --> B["License key GRATIS dibuat + diaktifkan otomatis"]
    B --> C["User buka app.py desktop, isi username TG + license key"]
    C --> D["app.py POST /api/activate (license_key, hwid, username)"]
    D --> E{"Lisensi valid?<br/>username cocok?<br/>device <= 2?"}
    E -->|tidak| D
    E -->|ya| F["Server daftarkan device + kembalikan api_key & base_url"]
    F --> G["app.py simpan profile.json + start proxy lokal :8000"]
    G --> H["User beli paket via /donate basic|pro di bot"]
    H --> I["Bayar QRIS -> webhook konfirmasi ke gateway -> PackageOrder aktif"]
    I --> J["AI Tool (Cline) panggil proxy :8000 dengan Bearer api_key"]
    J --> K["Proxy validasi ke server /api/proxy/authorize"]
    K --> L{"Paket aktif & belum expired?"}
    L -->|tidak| M["403 limit_reached"]
    L -->|ya| N["Proxy teruskan ke Zenmux + auto-login/renew cookie"]
    N --> O["Jawaban dikembalikan ke AI Tool"]
    O --> P["Proxy lapor token ke /api/proxy/usage"]
    P --> Q{"Countdown paket habis?"}
    Q -->|ya| R["app.py panggil PROXY_SERVER.stop()<br/>proxy lokal MATI (gating billing)"]
    Q -->|belum| J
```

---

## 4. Simulasi USER / CLIENT

### 4.1 Aktivasi & Mulai Pakai

```mermaid
sequenceDiagram
    actor U as User
    participant TG as Telegram Bot
    participant APP as app.py (Desktop)
    participant WH as webhook.py :8080
    participant DB as PostgreSQL
    participant PX as proxy.py :8000

    U->>TG: /login
    TG->>DB: register_or_login + get_or_create_license
    DB-->>TG: license_key (gratis, aktif)
    TG-->>U: tampilkan license key

    U->>APP: isi username TG + license key, klik Activate
    APP->>WH: POST /api/activate {license_key, hwid, username}
    WH->>DB: cek lisensi aktif, username cocok, device <= 2
    alt valid
        WH->>DB: daftar device + generate api_key
        WH-->>APP: {success, api_key, base_url}
        APP->>APP: simpan profile.json
        APP->>PX: start proxy lokal :8000
        APP-->>U: onboarding (siap dipakai)
    else gagal
        WH-->>APP: {success:false, message}
        APP-->>U: tampilkan pesan error
    end
```

### 4.2 Beli Paket & Request Chat

```mermaid
sequenceDiagram
    actor U as User
    participant TG as Telegram Bot
    participant WH as webhook.py
    participant KQ as KlikQRIS
    participant DB as PostgreSQL
    participant CL as AI Tool (Cline)
    participant PX as proxy.py :8000
    participant ZEN as Zenmux.ai

    U->>TG: /donate basic 3
    TG->>WH: create_donate_payment (quote_checkout)
    WH->>DB: Transaction(pending) + PackageOrder(pending)
    WH->>KQ: /qris/create
    KQ-->>WH: qris_url + order_id
    WH-->>U: QR code pembayaran

    U->>KQ: scan & bayar
    KQ->>WH: POST /webhook/payment {order_id, status}
    WH->>KQ: konfirmasi balik /qris/status (anti-forge)
    KQ-->>WH: PAID
    WH->>DB: txn=paid + activate PackageOrder (active_at, expires_at)

    CL->>PX: POST /v1/chat/completions (Bearer api_key)
    PX->>WH: /api/proxy/authorize (X-Proxy-Secret)
    WH->>DB: cek PackageOrder aktif & belum expired
    WH-->>PX: allowed=true, remaining_seconds
    PX->>ZEN: forward chat (cookies)
    ZEN-->>PX: jawaban
    PX-->>CL: jawaban (OpenAI format)
    PX->>WH: /api/proxy/usage (catat token)
```

### 4.3 Upgrade Basic ke Pro (Prorate)

```mermaid
sequenceDiagram
    actor U as User
    participant TG as Telegram Bot
    participant WH as webhook.py
    participant DB as PostgreSQL
    participant KQ as KlikQRIS

    U->>TG: /upgrade 1
    TG->>WH: quote_upgrade (order Basic aktif)
    WH->>DB: ambil sisa jam Basic
    Note over WH: sisa_nilai = sisa_jam x 625<br/>promo ke harga Pro DULU<br/>diff = pro - sisa_nilai<br/>+15% biaya upgrade + admin
    alt diff <= 0
        WH-->>U: saldo Basic cukup -> hanya bayar admin
    else diff > 0
        WH->>KQ: /qris/create (total upgrade)
        KQ-->>WH: qris_url
        WH-->>U: QR pembayaran upgrade
        U->>KQ: bayar
        KQ->>WH: /webhook/payment
        WH->>DB: aktifkan Pro + Basic lama -> status 'upgraded'
    end
```

---

## 5. Simulasi ADMIN

### 5.1 Login & Kelola via Panel Web

```mermaid
sequenceDiagram
    actor A as Admin
    participant WEB as Panel /admin
    participant WH as webhook.py
    participant DB as PostgreSQL

    A->>WEB: buka /admin, isi email + password
    WEB->>WH: POST /api/admin/login
    WH->>WH: verify_password (scrypt, fallback SHA-256 legacy)
    Note over WH: hash legacy auto-upgrade ke scrypt
    WH-->>WEB: session token (TTL 12 jam)

    A->>WEB: lihat Dashboard
    WEB->>WH: GET /api/admin/dashboard + /users (X-Admin-Token)
    WH->>DB: stats, proxy health, top users
    WH-->>WEB: render kartu + tabel

    A->>WEB: set rate-limit / ban / grant booster
    WEB->>WH: POST /api/admin/rate-limit | ban | grant-booster
    WH->>DB: update user
    WH-->>WEB: refresh tabel
```

### 5.2 Kelola via Web Panel (kanal utama)

```mermaid
flowchart TD
    A["Admin"] --> WEB["Login ke /admin"]
    WEB --> PROMO["Tab Promo"]
    WEB --> FUEL["Tab Fuel"]
    WEB --> MODELS["Tab Models"]
    WEB --> PACKAGE["Tab Paket"]
    WEB --> TOOLS["Tab Tools"]

    PROMO --> P1["GET /api/admin/promos"]
    PROMO --> P2["POST /api/admin/promo-create"]
    PROMO --> P3["POST /api/admin/promo-toggle"]
    PROMO --> P4["POST /api/admin/promo-delete"]

    FUEL --> F1["GET /api/admin/fuel"]
    FUEL --> F2["POST /api/admin/fuel-add<br/>(password dienkripsi Fernet)"]
    FUEL --> F3["POST /api/admin/fuel-delete"]

    MODELS --> M1["GET /api/admin/models"]
    MODELS --> M2["POST /api/admin/model-add"]
    MODELS --> M3["POST /api/admin/model-toggle"]

    PACKAGE --> K1["GET /api/admin/packages"]
    PACKAGE --> K2["POST /api/admin/package-update"]
    PACKAGE --> K3["GET /api/admin/limits"]

    TOOLS --> T1["POST /api/admin/force-pay"]
    TOOLS --> T2["POST /api/admin/reset-device"]

    P1 --> DB[("PostgreSQL")]
    P2 --> DB
    P3 --> DB
    P4 --> DB
    F1 --> DB
    F2 --> DB
    F3 --> DB
    M1 --> DB
    M2 --> DB
    M3 --> DB
    K1 --> DB
    K2 --> DB
    K3 --> DB
    T1 --> DB
    T2 --> DB

    FB["Fallback darurat: command admin Telegram, mis. /admin_ban, tetap tersedia"] --> DB
```

### 5.3 State Machine PackageOrder

```mermaid
stateDiagram-v2
    [*] --> pending: create_donate_payment / create_upgrade_payment
    pending --> active: pembayaran dikonfirmasi gateway
    pending --> [*]: transaksi gagal/expired
    active --> upgraded: di-upgrade ke Pro (khusus Basic)
    active --> [*]: expires_at terlewati
    upgraded --> [*]
```

### 5.4 Menu Tombol Bot (Inline Keyboard)

```mermaid
flowchart TD
    U["User kirim /start atau /menu"] --> B["Bot tampilkan inline keyboard 9 tombol"]
    B --> BTN["Status | Beli Paket | Upgrade | Booster | Klaim Gratis | API Key | Lisensi | Devices | Bantuan"]
    BTN --> CB["Klik tombol kirim callback_data menu:<action>"]
    CB --> ROUTER["CallbackQueryHandler on_menu_cb"]
    ROUTER --> CMD["Routing ke cmd_status | cmd_buy | cmd_upgrade | cmd_boosters | cmd_claim | cmd_api_key | cmd_my_license | cmd_devices | cmd_help"]
    ROUTER --> FALLBACK["Command lama tetap jadi fallback, mis. /status, /buy, /upgrade, /help"]
```

---

## 6. Lapisan Keamanan

```mermaid
flowchart TD
    subgraph PAY["Pembayaran (anti-forge, FAIL-CLOSED)"]
        W1["POST /webhook/payment"] --> W2{"KLIKQRIS_WEBHOOK_SECRET diset?"}
        W2 -->|tidak| W0["DITOLAK (webhook secret not configured)"]
        W2 -->|ya| W3["verifikasi HMAC-SHA256 atas canonical JSON<br/>(payload TANPA field signature, sort_keys)"]
        W3 -->|invalid| W9["DITOLAK (invalid signature)"]
        W3 -->|valid| W5["KONFIRMASI BALIK ke gateway /qris/status"]
        W5 --> W6{"gateway bilang PAID?"}
        W6 -->|tidak| W7["ditolak (status: ignored)"]
        W6 -->|ya| W8["tandai lunas + aktifkan order"]
    end

    subgraph ADM["Admin auth (full-DB, tabel admin_users)"]
        A1["password scrypt + salt (hash di DB)"]
        A2["session token TTL 12 jam"]
        A3["legacy SHA-256 auto-upgrade ke scrypt"]
        A4["rate-limit login: 5 gagal/5mnt -> lockout 15mnt per IP"]
        A5["TIDAK ada admin default — seed dari ADMIN_EMAIL/ADMIN_PASSWORD .env<br/>hanya saat tabel kosong"]
        A6["catatan: WAJIB HTTPS reverse-proxy di produksi"]
    end

    subgraph PRX["Endpoint proxy (FAIL-CLOSED)"]
        X1["X-Proxy-Secret (hmac.compare_digest)<br/>secret kosong = SEMUA request ditolak"]
        X2["/api/proxy/authorize + usage"]
        X1 --> X2
    end

    subgraph BOOT["Validasi startup webhook"]
        S1["wajib diset di .env:<br/>PROXY_SHARED_SECRET, KLIKQRIS_WEBHOOK_SECRET, FUEL_ENC_KEY"]
        S2["kosong salah satu -> SystemExit (server menolak start)"]
        S1 --> S2
    end

    subgraph DATA["Data sensitif"]
        D1["password fuel account: Fernet ciphertext (FUEL_ENC_KEY)"]
        D2["/health proxy: tanpa email akun<br/>(hanya has_active_account boolean)"]
    end
```

---

## 7. Rumus Billing (Sesuai PDF, Terimplementasi di billing.py)

| Item | Nilai / Rumus |
|---|---|
| Basic | Rp15.000 / hari (24 jam) |
| Pro | Rp45.000 / hari (24 jam) |
| Basic per jam | 15000 / 24 = Rp625 |
| Pro per jam | 45000 / 24 = Rp1.875 |
| Sisa nilai Basic | sisa_jam x 625 |
| Selisih upgrade | harga_pro_setelah_promo - sisa_nilai_basic |
| Biaya upgrade | selisih x 15% |
| Total bayar upgrade | round100(selisih + 15%) + admin_fee |
| Admin fee | per transaksi, TIDAK kena diskon/prorate |
| Pembulatan | ceil ke kelipatan Rp100 |

**Urutan promo (kritikal):** diskon diterapkan ke harga Pro **dulu**, baru dikurangi sisa nilai Basic, lalu biaya 15% dihitung dari selisih **setelah** diskon.

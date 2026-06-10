# LLMora — Arsitektur & Alur Sistem (Mermaid)

Dokumen ini memetakan seluruh arsitektur, alur data, dan logika bisnis **LLMora v4.1.0** menggunakan diagram Mermaid.

---

## Daftar Isi

1. [Arsitektur Sistem](#1-arsitektur-sistem)
2. [Diagram Database (ER)](#2-diagram-database-er)
3. [Alur Aktivasi Lisensi](#3-alur-aktivasi-lisensi)
4. [Alur Onboarding Desktop App](#4-alur-onboarding-desktop-app)
5. [Alur Google OAuth (Playwright)](#5-alur-google-oauth-playwright)
6. [Alur Request Chat Completion (Proxy)](#6-alur-request-chat-completion-proxy)
7. [Alur Middleware Auth & Rate Limit](#7-alur-middleware-auth--rate-limit)
8. [Alur Auto-Renew Kuota (402)](#8-alur-auto-renew-kuota-402)
9. [Alur Rotasi Akun (429)](#9-alur-rotasi-akun-429)
10. [Alur Manajemen Cookie](#10-alur-manajemen-cookie)
11. [Alur Pembayaran KlikQRIS](#11-alur-pembayaran-klikqris)
12. [Alur Telegram Bot Commands](#12-alur-telegram-bot-commands)
13. [Alur Admin API & Web Panel](#13-alur-admin-api--web-panel)
14. [Alur Proxy Subprocess Management](#14-alur-proxy-subprocess-management)
15. [Alur Session & Booster](#15-alur-session--booster)
16. [Alur Retry & Backoff](#16-alur-retry--backoff)

---

## 1. Arsitektur Sistem

```mermaid
graph TB
    subgraph CLIENT["CLIENT SIDE - Mesin User"]
        APP["app.py<br/>Flet Desktop GUI<br/>380x600px"]
        PROXY_C["proxy.py<br/>FastAPI :8000"]
        PROFILE["profile.json<br/>State aktivasi"]
        CHROME["chrome_profile/<br/>Persistent Chrome"]

        APP -->|"start/stop via<br/>uvicorn thread"| PROXY_C
        APP -->|"load/save"| PROFILE
        PROXY_C -->|"Playwright OAuth"| CHROME
    end

    subgraph SERVER["SERVER SIDE - VPS"]
        BOT["bot.py<br/>Telegram Bot<br/>PTB polling"]
        WEBHOOK["webhook.py<br/>FastAPI :8080<br/>Admin + Payment + Auth"]
        MAIN["main.py<br/>Entry point<br/>Starts bot + webhook"]
        DB[("zenmux_bot.db<br/>SQLite<br/>11 tabel")]
        ACCOUNTS["accounts.txt<br/>Gmail credentials"]
        ADMIN_JSON["admin_auth.json<br/>admin_config.json"]

        MAIN -->|"spawn"| BOT
        MAIN -->|"spawn subprocess"| WEBHOOK
        BOT -->|"async session"| DB
        WEBHOOK -->|"sync sqlite3 +<br/>async SQLAlchemy"| DB
        WEBHOOK -->|"read"| ADMIN_JSON
    end

    subgraph ZENMUX["Zenmux.ai"]
        Z_API["OpenAI-compatible API<br/>/api/v1/chat/completions"]
        Z_AUTH["Google OAuth<br/>Login/Delete Account"]
    end

    subgraph KLICKQRIS["KlikQRIS"]
        KQ_API["Payment Gateway API<br/>/qris/create<br/>/qris/status"]
        KQ_CB["Webhook Callback<br/>POST /webhook/payment"]
    end

    TOOLS["AI Coding Tools<br/>Cline / Roo Code / OpenCode"]

    TOOLS -->|"POST /v1/chat/completions<br/>Bearer token + X-HWID"| PROXY_C
    PROXY_C -->|"POST /api/proxy/authorize<br/>POST /api/proxy/usage"| WEBHOOK
    PROXY_C -->|"httpx HTTP/2<br/>streaming SSE"| Z_API
    PROXY_C -->|"Playwright<br/>Google OAuth"| Z_AUTH

    APP -->|"POST /api/activate<br/>license_key + hwid"| WEBHOOK

    BOT -->|"KlikQRIS API"| KQ_API
    KQ_CB -->|"payment callback"| WEBHOOK
    ACCOUNTS -.->|"fuel accounts"| PROXY_C

    style CLIENT fill:#1a1a2e,stroke:#7c5cff,color:#e6e6f0
    style SERVER fill:#16213e,stroke:#5b8cff,color:#e6e6f0
    style ZENMUX fill:#0f3460,stroke:#4ade80,color:#e6e6f0
    style KLICKQRIS fill:#533483,stroke:#fbbf24,color:#e6e6f0
```

---

## 2. Diagram Database (ER)

```mermaid
erDiagram
    users {
        int id PK
        int telegram_id UK
        string telegram_username
        bool is_active
        bool is_admin
        bool is_banned
        int free_booster_remaining
        string license_key UK
        bool license_is_active
        string api_key UK
        int rate_limit_per_minute
        int device_reset_count
        int device_reset_week
        datetime created_at
        datetime last_login
    }

    devices {
        int id PK
        int user_id FK
        string hwid_hash
        string label
        datetime last_seen
        datetime created_at
    }

    usage_sessions {
        int id PK
        int user_id FK
        int session_number
        int prompt_tokens
        int completion_tokens
        int total_tokens
        int duration_limit_seconds
        datetime started_at
        datetime ended_at
        bool is_active
    }

    limit_config {
        int id PK
        string tier_label
        int session_from
        int session_to
        int duration_seconds
        float token_limit_pct
    }

    boosters {
        int id PK
        int user_id FK
        string booster_type
        string status
        datetime activated_at
        datetime expires_at
    }

    booster_packages {
        int id PK
        string name UK
        string description
        float price
        string type
        int duration_days
        float token_bonus_pct
        bool is_active
    }

    booster_config {
        int id PK
        string key UK
        string value
    }

    transactions {
        int id PK
        int user_id FK
        string reference UK
        string package_name
        float amount
        string gateway
        string gateway_ref
        string status
        datetime created_at
        datetime paid_at
    }

    models {
        int id PK
        string display_name UK
        string upstream_id
        bool enabled
        bool is_default
        datetime created_at
    }

    fuel_accounts {
        int id PK
        string email UK
        string password
        bool is_active
        datetime last_quota_check
        string quota_remaining
        datetime created_at
    }

    user_proxy_config {
        int id PK
        int user_id FK
        string host
        int port
        string endpoint
    }

    users ||--o{ devices : "user_id"
    users ||--o{ usage_sessions : "user_id"
    users ||--o{ boosters : "user_id"
    users ||--o{ transactions : "user_id"
    users ||--o| user_proxy_config : "user_id"
```

---

## 3. Alur Aktivasi Lisensi

```mermaid
sequenceDiagram
    autonumber
    participant App as app.py
    participant Webhook as webhook.py :8080
    participant DB as SQLite

    App->>App: User isi Username + License Key
    App->>App: HWID = SHA256(MAC)[:16]

    App->>Webhook: POST /api/activate {license_key, hwid, telegram_username}
    Webhook->>DB: SELECT users WHERE license_key = ?

    alt License tidak ditemukan
        DB-->>Webhook: null
        Webhook-->>App: {success: false}
    end

    DB-->>Webhook: user record
    Webhook->>Webhook: Cek license_is_active

    alt Lisensi tidak aktif
        Webhook-->>App: {success: false}
    end

    Webhook->>Webhook: Validasi username case-insensitive

    alt Username tidak cocok
        Webhook-->>App: {success: false}
    end

    Webhook->>Webhook: hwid_hash = SHA256(hwid)
    Webhook->>DB: SELECT devices WHERE user_id AND hwid_hash

    alt Device sudah ada
        Webhook->>DB: UPDATE devices SET last_seen
    else Device baru
        Webhook->>DB: SELECT COUNT devices
        alt Count >= 2
            Webhook-->>App: {success: false, "Maksimal 2 device"}
        else Count < 2
            Webhook->>DB: INSERT devices
        end
    end

    alt api_key belum ada
        Webhook->>DB: UPDATE users SET api_key
    end

    Webhook-->>App: {success: true, api_key, base_url}
    App->>App: Simpan profile.json
    App->>App: Navigasi ke Onboarding
```

---

## 4. Alur Onboarding Desktop App

```mermaid
flowchart TD
    START([App dimulai]) --> LOAD{Load profile.json}

    LOAD -->|Ada dan lengkap| HOME[Halaman Home]
    LOAD -->|Tidak ada| ACT[Halaman Aktivasi]

    ACT --> ISI[User isi Username + License Key]
    ISI --> VAL{Field kosong?}
    VAL -->|Ya| T1[Toast: Wajib diisi]
    VAL -->|Tidak| API[POST /api/activate]

    API --> RESP{Response?}
    RESP -->|success false| T2[Toast: error message]
    RESP -->|Connection error| T3[Toast: Gagal hubungi server]
    RESP -->|success true| S1[Simpan profile.json]
    S1 --> ONB[Halaman Onboarding]

    ONB --> STEP1[Step 1: Intro]
    STEP1 -->|Tombol Mulai| STEP2[Step 2: Disclaimer]
    STEP2 -->|Tombol Saya Setuju| STEP3[Step 3: Google Connect]
    STEP3 -->|Tombol Hubungkan| CHROME[Buka Chrome window]
    CHROME --> POLL{Deteksi login? max 240 detik}

    POLL -->|Email terdeteksi| OK[google_connected = true]
    POLL -->|User klik Saya sudah melakukan| OK
    POLL -->|Timeout| FAIL[Toast: Gagal]

    OK --> S2[Simpan profile.json]
    S2 --> HOME
    HOME --> CONNECT[Dashboard: tombol Connect]

    style ACT fill:#27293d,stroke:#7c5cff
    style ONB fill:#27293d,stroke:#7c5cff
    style HOME fill:#27293d,stroke:#4ade80
```

---

## 5. Alur Google OAuth (Playwright)

```mermaid
flowchart TD
    ENTRY([_login_one]) --> SKIP{SKIP_DIRECT_COOKIE_GRAB?}

    SKIP -->|True default| LEGACY[_login_one_legacy]
    SKIP -->|False| CHK{Cek .ant-avatar?}

    CHK -->|Avatar ada| WAIT[_wait_for_cookies]
    CHK -->|Tidak ada| LEGACY

    LEGACY --> OPEN[Buka zenmux.ai]
    OPEN --> AVA{.ant-avatar visible?}
    AVA -->|Ya| WAIT
    AVA -->|Tidak| SIGN[Click Sign In]
    SIGN --> GGL[Click Continue with Google]

    GGL --> RACE{Race 15 detik}
    RACE -->|Avatar muncul| WAIT
    RACE -->|Tab Google OAuth| SM
    RACE -->|Timeout| FAST[FAST Flow fallback]

    FAST --> URL[GET /api/login/auth/google]
    URL --> OPENG[Buka URL langsung]
    OPENG --> SM

    subgraph SM["_do_google_login - State Machine 60 detik"]
        DETECT["_detect_oauth_state"]

        DETECT --> E{email?}
        DETECT --> P{password?}
        DETECT --> C{chooser?}
        DETECT --> CO{consent?}
        DETECT --> A{authenticated?}
        DETECT --> U{unknown?}

        E -->|allow_creds True| FE[Fill email]
        E -->|allow_creds False| ABORT[Return False]

        P -->|allow_creds True| FP[Fill password]
        P -->|allow_creds False| ABORT

        C --> CT[Click matching tile]
        C -->|No match| UA[Click Use another]

        CO --> CC[Click Continue max 4x]
        A --> DONE[Return True]
        U --> SLEEP[Sleep 0.7s]

        FE --> DETECT
        FP --> DETECT
        CT --> DETECT
        UA --> DETECT
        CC --> DETECT
        SLEEP --> DETECT
    end

    SM --> RES{Result?}
    RES -->|True| WAIT
    RES -->|False| FAIL2[Return None]

    WAIT --> VALID{Cookie lengkap? ctoken + sessionId + avatar + 3x stable}
    VALID -->|Ya| OK2[Return cookie string]
    VALID -->|Timeout 50s| NONE[Return None]

    style SM fill:#1a1a2e,stroke:#7c5cff
```

---

## 6. Alur Request Chat Completion (Proxy)

```mermaid
sequenceDiagram
    autonumber
    participant Client as Cline/Roo Code
    participant Proxy as proxy.py :8000
    participant Server as webhook.py :8080
    participant Zenmux as zenmux.ai

    Client->>Proxy: POST /v1/chat/completions<br/>Bearer key + X-HWID<br/>{model, messages, stream}

    Note over Proxy: Middleware: collapse double slash
    Note over Proxy: Middleware: _auth_limit_mw

    Proxy->>Server: POST /api/proxy/authorize<br/>{api_key, hwid}

    alt Server unreachable
        Server-->>Proxy: timeout
        Proxy-->>Client: 503 Tidak bisa hubungi server
    end

    alt success false
        Server-->>Proxy: {success: false, message}
        Proxy-->>Client: 403 auth_error
    end

    alt allowed false
        Server-->>Proxy: {allowed: false}
        Proxy-->>Client: 403 limit_reached
    end

    Server-->>Proxy: {allowed: true, rpm, session_id, duration}

    Note over Proxy: _rate_ok sliding window check

    alt Rate exceeded
        Proxy-->>Client: 429 Batas rpm request/menit
    end

    Proxy->>Proxy: ensure_cookies
    Proxy->>Proxy: build_zenmux_payload

    alt Stream true
        Proxy->>Zenmux: POST /v1/chat/completions<br/>stream=true
        Zenmux-->>Proxy: SSE event-stream
        Proxy-->>Client: SSE streaming response
    else Stream false
        Proxy->>Zenmux: POST /v1/chat/completions
        Zenmux-->>Proxy: JSON response
        Proxy->>Server: POST /api/proxy/usage<br/>{tokens}
        Proxy-->>Client: JSON response
    end

    alt Upstream 402
        Note over Proxy: renew_account
        Proxy-->>Client: retry setelah renew
    end

    alt Upstream 429
        Note over Proxy: rotate_to_next_account
        Proxy-->>Client: retry setelah backoff
    end
```

---

## 7. Alur Middleware Auth & Rate Limit

```mermaid
flowchart TD
    REQ([Incoming HTTP Request]) --> IS_OPT{OPTIONS?}
    IS_OPT -->|Ya| PASS[Pass through]

    IS_OPT -->|Tidak| SKIP{Path in SKIP_AUTH?<br/>/health, /v1/models,<br/>/docs, /openapi.json, /redoc}
    SKIP -->|Ya| PASS

    SKIP -->|Tidak| EXTRACT[Extract Authorization header]
    EXTRACT --> BEARER{Bearer prefix?}
    BEARER -->|Tidak| E401[401 API key wajib]

    BEARER -->|Ya| PARSE[api_key = auth 7 strip<br/>hwid = X-HWID or _local_hwid]
    PARSE --> HWID_DEF{X-HWID header?}
    HWID_DEF -->|Ada| USE_HWID[Gunakan header HWID]
    HWID_DEF -->|Tidak| LOCAL_HWID[hwid = SHA256 MAC[:16]]
    USE_HWID --> AUTHORIZE
    LOCAL_HWID --> AUTHORIZE

    AUTHORIZE[POST /api/proxy/authorize<br/>ke license server] --> UNREACH{Server unreachable?}
    UNREACH -->|Ya| E503[503 Tidak bisa hubungi server]

    UNREACH -->|Tidak| SUCC{info.success?}
    SUCC -->|false| E403A[403 auth_error]

    SUCC -->|true| ALLOW{info.allowed?}
    ALLOW -->|false| E403B[403 limit_reached]

    ALLOW -->|true| RPM[rpm = info.rate_limit_per_minute<br/>default 10]
    RPM --> RATE{_rate_ok sliding window<br/>count < rpm?}
    RATE -->|Tidak| E429[429 Batas rpm request/menit]

    RATE -->|Ya| SET_STATE[Set request.state<br/>.api_key, .hwid]
    SET_STATE --> NEXT[call_next - pass to handler]

    style E401 fill:#f87171,color:#000
    style E503 fill:#f87171,color:#000
    style E403A fill:#f87171,color:#000
    style E403B fill:#f87171,color:#000
    style E429 fill:#fbbf24,color:#000
    style PASS fill:#4ade80,color:#000
    style NEXT fill:#4ade80,color:#000
```

---

## 8. Alur Auto-Renew Kuota (402)

```mermaid
flowchart TD
    START([402 diterima dari Zenmux]) --> LOCK[LOGIN_LOCK]
    LOCK --> ACC[acc = _current_account]
    ACC --> NULL{acc None?}
    NULL -->|Ya| FAIL[return False]
    NULL -->|Tidak| LOOP[Loop max 3 attempts]

    LOOP --> OLD_CT[old_ctoken = get_ctoken]
    OLD_CT --> DEL[delete_account<br/>POST /api/account/delete<br/>confirmation=DELETE]

    DEL -->|Sukses 2xx| LOGIN1[_login_email<br/>force_fresh=True<br/>allow_creds=False]
    DEL -->|Gagal| LOGIN_B[_login_email<br/>force_fresh=True<br/>allow_creds=False]

    LOGIN1 -->|Sukses| OK[return True - cookies baru]
    LOGIN1 -->|Gagal| CONT1[Continue loop]

    LOGIN_B -->|Sukses| DEL2[delete_account lagi<br/>dengan ctoken baru]
    LOGIN_B -->|Gagal| CONT2[Continue loop]

    DEL2 -->|Sukses| LOGIN2[_login_email lagi<br/>force_fresh=True<br/>allow_creds=False]
    DEL2 -->|Gagal| CONT3[Continue loop]

    LOGIN2 -->|Sukses| OK
    LOGIN2 -->|Gagal| CONT4[Continue loop]

    CONT1 --> LOOP
    CONT2 --> LOOP
    CONT3 --> LOOP
    CONT4 --> LOOP

    LOOP -->|3 attempts habis| FAIL

    style OK fill:#4ade80,color:#000
    style FAIL fill:#f87171,color:#000
```

---

## 9. Alur Rotasi Akun (429)

```mermaid
flowchart TD
    START([429 diterima]) --> HANDLE[handle_failure 429]
    HANDLE --> LOCK[LOGIN_LOCK]
    LOCK --> TOTAL{len ACCOUNTS?}

    TOTAL -->|<= 1| NO_ROT[Tidak bisa rotasi<br/>return False]
    TOTAL -->|> 1| NEXT_IDX[next_idx = cur + 1 mod total]
    NEXT_IDX --> SET_IDX[ACCOUNT_INDEX = next_idx]
    SET_IDX --> LOGIN[_login_email<br/>akun baru<br/>force_fresh=True]
    LOGIN -->|Sukses| RET_TRUE[return True]
    LOGIN -->|Gagal| RET_FALSE[return False]

    NO_ROT --> BACKOFF[Backoff: 3s base]
    RET_TRUE --> BACKOFF
    RET_FALSE --> BACKOFF

    BACKOFF --> DELAY{Formula:<br/>min 3.0 x 2^tries-1, 30.0}
    DELAY --> RETRY[Retry request]

    style START fill:#fbbf24,color:#000
    style RETRY fill:#4ade80,color:#000
```

---

## 10. Alur Manajemen Cookie

```mermaid
flowchart TD
    subgraph LIFECYCLE["Cookie Lifecycle"]
        STARTUP[Startup<br/>rotate_and_login] --> SET[set_cookies<br/>ke ZENMUX_COOKIES]
        SET --> MEM[Memory only<br/>COOKIES_LOCK]

        MEM --> BUILD[build_headers<br/>inject Cookie header]
        BUILD --> CACHE[Header cache<br/>invalidate on change]
    end

    subgraph VALIDATION["Cookie Validation"]
        HAS[has_cookies] --> CHECK{ZENMUX_COOKIES ada<br/>dan ctoken di dalam?}
        CHECK -->|Ya| TRUE[return True]
        CHECK -->|Tidak| FALSE[return False]

        COMPLETE[_cookie_str_complete] --> REQ{REQUIRED_COOKIES<br/>ctoken + sessionId<br/>semua ada?}
        REQ -->|Ya| C_TRUE[return True]
        REQ -->|Tidak| C_FALSE[return False]
    end

    subgraph WAIT["_wait_for_cookies"]
        W_START[Poll tabs] --> REDIR{Tunggu redirect<br/>ke zenmux.ai}
        REDIR --> LOAD[Wait page load]
        LOAD --> POLL[Poll cepat 0.1s-1.0s]
        POLL --> AVATAR{.ant-avatar visible?}
        AVATAR -->|Tidak| POLL
        AVATAR -->|Ya| STABLE{3x consecutive<br/>identical reads?}
        STABLE -->|Tidak| POLL
        STABLE -->|Ya| NEW_CT{ctoken beda<br/>dari old_ctoken?}
        NEW_CT -->|Ya| RETURN[return cookie map]
        NEW_CT -->|Tidak| POLL
        POLL -->|Timeout 50s| TIMEOUT[return None]
    end

    subgraph ENSURE["ensure_cookies"]
        E_START[Cek has_cookies] -->|True| E_OK[return True]
        E_START -->|False| ROTATE[rotate_and_login]
        ROTATE --> LOGIN_ACC[_login_email<br/>akun saat ini]
        LOGIN_ACC --> E_RESULT{Sukses?}
        E_RESULT -->|Ya| E_OK2[return True]
        E_RESULT -->|Tidak| E_FAIL[return False]
    end

    style LIFECYCLE fill:#1a1a2e,stroke:#7c5cff
    style VALIDATION fill:#16213e,stroke:#5b8cff
    style WAIT fill:#0f3460,stroke:#4ade80
    style ENSURE fill:#533483,stroke:#fbbf24
```

---

## 11. Alur Pembayaran KlikQRIS

```mermaid
sequenceDiagram
    autonumber
    participant User as User (Telegram)
    participant Bot as bot.py
    participant Svc as services.py
    participant KQ as KlikQRIS API
    participant WH as webhook.py

    User->>Bot: /buy satuan
    Bot->>Svc: create_payment(user_id, satuan)
    Svc->>Svc: SELECT booster_packages WHERE name=satuan
    Svc->>Svc: INSERT transactions (pending)
    Svc->>KQ: POST /qris/create<br/>{order_id, amount, keterangan}
    KQ-->>Svc: {qris_url, signature, total_amount}
    Svc->>Svc: UPDATE gateway_ref JSON
    Svc-->>Bot: {transaction, qris_url, total_amount}
    Bot->>User: QR photo + instruksi pembayaran

    User->>User: Scan QR, bayar via<br/>GoPay/Dana/OVO

    KQ->>WH: POST /webhook/payment<br/>{order_id, status, signature}
    WH->>WH: Validasi signature
    WH->>WH: UPDATE transactions SET status=paid
    WH->>WH: INSERT boosters (paid_satuan)
    WH-->>KQ: 200 ok

    Note over User,WH: Atau user manual /payment reference
    User->>Bot: /payment reference
    Bot->>Svc: verify_payment(reference)
    Svc->>KQ: GET /qris/status/order_id
    KQ-->>Svc: {status: PAID}
    Svc->>Svc: UPDATE txn paid + INSERT booster
    Svc-->>Bot: {success: true}
    Bot->>User: Pembayaran berhasil
```

---

## 12. Alur Telegram Bot Commands

```mermaid
flowchart TD
    subgraph USER_CMD["User Commands"]
        START_CMD[/start] --> START_CHK{User ada di DB?}
        START_CHK -->|Ya| WELCOME_BACK[Welcome back message]
        START_CHK -->|Tidak| WELCOME_NEW[Welcome + menu]

        LOGIN_CMD[/login] --> REG[register_or_login]
        REG --> REG_CHK{is_banned?}
        REG_CHK -->|Ya| BAN_MSG[Message: di-ban]
        REG_CHK -->|Tidak| LIC[get_or_create_license<br/>auto free license]
        LIC --> LOGIN_OK[Login success message]

        LICENSE_CMD[/my_license] --> LIC_INFO[get_or_create_license<br/>+ get_user_license_info]
        LIC_INFO --> LIC_DISPLAY[Show license key + status + devices]

        APIKEY_CMD[/api_key] --> AK[get_or_create_api_key]
        AK --> AK_DISPLAY[Show API key + curl example]

        STATUS_CMD[/status] --> USAGE[get_user_usage_summary]
        USAGE --> STATUS_DISPLAY[Session, tokens, duration, boosters]

        DEVICES_CMD[/devices] --> DEV_LIST[get_user_devices]
        DEV_LIST --> DEV_DISPLAY[Device list + reset quota]

        RESET_CMD[/reset_device] --> RESET_CHK{Reset quota?}
        RESET_CHK -->|Quota habis| RESET_LIMIT[Limit message]
        RESET_CHK -->|OK| RESET_CONFIRM[Confirm dialog]
        RESET_CONFIRM -->|/reset_device_confirm| RESET_DO[DELETE devices + increment counter]

        CLAIM_CMD[/claim] --> CLAIM_DO[claim_free_booster]
        CLAIM_DO --> CLAIM_CHK{free_booster_remaining > 0?}
        CLAIM_CHK -->|Ya| CLAIM_OK[Booster claimed + remaining]
        CLAIM_CHK -->|Tidak| CLAIM_EMPTY[No free boosters]

        BUY_CMD[/buy] --> BUY_ARG{Args?}
        BUY_ARG -->|Tidak| PKG_LIST[Show package list]
        BUY_ARG -->|Ya pkg| PAY[create_payment + QR]
        PAY --> PAY_OK[QR photo sent]

        PAYMENT_CMD[/payment ref] --> VERIFY[verify_payment]
        VERIFY --> VERIFY_RES{Status?}
        VERIFY_RES -->|PAID| PAY_SUCCESS[Payment success]
        VERIFY_RES -->|PENDING| PAY_PENDING[Belum lunas]
        VERIFY_RES -->|EXPIRED| PAY_EXPIRED[Kadaluwarsa]
    end

    subgraph ADMIN_CMD["Admin Commands (@_admin_only)"]
        A_USERS[/admin_users] --> A_LIST[Show all users]
        A_USER[/admin_user id] --> A_DETAIL[User detail]
        A_BAN[/admin_ban id] --> A_DO_BAN[Set is_banned=True]
        A_UNBAN[/admin_unban id] --> A_DO_UNBAN[Set is_banned=False]
        A_STATS[/admin_stats] --> A_SYS[get_system_stats]
        A_FUEL[/admin_fuel] --> A_FUEL_LIST[List fuel accounts]
        A_FUEL_ADD[/admin_fuel_add] --> A_FUEL_DO[add_fuel_account]
        A_FUEL_DEL[/admin_fuel_del id] --> A_FUEL_DEL_DO[delete_fuel_account]
        A_MODELS[/admin_models] --> A_MOD_LIST[List AI models]
        A_MODEL_ADD[/admin_model_add] --> A_MOD_DO[add_model]
        A_PROXY_START[/admin_proxy_start] --> A_PS[start_proxy]
        A_PROXY_STOP[/admin_proxy_stop] --> A_PT[stop_proxy]
        A_LIMIT[/admin_limit] --> A_LIM[Show tiered limits]
        A_FORCEPAY[/admin_forcepay ref] --> A_FP[Force mark paid]
        A_RESET[/admin_reset_user id] --> A_RST[admin_reset_user_devices]
    end

    style USER_CMD fill:#1a1a2e,stroke:#7c5cff
    style ADMIN_CMD fill:#16213e,stroke:#f87171
```

---

## 13. Alur Admin API & Web Panel

```mermaid
flowchart TD
    subgraph AUTH["Admin Authentication"]
        LOGIN_REQ[POST /api/admin/login<br/>email + password] --> CHK_AUTH{Cek admin_auth.json<br/>SHA256 match?}
        CHK_AUTH -->|Ya| TOKEN[Return session token<br/>simpan di _admin_sessions]
        CHK_AUTH -->|Tidak| REJECT[401 Unauthorized]
    end

    subgraph GUARD["_check_admin Guard"]
        GUARD_REQ[Request + header] --> CHK_TOKEN{X-Admin-Token?}
        CHK_TOKEN -->|Ada| LOOKUP[_admin_sessions lookup]
        CHK_TOKEN -->|Tidak| CHK_KEY{Authorization Bearer?}
        CHK_KEY -->|Ada| DB_CHK[DB lookup api_key<br/>cek telegram_id in ADMIN_IDS]
        CHK_KEY -->|Tidak| GUARD_REJECT[401 Unauthorized]
        LOOKUP -->|Valid| GUARD_OK[Admin verified]
        LOOKUP -->|Invalid| GUARD_REJECT
        DB_CHK -->|Admin| GUARD_OK
        DB_CHK -->|Bukan admin| GUARD_REJECT
    end

    subgraph ENDPOINTS["Admin API Endpoints"]
        E_USERS[GET /api/admin/users<br/>Full user list]
        E_DASH[GET /api/admin/dashboard<br/>Stats + proxy health + recent activity]
        E_STATS[GET /api/admin/stats<br/>System stats]
        E_GRL[GET /api/admin/global-rate-limit]
        E_GRL_SET[POST /api/admin/global-rate-limit]
        E_RL[POST /api/admin/rate-limit<br/>Per-user RPM]
        E_BAN[POST /api/admin/ban<br/>Ban/unban]
        E_BOOST[POST /api/admin/grant-booster<br/>Grant booster + extend session]
        E_CHPWD[POST /api/admin/change-password]
    end

    subgraph PANEL["Admin Web Panel /admin"]
        HTML[Single-page HTML<br/>Dark theme SPA]
        HTML --> LOGIN_SCR[Login screen]
        HTML --> DASH_SCR[Dashboard: stat cards<br/>proxy status, rate limit]
        HTML --> USER_SCR[Users table: status dots<br/>device count, rate limit<br/>ban/boost buttons]
        HTML --> PWD_SCR[Password change form]
    end

    GUARD_OK --> ENDPOINTS

    style AUTH fill:#1a1a2e,stroke:#7c5cff
    style GUARD fill:#16213e,stroke:#5b8cff
    style ENDPOINTS fill:#0f3460,stroke:#4ade80
    style PANEL fill:#533483,stroke:#fbbf24
```

---

## 14. Alur Proxy Subprocess Management

```mermaid
flowchart TD
    subgraph START["start_proxy(host, port)"]
        S_CHK{Process berjalan?}
        S_CHK -->|Ya| S_ALREADY[return already running]
        S_CHK -->|Tidak| S_CMD[Build command:<br/>python3 proxy.py<br/>--host --port --accounts]
        S_CMD --> S_PROC[asyncio.create_subprocess_exec<br/>stdout=PIPE stderr=PIPE]
        S_PROC --> S_HEALTH[Health check loop<br/>max 120 attempts x 1s]
        S_HEALTH --> S_POLL[GET /health]
        S_POLL -->|200 OK| S_OK[return success + base_url]
        S_POLL -->|Connection error| S_SLEEP[sleep 1s, retry]
        S_POLL -->|Process exit| S_FAIL1[return error exit code]
        S_HEALTH -->|120s timeout| S_KILL[terminate + kill]
        S_KILL --> S_FAIL2[return timeout error]
    end

    subgraph STOP["stop_proxy()"]
        ST_CHK{Process ada?}
        ST_CHK -->|Tidak| ST_NO[return not running]
        ST_CHK -->|Ya| ST_TERM[terminate]
        ST_TERM -->|10s timeout| ST_KILL[kill]
        ST_TERM -->|Sukses| ST_DONE[return success]
        ST_KILL --> ST_DONE
    end

    subgraph STATUS["get_proxy_status()"]
        STATUS_CHK{_proxy_process ada<br/>dan returncode None?}
        STATUS_CHK -->|Ya| STATUS_RUN[running: true]
        STATUS_CHK -->|Tidak| STATUS_STOP[running: false]
    end

    subgraph BOOT["Startup post_init"]
        INIT_DB[init_db] --> SEED_M[seed_default_models<br/>4 AI models]
        SEED_M --> SEED_L[seed_default_limit_config<br/>5 tiers]
        SEED_L --> SEED_B[seed_default_booster_packages<br/>3 packages]
        SEED_B --> AUTO_START[_auto_start_proxy<br/>background task]
    end

    style START fill:#1a1a2e,stroke:#7c5cff
    style STOP fill:#16213e,stroke:#f87171
    style STATUS fill:#0f3460,stroke:#4ade80
    style BOOT fill:#533483,stroke:#fbbf24
```

---

## 15. Alur Session & Booster

```mermaid
flowchart TD
    subgraph SESSION["Session Management"]
        REQ_AUTH[POST /api/proxy/authorize] --> FIND_S{Active session ada?}
        FIND_S -->|Ya| CHECK_DUR{elapsed < duration_limit?}
        CHECK_DUR -->|Ya| USE_S[Gunakan session existing]
        CHECK_DUR -->|Tidak| CLOSE_S[Close session<br/>is_active=false, ended_at=now]
        FIND_S -->|Tidak| CLOSE_OLD[Close semua session lama]
        CLOSE_S --> NEW_S
        CLOSE_OLD --> NEW_S

        NEW_S[Create new session] --> SNUM[session_number = MAX + 1]
        SNUM --> TIER[Lookup limit_config tier<br/>session_from <= num <= session_to]
        TIER --> BASE_DUR[duration = tier.duration_seconds]
        BASE_DUR --> BOOST_ADD[+ booster_bonus_seconds<br/>weekly: +7d, daily: +1d, satuan: +1h]
        BOOST_ADD --> INSERT_S[INSERT usage_session]
        INSERT_S --> RETURN_S[return session + remaining_seconds]
    end

    subgraph BOOSTER["Booster Types"]
        FREE[free_satuan<br/>claim via /claim<br/>+1h]
        PAID_S[paid_satuan<br/>Rp15K<br/>+1h + 50% tokens]
        PAID_D[paid_daily<br/>Rp35K<br/>+1d + 100% tokens]
        PAID_W[paid_weekly<br/>Rp100K<br/>+7d + 200% tokens]
        ADMIN_D[admin_daily<br/>via admin grant]
        ADMIN_W[admin_weekly<br/>via admin grant]
    end

    subgraph TIERS["Default Limit Tiers"]
        T1[Sesi 1: 1 jam<br/>session 1]
        T2[Sesi 2: 2 jam<br/>session 2]
        T3[Sesi 3: 3 jam<br/>session 3]
        T4[Sesi 4: 4 jam<br/>session 4]
        T5[Sesi 5+: 24 jam<br/>session 5-999]
        T1 --> T2 --> T3 --> T4 --> T5
    end

    style SESSION fill:#1a1a2e,stroke:#7c5cff
    style BOOSTER fill:#16213e,stroke:#4ade80
    style TIERS fill:#0f3460,stroke:#fbbf24
```

---

## 16. Alur Retry & Backoff

```mermaid
flowchart TD
    POST_REQ[POST ke Zenmux] --> STATUS{Response status?}

    STATUS -->|200| SUCCESS[Return response ke client]

    STATUS -->|302| H302[handle_failure 302<br/>relogin_account]
    STATUS -->|401| H401[handle_failure 401<br/>relogin_account]
    STATUS -->|402| H402[handle_failure 402<br/>renew_account]
    STATUS -->|429| H429[handle_failure 429<br/>rotate_to_next_account]
    STATUS -->|5xx| H5XX[handle_failure 5xx<br/>relogin_account]

    H302 --> SHOULD_RETRY
    H401 --> SHOULD_RETRY
    H402 --> SHOULD_RETRY
    H429 --> SHOULD_RETRY
    H5XX --> SHOULD_RETRY

    subgraph SHOULD_RETRY{"Should retry?"}
        CHK_BUDGET{tries < budget?}
        CHK_BUDGET -->|Ya| DO_BACKOFF[Calculate backoff]
        CHK_BUDGET -->|Tidak| GIVE_UP[Return error ke client]
    end

    subgraph BUDGET["Retry Budget"]
        B429[429: max 5 retries]
        B_OTH[302/401/402/5xx: max 3 retries]
    end

    subgraph BACKOFF["Backoff Formula"]
        BF_429[429:<br/>min 3.0 x 2^t-1, 30.0<br/>3s, 6s, 12s, 24s, 30s]
        BF_OTH[Others:<br/>min 0.5 x 2^t-1, 8.0<br/>0.5s, 1s, 2s]
    end

    DO_BACKOFF --> SLEEP[sleep backoff seconds]
    SLEEP --> RETRY_POST[POST ke Zenmux lagi]
    RETRY_POST --> STATUS

    subgraph HANDLERS["Failure Handlers"]
        RELOGIN[relogin_account<br/>_login_email<br/>force_fresh=True<br/>allow_creds=False]
        RENEW[renew_account<br/>delete + relogin<br/>max 3 attempts]
        ROTATE[rotate_to_next_account<br/>ACCOUNT_INDEX + 1<br/>_login_email akun baru]
    end

    H302 --> RELOGIN
    H401 --> RELOGIN
    H402 --> RENEW
    H429 --> ROTATE
    H5XX --> RELOGIN

    style SUCCESS fill:#4ade80,color:#000
    style GIVE_UP fill:#f87171,color:#000
    style SHOULD_RETRY fill:#1a1a2e,stroke:#7c5cff
    style BUDGET fill:#16213e,stroke:#5b8cff
    style BACKOFF fill:#0f3460,stroke:#fbbf24
    style HANDLERS fill:#533483,stroke:#f87171
```

---

## Ringkasan Teknologi

| Layer | Teknologi |
|---|---|
| Proxy server | Python 3, FastAPI + Uvicorn |
| HTTP client | httpx (HTTP/2, connection pooling, streaming) |
| Browser automation | Playwright (Chrome persistent context) |
| Desktop GUI | Flet (Flutter-based Python UI) |
| Telegram bot | python-telegram-bot (PTB) v21 |
| Database | SQLite via SQLAlchemy 2.0 (async + aiosqlite) |
| Scheduling | APScheduler |
| Payment | KlikQRIS API |

## File Structure

```
proxy ted/
├── ARCHITECTURE.md              # Dokumen ini
├── DOKUMENTASI_PENGEMBANGAN.md  # Roadmap 7 fase
├── client/
│   ├── app.py                   # Desktop GUI (Flet, 1842 baris)
│   ├── proxy.py                 # Proxy engine (FastAPI, 2156 baris)
│   ├── client_config.py         # Config helper
│   ├── config.json.example      # Template config
│   ├── requirements-client.txt  # Dependencies
│   └── profile.json             # Runtime state
├── server/
│   ├── proxy.py                 # Proxy engine (identik dengan client)
│   ├── accounts.txt             # Gmail credentials
│   ├── client_config.py         # Config helper
│   ├── start-all.sh             # Launcher script
│   └── telegram_bot/
│       ├── main.py              # Entry point
│       ├── bot.py               # Telegram bot handlers
│       ├── webhook.py           # FastAPI :8080
│       ├── services.py          # Business logic
│       ├── models.py            # SQLAlchemy ORM (11 tabel)
│       ├── config.py            # Env-based config
│       ├── database.py          # Async SQLAlchemy engine
│       ├── messages.py          # Bot message templates
│       ├── admin_auth.json      # Admin credentials
│       ├── admin_config.json    # Global settings
│       └── zenmux_bot.db        # SQLite database
└── docs/
    ├── FLOW_CLIENT.md           # Architecture docs
    └── TUTORIAL_UJI_COBA.md     # Testing guide
```

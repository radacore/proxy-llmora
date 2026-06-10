# LLMora — Server (Bot + Webhook + Admin)

Stack server: **bot Telegram**, **webhook** (aktivasi + pembayaran + halaman admin),
dan **proxy** (di-auto-start oleh bot). Database: PostgreSQL (default
`postgresql+asyncpg://localhost:5432/llmora_dev`, atur via `DATABASE_URL`).

```
server/
├─ start-all.sh          # launcher (bot + webhook + proxy)
├─ proxy.py -> ../shared/proxy.py        # symlink (sumber tunggal di shared/)
├─ client_config.py -> ../shared/client_config.py  # symlink
├─ accounts.txt          # akun Zenmux (email|password)  ⚠️ RAHASIA
└─ telegram_bot/
   ├─ main.py bot.py webhook.py services.py models.py database.py config.py messages.py
   ├─ requirements.txt
   ├─ .env / .env.example         # konfigurasi (⚠️ .env rahasia)
   ├─ admin_config.json           # rate limit global
   └─ (DB: PostgreSQL via DATABASE_URL — tidak ada file DB lokal)
```

## 1. Persiapan
```bash
cd server/telegram_bot
pip install -r requirements.txt
cp .env.example .env          # lalu isi (lihat di bawah)
```

Isi `accounts.txt` (di `server/`), 1 akun per baris:
```
email@gmail.com|password
```

## 2. Konfigurasi `.env` (yang penting)
| Key | Keterangan |
|---|---|
| `TELEGRAM_BOT_TOKEN` | token dari BotFather |
| `ADMIN_IDS` | telegram_id admin (pisah koma) |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | login halaman admin web — **ganti password default** |
| `WEBHOOK_HOST` | `0.0.0.0` (biar bisa diakses dari luar di VPS) |
| `PAYMENT_WEBHOOK_PORT` | port webhook + admin (default `8080`) |
| `PROXY_PUBLIC_URL` | URL proxy yg dikirim ke client saat aktivasi (lokal: `http://127.0.0.1:8000`) |
| `KLIKQRIS_*` | kredensial pembayaran (opsional) |

## 3. Jalankan (LOKAL)
```bash
cd server
./start-all.sh
```
- Webhook + Admin : `http://127.0.0.1:8080`
- **Halaman Admin** : `http://127.0.0.1:8080/admin` → login **email + password** dari `.env`
- Proxy : `http://127.0.0.1:8000` (auto-start oleh bot)

Hentikan dengan `Ctrl+C` (mematikan bot, webhook, dan proxy).

> Catatan: proxy memakai **Playwright**. Sekali saja:
> ```bash
> python -m playwright install chromium
> ```

## 4. Halaman Admin
Di `/admin` bisa: lihat user, **rate limit per user** (edit), **booster aktif**,
**sisa durasi sesi**, token, serta aksi **Ban/Unban** dan **Grant booster Daily/Weekly**.
Login pakai email/password (tidak perlu API key / aktivasi).

## 5. Deploy ke VPS (NANTI)
Saat siap upload:
1. Upload seluruh folder `server/`.
2. `.env`: set `PROXY_PUBLIC_URL` & domain sesuai kebutuhan, `WEBHOOK_HOST=0.0.0.0`, ganti `ADMIN_PASSWORD`.
3. Pasang dependency + `python -m playwright install chromium`.
4. Proxy login Google butuh GUI → di VPS pakai **Xvfb** (virtual display) atau headful.
5. Taruh di balik **reverse proxy + HTTPS** (mis. `https://api.domainmu.com`, admin di `/admin`).
6. Jalankan via `./start-all.sh` (atau systemd service).

⚠️ Jangan commit/expose: `.env`, `accounts.txt`, dan dump database PostgreSQL.
Kredensial admin disimpan sebagai hash scrypt di tabel `admin_users` (database).

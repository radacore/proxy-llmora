# Tutorial Uji Coba Manual — LLMora

Panduan langkah demi langkah untuk menguji sistem **secara manual**, dari sisi
**Client** (user biasa) dan **Admin**. Semua perintah memakai `curl` supaya bisa
langsung di-copy-paste ke Terminal.

---

## 🔧 Persiapan

### 1. Jalankan semua service

```bash
cd "/Users/rada/Desktop/proxy ted"
./start-all.sh
```

Script ini menjalankan:

| Service | Port | Fungsi |
|---|---|---|
| **Proxy** (proxy.py) | `8000` | OpenAI-compatible API → Zenmux |
| **Webhook + Admin API** (webhook.py) | `8080` | Aktivasi, pembayaran, admin |
| **Telegram Bot** (bot.py) | — | Polling ke Telegram |

> Kalau hanya mau menguji satu komponen, bisa jalankan manual:
> ```bash
> python3 proxy.py                       # proxy saja (port 8000)
> cd telegram_bot && python3 main.py     # bot + webhook
> ```

### 2. Ambil data test dari database

Jalankan ini untuk mengisi variabel shell (dipakai di langkah berikutnya):

```bash
cd "/Users/rada/Desktop/proxy ted"
export LIC=$(sqlite3 telegram_bot/zenmux_bot.db "SELECT license_key FROM users WHERE id=1;")
export KEY=$(sqlite3 telegram_bot/zenmux_bot.db "SELECT api_key FROM users WHERE id=1;")
echo "License : $LIC"
echo "API Key : $KEY"
```

---

# 👤 BAGIAN A — Sebagai CLIENT

Simulasi seperti user yang pakai aplikasi desktop / Cline / OpenCode.

## A1. Cek proxy hidup — `/health`

Endpoint ini **tidak butuh** API key.

```bash
curl -s http://127.0.0.1:8000/health | python3 -m json.tool
```

✅ **Harapan:**
```json
{
    "status": "ok",
    "has_cookies": false,
    "active_account": null,
    "account_index": 0,
    "total_accounts": 1
}
```
> `has_cookies: false` itu normal sebelum ada request yang memicu auto-login.

---

## A2. Lihat daftar model — `/v1/models`

Juga **tidak butuh** API key.

```bash
curl -s http://127.0.0.1:8000/v1/models | python3 -m json.tool
```

✅ **Harapan:** daftar model (`claude-opus-4.8`, dll).

---

## A3. Aktivasi lisensi → dapat API key

> ℹ️ **Catatan:** endpoint `/api/activate` ada di **webhook (port 8080)**,
> BUKAN proxy (8000). Ini sudah ditangani — `app.py` kini otomatis menembak
> port 8080 (lihat [Temuan #1](#temuan--catatan) yang sudah diperbaiki).

```bash
curl -s -X POST http://127.0.0.1:8080/api/activate \
  -H "Content-Type: application/json" \
  -d "{\"license_key\": \"$LIC\", \"hwid\": \"TEST-HWID-001\"}" \
  | python3 -m json.tool
```

✅ **Harapan (jika device < 2):**
```json
{
    "success": true,
    "api_key": "llmora_....",
    "base_url": "http://127.0.0.1:8000",
    "message": "Aktivasi berhasil"
}
```

⚠️ **Jika muncul "Maksimal 2 device"** — user sudah punya 2 device terdaftar.
Reset dulu (lihat A6 perintah `/reset_device`) atau hapus device test via DB:
```bash
sqlite3 telegram_bot/zenmux_bot.db "DELETE FROM devices WHERE label IS NULL AND user_id=1 LIMIT 1;"
```

> HWID yang kamu kirim (`TEST-HWID-001`) akan di-hash SHA256 lalu disimpan.
> Ingat HWID mentah ini — dipakai lagi di langkah A4.

---

## A4. Panggil proxy — `/v1/chat/completions`

### Varian 1: Tanpa HWID (hanya API key)

```bash
curl -s -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-opus-4.8",
    "messages": [{"role": "user", "content": "Halo, tes 123"}],
    "stream": false
  }' | python3 -m json.tool
```

### Varian 2: Dengan HWID (sesuai yang diaktivasi di A3)

```bash
curl -s -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H "X-HWID: TEST-HWID-001" \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-opus-4.8","messages":[{"role":"user","content":"Hi"}],"stream":false}' \
  | python3 -m json.tool
```

✅ **Harapan — 2 kemungkinan:**
- **Balasan chat** (kalau auto-login Chrome berhasil dapat cookies Zenmux), atau
- **HTTP 503** `"Belum ada cookies valid & auto-login gagal"` — ini **normal** jika
  Chrome belum bisa login (butuh GUI + akun Zenmux valid di `accounts.txt`).

> Yang diuji di sini adalah **lapisan auth proxy**. Lolos auth = sukses, terlepas
> dari hasil upstream. Kalau dapat 503, berarti auth **sudah lolos** (bagus).

---

## A5. Uji keamanan (negative test)

### Tanpa API key → harus **401**
```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST \
  http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-opus-4.8","messages":[{"role":"user","content":"x"}]}'
```
✅ **Harapan:** `401`

### API key salah → harus **403**
```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST \
  http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer KEY_NGAWUR_123" \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-opus-4.8","messages":[{"role":"user","content":"x"}]}'
```
✅ **Harapan:** `403`

### Spam request → harus kena **429** (rate limit)
```bash
for i in $(seq 1 15); do
  curl -s -o /dev/null -w "req $i -> %{http_code}\n" -X POST \
    http://127.0.0.1:8000/v1/chat/completions \
    -H "Authorization: Bearer $KEY" \
    -H "Content-Type: application/json" \
    -d '{"model":"claude-opus-4.8","messages":[{"role":"user","content":"x"}]}'
done
```
✅ **Harapan:** beberapa request awal lolos, lalu muncul `429` (limit global di
`admin_config.json`, default 10/menit).

---

## A6. Lewat Telegram Bot (client)

Buka chat ke bot Telegram kamu, lalu coba command berikut **berurutan**:

| Command | Fungsi |
|---|---|
| `/start` | Registrasi / sambutan |
| `/login` | Login akun |
| `/my_license` | Lihat license key |
| `/api_key` | Lihat / generate API key |
| `/devices` | Daftar device terdaftar |
| `/reset_device` | Reset device (max 2x/minggu) |
| `/claim` | Klaim booster gratis (1x) |
| `/boosters` | Lihat booster aktif |
| `/buy` | Beli booster (QRIS) |
| `/payment` | Cek status pembayaran |
| `/status` | Status pemakaian |

---

## A7. Lewat Desktop App (app.py)

```bash
cd "/Users/rada/Desktop/proxy ted"
python3 app.py
```

Alur di GUI:
1. **Activation** — masukkan License Key → klik Activate (HWID otomatis)
2. **Onboarding** — input email Google
3. **Home** — tombol Connect/Stop untuk menjalankan proxy

> ✅ Tombol Activate di app.py kini sudah menembak port 8080 yang benar
> (lihat [Temuan #1](#temuan--catatan) — sudah diperbaiki).

---

# 🛡️ BAGIAN B — Sebagai ADMIN

Admin API ada di **port 8080**. Auth pakai **session token** (`X-Admin-Token`)
hasil login.

Kredensial default (ada di `telegram_bot/admin_auth.json`):
- **Email:** `admin@llmora.id`
- **Password:** `Indonesi@12`  → ⚠️ **ganti setelah testing** (lihat B5)

## B1. Login admin → dapat token

```bash
export TOKEN=$(curl -s -X POST http://127.0.0.1:8080/api/admin/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@llmora.id","password":"Indonesi@12"}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin).get('token',''))")
echo "Admin token: $TOKEN"
```
✅ **Harapan:** token hex panjang tercetak. Kalau kosong → email/password salah.

---

## B2. Daftar semua user

```bash
curl -s http://127.0.0.1:8080/api/admin/users \
  -H "X-Admin-Token: $TOKEN" | python3 -m json.tool
```
✅ **Harapan:** array `users` berisi id, telegram_id, license, device_count, dll.

---

## B3. Dashboard (statistik)

```bash
curl -s http://127.0.0.1:8080/api/admin/dashboard \
  -H "X-Admin-Token: $TOKEN" | python3 -m json.tool
```
✅ **Harapan:** total_users, active_licenses, total_devices, active_sessions,
recent activity, top_users, dan status proxy.

---

## B4. Lihat & ubah Global Rate Limit

```bash
# Lihat
curl -s http://127.0.0.1:8080/api/admin/global-rate-limit \
  -H "X-Admin-Token: $TOKEN" | python3 -m json.tool

# Ubah ke 30/menit
curl -s -X POST http://127.0.0.1:8080/api/admin/global-rate-limit \
  -H "X-Admin-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"limit": 30}' | python3 -m json.tool
```
✅ **Harapan:** `{"success": true, "limit": 30}`. Cek `admin_config.json` ikut berubah.

---

## B5. Ganti password admin

```bash
curl -s -X POST http://127.0.0.1:8080/api/admin/change-password \
  -H "X-Admin-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"current_password":"Indonesi@12","new_password":"PasswordBaru99"}' \
  | python3 -m json.tool
```
✅ **Harapan:** `{"success": true, "message": "Password berhasil diubah"}`

---

## B6. Uji keamanan admin (negative test)

Akses tanpa token → harus **Unauthorized**:
```bash
curl -s http://127.0.0.1:8080/api/admin/users | python3 -m json.tool
```
✅ **Harapan:** `{"success": false, "message": "Unauthorized"}`

---

## B7. Admin Panel HTML (browser)

Buka di browser:
```
http://127.0.0.1:8080/admin
```
Login dengan email/password admin. Tersedia tabel users, rate limit, dan stats.

---

## B8. Admin lewat Telegram Bot

Hanya untuk telegram_id yang ada di `ADMIN_IDS` (.env).

| Command | Fungsi |
|---|---|
| `/admin_users` | Daftar user |
| `/admin_user <id>` | Detail user |
| `/admin_ban <id>` / `/admin_unban <id>` | Ban / unban |
| `/admin_stats` | Statistik |
| `/admin_fuel` `/admin_fuel_add` `/admin_fuel_del` | Kelola akun fuel (Zenmux) |
| `/admin_models` `/admin_model_add` | Kelola model AI |
| `/admin_proxy_start` `/admin_proxy_stop` `/admin_proxy_config` | Kontrol proxy |
| `/admin_limit` | Atur tier limit |
| `/admin_forcepay <id>` | Tandai pembayaran manual |
| `/admin_reset_user <id>` | Reset device user |

---

## B9. Admin Desktop App (admin_app.py)

```bash
cd "/Users/rada/Desktop/proxy ted"
python3 admin_app.py
```
Login dengan kredensial admin → kelola user, rate limit, dan lihat stats via GUI.

---

# 📝 Temuan / Catatan

### ✅ Temuan #1 — Salah port aktivasi di `app.py` (SUDAH DIPERBAIKI)
**Dulu:** `app.py` menembak `http://127.0.0.1:8000/api/activate`, padahal
`/api/activate` ada di **webhook port 8080**. Akibatnya tombol Activate di GUI
gagal (proxy 8000 tidak punya endpoint itu → 401).

**Perbaikan yang sudah diterapkan:**
- Ditambah konstanta `DEFAULT_ACTIVATION_URL = "http://127.0.0.1:8080/api/activate"`
  dan `DEFAULT_WEBHOOK_PORT = "8080"` di `app.py`.
- `do_activate()` kini memakai konstanta tersebut (bukan lagi hardcode 8000).
- Bonus: perbaikan pembacaan pesan error — sebelumnya baca field `error`,
  padahal webhook mengirim `message`. Kini pesan asli tampil (mis.
  "Maksimal 2 device", "License Key tidak ditemukan").

### Catatan — Chat completion butuh cookies Zenmux
`/v1/chat/completions` baru bisa membalas teks jika proxy berhasil auto-login ke
Zenmux via Chrome (nodriver) dan dapat cookies. Tanpa GUI / akun valid, wajar
muncul **503**. Untuk uji **auth saja**, 503 sudah berarti lolos.

### Catatan keamanan
- Password admin default `Indonesi@12` → segera ganti (B5).
- `accounts.txt` menyimpan password Zenmux **plaintext** — jaga kerahasiaannya.
- Endpoint proxy tidak punya HTTPS; untuk produksi taruh di balik reverse proxy.

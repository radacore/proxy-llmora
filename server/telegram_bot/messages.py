# ── Pesan Bot dalam Bahasa Indonesia ─────────────────────────────

WELCOME = """
🎉 *Selamat datang di LLMora Bot!*

Bot ini adalah pusat lisensi untuk aplikasi desktop LLMora.

Login Telegram dulu untuk mengakses fitur:
- /my_license — Buat / lihat License Key (GRATIS)
- /devices — Kelola perangkat
- /buy — Beli booster (opsional, untuk tambah limit)
"""

LOGIN_PROMPT = """
🔐 *Login Telegram*

Klik /login untuk memulai.
Login menggunakan akun Telegram kamu sudah cukup — tidak perlu HWID.

HWID akan di-generate otomatis oleh aplikasi desktop LLMora.
"""

LOGIN_SUCCESS = """
✅ *Login Berhasil!*

Akun Telegram kamu telah terverifikasi.
License Key kamu sudah otomatis dibuat (GRATIS) — lihat via /my_license.

Gunakan /menu untuk melihat semua perintah.
Booster opsional bisa dibeli via /buy untuk menambah limit penggunaan.
"""

LOGIN_FAILED = """
❌ *Login Gagal!*

Silakan coba lagi dengan /login
"""

LOGIN_ALREADY = """
⚠️ *Kamu sudah login!*

Akun Telegram `{username}` terdaftar dengan:
- Perangkat terdaftar: {device_count}x

Gunakan /menu untuk melihat menu utama.
"""

MENU = """
📋 *Menu Utama LLMora Bot*

🔐 *Akun & Lisensi*
/login — Login Telegram
/my_license — Buat / lihat License Key (GRATIS)
/api_key — Tampilkan API key proxy
/status — Status akun & sisa kuota
/devices — Lihat perangkat terdaftar
/reset_device — Reset perangkat (2x/minggu)

🎁 *Booster*
/claim — Klaim booster gratis
/buy — Beli booster (opsional, tambah limit)
/boosters — Lihat booster aktif

💳 *Pembayaran*
/payment <id> — Cek status pembayaran

❓ *Bantuan*
/help — Bantuan & panduan
"""

API_KEY_INSTRUCTIONS = """
🔑 *API Key Kamu*

```
{api_key}
```

*Cara pakai:*
Setiap request ke proxy LLMora harus menyertakan header:
```
Authorization: Bearer {api_key}
```

*Endpoint proxy:*
`{base_url}/v1/chat/completions`

*Contoh curl:*
```bash
curl {base_url}/v1/chat/completions \\
  -H "Authorization: Bearer {api_key}" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "model": "claude-opus-4.8",
    "messages": [{{"role": "user", "content": "Hello"}}]
  }}'
```
"""

API_KEY_REGENERATED = """
🔄 *API Key Diganti!*

API key lama sudah tidak berlaku.
Gunakan key baru di atas untuk akses proxy.
"""

PROXY_STATUS = """
🌐 *Status Proxy*

Status: `{status}`
Host: `{host}`
Port: `{port}`
Endpoint: `{base_url}/v1/chat/completions`

*Cara pakai di Cline / Roo Code:*
Setel OpenAI base URL ke: `{base_url}`
*Authorization:* Bearer `{api_key}`
"""

PROXY_STARTED = """
✅ *Proxy Dimulai!*

Proxy berjalan di: `{base_url}`
Host: `{host}`
Port: `{port}`

Copy endpoint ini ke AI client kamu:
`{base_url}/v1/chat/completions`
"""

PROXY_STOPPED = """
🛑 *Proxy Dihentikan.*

Proxy server telah dimatikan.
Gunakan /proxy_start untuk memulai lagi.
"""

PROXY_ERROR = """
❌ *Gagal Memulai Proxy*

Error: `{error}`
Pastikan port `{port}` tidak terpakai dan coba lagi.
"""

USAGE_STATUS = """
📊 *Status Penggunaan*

*Paket*: {package_info}
*Sesi ke-*: `{session_num}`
*Durasi*: `{duration_used}` / `{duration_limit}`
*Token terpakai*: `{tokens_used:,}` / `{tokens_limit:,}`
*Sisa token*: `{tokens_remaining:,}`

*Booster aktif*: {boosters_active}

*Sesi berikutnya*: {next_session_limit}
"""

USAGE_LIMIT_REACHED = """
⚠️ *Batas Penggunaan Tercapai!*

Kamu telah mencapai batas penggunaan untuk sesi ini.
- Token: {tokens_used:,} / {tokens_limit:,}
- Durasi: {duration_used} / {duration_limit}

Gunakan /claim untuk booster gratis
atau /buy untuk membeli booster tambahan.
"""

BOOSTER_CLAIM_SUCCESS = """
🎉 *Booster Gratis Berhasil Diklaim!*

Kamu mendapatkan tambahan limit penggunaan.
Sisa booster gratis: `{remaining}x`

Gunakan /status untuk melihat limit terbaru.
"""

BOOSTER_CLAIM_EMPTY = """
😅 *Booster Gratis Habis!*

Kamu sudah menggunakan semua booster gratis.
Kamu bisa membeli booster tambahan via /buy
"""

BOOSTER_LIST = """
🎁 *Daftar Booster*

*Booster Aktif:*
{active_boosters}

*Paket Tersedia:*
{packages}

━━━━━━━━━━━━━━━━━━━
Sisa booster gratis: `{free_remaining}x`
"""

PACKAGE_LIST = """
📦 *Paket Booster*

{satuan}
*Satuan* — Rp{price_satuan:,}
➡️ Tambah limit +{token_bonus}% token

{daily}
*Daily* — Rp{price_daily:,}
➡️ Booster aktif 1 hari penuh

{weekly}
*Weekly* — Rp{price_weekly:,}
➡️ Booster aktif 7 hari

Gunakan /buy <nama_paket>
Contoh: `/buy satuan`
"""

PAYMENT_MENU = """
💳 *Pembayaran*

Pilih paket booster:
{packages}

Ketik: `/buy <nama_paket>`
"""

QRIS_PAYMENT_CREATED = """
🧾 *Pembayaran QRIS Dibuat!*

Paket: *{package}*
Harga: Rp{amount:,}
Total Dibayar: Rp{total_amount}
Referensi: `{reference}`
Batas Bayar: {expired_at}

💳 *Cara Bayar:*
1. Screenshot QR code di atas
2. Buka `GoPay / Dana / OVO / ShopeePay / Mobile Banking`
3. Pilih \"Bayar QRIS\"
4. Scan screenshot QR code
5. Konfirmasi pembayaran

Setelah bayar, cek status dengan:
`/payment {reference}`
"""

PAYMENT_CREATED = """
🧾 *Pembayaran Dibuat!*

Paket: {package}
Jumlah: Rp{amount:,}
Referensi: `{reference}`
Status: `{status}`

{payment_instructions}

Gunakan /payment `{reference}` untuk cek status.
"""

PAYMENT_SUCCESS = """
✅ *Pembayaran Berhasil!*

Paket `{package}` telah aktif.
Limit kamu telah ditambahkan.

Terima kasih atas dukungannya! 🙏
"""

PAYMENT_FAILED = """
❌ *Pembayaran Gagal*

Status: {status}
Silakan coba lagi dengan /buy
"""

ADMIN_MENU = """
⚙️ *Panel Admin*

👥 *User*
/admin_users — Daftar semua user
/admin_user <id> — Detail user
/admin_ban <id> — Ban user
/admin_unban <id> — Unban user

⛽ *Fuel Accounts*
/admin_fuel — Daftar akun bahan bakar
/admin_fuel_add <email|pass> — Tambah akun
/admin_fuel_del <id> — Hapus akun

⚙️ *Konfigurasi*
/admin_limit — Lihat config limit
/admin_booster_config — Config booster gratis
/admin_set <key> <value> — Set config
/admin_forcepay <ref> — Force pay (testing)

📊 *Laporan*
/admin_stats — Statistik sistem
/admin_logs — Log aktivitas

🔄 *Device Reset*
/admin_reset_user <telegram_id> — Reset device user

🤖 *Model*
/admin_models — Daftar model
/admin_model_add <name> <upstream> — Tambah model

🚀 *Proxy*
/admin_proxy_start — Mulai proxy server
/admin_proxy_stop — Hentikan proxy server
/admin_proxy_config — Config host/port proxy
"""

ADMIN_USER_DETAIL = """
👤 *Detail User*

Telegram ID: `{telegram_id}`
Username: @{username}
Status: {status}
Admin: {is_admin}

Perangkat: {device_count}x
Sesi pemakaian: {session_count}
Booster gratis sisa: {free_boosters}
Total transaksi: {txn_count}

Dibuat: {created_at}
Terakhir login: {last_login}
"""

STATS_REPORT = """
📊 *Statistik Sistem*

👥 User terdaftar: {total_users}
✅ User aktif: {active_users}
🚫 User banned: {banned_users}

🚀 Sesi aktif sekarang: {active_sessions}
📈 Total token terpakai: {total_tokens:,}

⛽ Akun fuel: {fuel_total} ({fuel_active} aktif)
💰 Total revenue: Rp{total_revenue:,}
🎁 Booster diklaim: {total_boosters_claimed}
"""

HELP_TEXT = """
❓ *Bantuan LLMora Bot*

*Cara Memulai:*
1. Login Telegram via /login
2. Dapatkan License Key GRATIS via /my_license
3. Buka aplikasi desktop LLMora, masukkan License Key
4. Aplikasi akan memberikan API Key
5. Gunakan API Key di AI client (Cline, Roo Code, dll)
6. (Opsional) Beli booster via /buy untuk menambah limit

*Penting:*
- License Key GRATIS — /buy hanya untuk booster (tambah limit)
- 1 lisensi = maks {max_devices} perangkat
- Reset perangkat 2x/minggu via /reset_device
- Hubungi admin jika ada masalah

*Perintah:*
/menu — Menu utama
/start — Mulai bot
/my_license — Lihat License Key
/api_key — Tampilkan API key
/devices — Lihat perangkat
/reset_device — Reset perangkat
"""

UNKNOWN_COMMAND = """
❓ Perintah tidak dikenal. Ketik /menu untuk melihat perintah yang tersedia.
"""

LICENSE_INFO = """
🔑 *License Key Kamu*

License Key: `{license_key}`
Status: `{status}`
Perangkat terdaftar: `{device_count}` / `{max_devices}`

License Key ini *GRATIS*. Gunakan untuk aktivasi di aplikasi desktop LLMora.
Setiap lisensi maksimal {max_devices} perangkat.
Ingin limit lebih besar? Beli booster (opsional) via /buy.
"""

DEVICE_LIST = """
📱 *Perangkat Terdaftar*

{device_list}

Sisa reset minggu ini: `{resets_remaining}x` (maks 2x/minggu)
Gunakan /reset_device untuk menghapus semua perangkat.
"""

DEVICE_EMPTY = """
📱 *Belum ada perangkat terdaftar.*

Aktivasi perangkat dilakukan melalui aplikasi desktop LLMora.
Gunakan License Key kamu di aplikasi untuk mendaftarkan perangkat.
"""

DEVICE_RESET_CONFIRM = """
⚠️ *Konfirmasi Reset Perangkat*

Kamu akan menghapus SEMUA perangkat terdaftar ({device_count} device).
Setelah reset, kamu bisa aktivasi ulang dari aplikasi desktop.

Sisa reset minggu ini: `{resets_remaining}x`

Lanjutkan? /reset_device_confirm
"""

DEVICE_RESET_OK = """
✅ *Semua perangkat berhasil direset!*

Kamu bisa aktivasi ulang dari aplikasi desktop LLMora.
Hubungi admin jika ada masalah.
"""

DEVICE_RESET_LIMIT = """
⛔ *Batas reset mingguan tercapai!*

Kamu sudah melakukan reset 2x minggu ini.
Reset otomatis tersedia setiap hari Senin.

Hubungi admin jika ada masalah darurat:
/admin_reset_user <user_id>
"""

NO_LICENSE = """
⏳ *License Key sedang disiapkan.*

License Key GRATIS untuk semua user. Coba lagi /my_license sebentar.
Kalau masih belum muncul, login ulang via /login atau hubungi admin.
"""

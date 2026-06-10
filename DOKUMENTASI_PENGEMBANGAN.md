# Dokumentasi Pengembangan — Zenmux Proxy

> Dokumen ini merangkum **pengembangan proxy sebelumnya** (kondisi saat ini) dan **planning fitur selanjutnya** (roadmap pengembangan). Dokumen ditujukan sebagai acuan teknis dan perencanaan produk.

---

## 📌 Daftar Isi

1. [Bagian 1 — Ringkasan Pengembangan Sebelumnya](#bagian-1--ringkasan-pengembangan-sebelumnya)
2. [Bagian 2 — Planning / Roadmap Selanjutnya](#bagian-2--planning--roadmap-selanjutnya)
   - [1. Login Discord (Server ID + HWID)](#1-login-discord-server-id--hwid)
   - [2. GUI Aplikasi (Sisi User)](#2-gui-aplikasi-sisi-user)

   - [3. Localhost Custom Field](#3-localhost-custom-field)
   - [4. Limitasi Penggunaan (Token % + Durasi Berjenjang)](#4-limitasi-penggunaan-token--durasi-berjenjang)
   - [5. Booster Limit (1x Gratis)](#5-booster-limit-1x-gratis)
   - [6. Donate Booster (Satuan, Daily, Weekly)](#6-donate-booster-satuan-daily-weekly)
   - [7. Pembayaran via API Gateway](#7-pembayaran-via-api-gateway)
   - [8. Dashboard Admin](#8-dashboard-admin)
   - [9. Penambahan Model Terbaru (Admin)](#9-penambahan-model-terbaru-admin)
3. [Arsitektur Target (Gabungan)](#arsitektur-target-gabungan)
4. [Roadmap Bertahap (Fase)](#roadmap-bertahap-fase)
5. [Pertimbangan Keamanan & Legal](#pertimbangan-keamanan--legal)

---

## Bagian 1 — Ringkasan Pengembangan Sebelumnya

### Gambaran Umum

`proxy.py` adalah **proxy server OpenAI-compatible** berbasis **FastAPI** yang menjembatani client (Cline, Roo Code, OpenCode) ke layanan **Zenmux** (`zenmux.ai`). Fitur utamanya adalah **auto-login (Google OAuth)** dan **auto-renew quota** secara otomatis — sehingga cukup 1 akun email, proxy bisa terus berjalan karena saat quota habis, akun dihapus lalu di-login ulang agar quota reset menjadi fresh.

| Atribut | Nilai |
|---|---|
| Bahasa | Python 3 |
| Framework Web | FastAPI + Uvicorn |
| HTTP Client | `cloudscraper25` (bypass Cloudflare) |
| Browser Automation | `nodriver` (Chrome non-headless) |
| Versi App | 4.1.0 |
| Default Model | `anthropic/claude-opus-4.8:amazon-bedrock` |

### Alur Kerja Saat Ini

```
┌──────────┐    OpenAI API     ┌────────────┐   cloudscraper   ┌──────────┐
│  Client  │ ───────────────►  │  proxy.py  │ ───────────────► │ Zenmux   │
│ (Cline)  │ ◄─────────────── │  (FastAPI) │ ◄─────────────── │ zenmux.ai│
└──────────┘                   └─────┬──────┘                  └──────────┘
                                     │
                              auto-login / renew
                                     ▼
                              ┌────────────┐    Google OAuth   ┌──────────┐
                              │  nodriver  │ ───────────────► │ Google   │
                              │  (Chrome)  │                   │ accounts │
                              └────────────┘                   └──────────┘
```

### Mekanisme Renew (Inti Proxy)

| Status Upstream | Arti | Aksi Proxy |
|---|---|---|
| **402** | Quota HABIS | **RENEW**: DELETE akun → login ulang email sama → ambil cookie fresh → retry |
| **401 / 5xx** | Unauthorized / server error | **RELOGIN**: login ulang → ambil cookie → retry |
| Lainnya | — | Tidak ada aksi |

### Komponen Utama yang Sudah Ada

| Komponen | Status | Keterangan |
|---|---|---|
| Proxy OpenAI-compatible | ✅ Selesai | `/v1/chat/completions`, `/v1/models`, `/health` |
| Auto-login Google OAuth | ✅ Selesai | Fast flow + legacy fallback + quick relogin |
| Auto-renew quota (402) | ✅ Selesai | Delete account + relogin |
| Streaming (SSE) | ✅ Selesai | Dengan retry + exponential backoff |
| Multi-akun (cyclic) | ✅ Selesai | Baca dari `accounts.txt` |
| Cloudflare bypass | ✅ Selesai | `cloudscraper25` + warmup |
| Konfigurasi host/port/accounts | ✅ Selesai | Via argumen CLI |

### Keterbatasan yang Diketahui (Menjadi Dasar Planning)

- ❌ **Tidak ada autentikasi** pada endpoint proxy — terbuka untuk semua.
- ❌ **Tidak ada GUI** — hanya CLI.
- ❌ **Tidak ada sistem limitasi / kuota** penggunaan per user.
- ❌ **Tidak ada sistem pembayaran / monetisasi**.
- ❌ **Tidak ada dashboard admin**.
- ❌ **Model hard-coded** — perlu update manual.
- ❌ **Password plaintext** di `accounts.txt`.
- ❌ **Browser non-headless wajib** — butuh GUI environment.

> Planning di bawah dirancang untuk **menutup keterbatasan ini** dan mengubah proxy dari tool personal menjadi **produk berbasis layanan (SaaS-like)** dengan kontrol akses, monetisasi, dan administrasi.

---

## Bagian 2 — Planning / Roadmap Selanjutnya

### 1. Login Discord (Server ID + HWID)

**Tujuan:** Autentikasi user berbasis keanggotaan Discord + identitas perangkat (HWID), sebagai gerbang akses sebelum bisa memakai proxy.

**Mekanisme:**
- User melakukan login dengan mengirim **Discord Server ID** dan **HWID** (Hardware ID unik perangkat).
- Sistem memverifikasi:
  1. Apakah user adalah **member** dari server Discord yang ditentukan (via Discord Bot / OAuth2).
  2. Apakah **HWID** terdaftar / belum melebihi batas perangkat per akun.
- HWID mengikat lisensi ke 1 (atau N) perangkat → mencegah sharing akun.

**Komponen Teknis:**
- Discord Bot (atau OAuth2) untuk cek membership & role.
- Endpoint `POST /auth/discord/login` → body: `{ "server_id": "...", "hwid": "..." }`.
- Tabel `devices` (mapping `user_id` ↔ `hwid` ↔ `last_seen`).
- Generate **session token / JWT** setelah verifikasi berhasil.

**Catatan Keamanan:**
- HWID harus di-hash sebelum disimpan.
- Batasi jumlah HWID per user (mis. maks 1–2 perangkat).
- Verifikasi membership Discord secara berkala (re-validate).

---

### 2. GUI Aplikasi (Sisi User)

**Tujuan:** Menyediakan antarmuka grafis bagi user (menggantikan CLI). Login user **hanya** lewat Discord (Server ID + HWID) — lihat poin 1.

> ⚠️ **Penting:** Field **Account / Password / Email (Gmail)** **TIDAK** ada di GUI user. Kredensial Gmail tersebut adalah **akun upstream Zenmux ("bahan bakar utama" / fuel)** yang dikelola di **backend melalui dashboard admin** (lihat poin 8), bukan diisi oleh user.

**Elemen GUI User:**
- **Login Discord** (Server ID + HWID) → satu-satunya cara user masuk.
- Indikator status koneksi proxy (running / stopped).
- **Localhost custom field** (Host/Port — lihat poin 3).
- Tampilan kuota & durasi sisa penggunaan (lihat poin 4).
- Akses booster: klaim free booster & beli/donate booster (lihat poin 5 & 6).

**Opsi Teknologi GUI:**

| Opsi | Kelebihan | Kekurangan |
|---|---|---|
| **Electron** (web-based) | Reuse web stack, cross-platform | Berat (bundling Chromium) |
| **Tauri** (Rust + webview) | Ringan, aman, cross-platform | Perlu Rust toolchain |
| **PyQt / PySide** | Native Python (sesuai proxy.py) | Styling lebih terbatas |
| **Tkinter** | Bawaan Python, simpel | UI kurang modern |

> **Rekomendasi:** **Tauri** atau **PyQt/PySide** (agar konsisten dengan backend Python).

**Alur Login User (Discord-only):**
```
[GUI] → input Server ID + HWID → [Login Discord]
     → kirim ke backend → verifikasi (Discord membership + HWID)
     → jika sukses: simpan session token → buka panel utama
     → jika gagal: tampilkan pesan error
```

> Akun Gmail upstream (bahan bakar) sudah disiapkan admin di backend — user tidak pernah melihat/mengisinya.


---

### 3. Localhost Custom Field

**Tujuan:** Memungkinkan user mengkustomisasi alamat & port localhost proxy agar tidak terpaku pada default `127.0.0.1:8000`.

**Implementasi:**
- Field input di GUI: **Host** (default `127.0.0.1`) dan **Port** (default `8000`).
- Validasi: port range (1024–65535), cek port belum terpakai.
- Simpan preferensi user (config lokal).
- Proxy dijalankan dengan host/port custom → tampilkan endpoint final (mis. `http://127.0.0.1:8080/v1`).
- Tombol **Copy** untuk menyalin base URL ke clipboard (memudahkan setup di Cline/Roo).

**Backend:** sudah didukung sebagian via `parse_args()` (`--host`, `--port`) — tinggal dihubungkan ke GUI.

---

### 4. Limitasi Penggunaan (Token % + Durasi Berjenjang)

**Tujuan:** Membatasi penggunaan berdasarkan **persentase token** yang dipakai DAN **durasi waktu** penggunaan, dengan skema berjenjang yang dapat dikustomisasi admin.

**Skema Durasi Berjenjang (Default — dapat diubah dari dashboard admin):**

| Sesi ke- | Durasi Penggunaan |
|---|---|
| 1 (pertama) | 1 jam |
| 2 (kedua) | 2 jam |
| 3 (ketiga) | 3 jam |
| 4 | 4 jam |
| 5 (maksimal) | **24 jam** |

> Semua nilai durasi & jumlah jenjang **dapat di-custom** dari dashboard admin.

**Limitasi Token (Persen):**
- Penggunaan dibatasi berdasarkan **persentase token** dari kuota yang dialokasikan.
- Contoh: user dapat 100% kuota token → saat mencapai threshold (mis. 80%/100%), akses dihentikan / diberi peringatan.
- Tracking token via response usage dari upstream (`prompt_tokens`, `completion_tokens`, `total_tokens`).

**Komponen Teknis:**
- Tabel `usage_sessions` (`user_id`, `session_number`, `started_at`, `duration_limit`, `token_used`, `token_limit_pct`).
- Middleware yang menghitung token tiap request & membandingkan dengan limit.
- Timer / scheduler untuk menghentikan akses saat durasi habis.
- Konfigurasi jenjang disimpan di tabel `limit_config` (editable via admin).

---

### 5. Booster Limit (1x Gratis)

**Tujuan:** Memberikan **booster gratis 1 kali** untuk menambah limit penggunaan — sebagai alat promosi.

**Mekanisme:**
- Setiap user baru mendapat **1x free booster** (default).
- Booster menambah kuota/durasi (mis. +token% atau +durasi).
- Jumlah free booster **dapat diatur dari dashboard admin** (untuk keperluan promosi, mis. event → 3x gratis).
- Setelah free booster habis → user harus **donate/beli** booster (lihat poin 6).

**Komponen Teknis:**
- Field `free_booster_remaining` di tabel user.
- Tabel `booster_config` (`free_booster_count` — editable admin).
- Endpoint `POST /booster/claim` (validasi sisa free booster).

---

### 6. Donate Booster (Satuan, Daily, Weekly)

**Tujuan:** Monetisasi lewat pembelian/donasi booster dengan beberapa paket.

**Paket Booster:**
| Paket | Deskripsi |
|---|---|
| **Satuan** | Sekali pakai — menambah limit untuk 1 sesi/jumlah token tertentu |
| **Daily** | Booster aktif untuk durasi harian (berlaku 1 hari) |
| **Weekly** | Booster aktif untuk durasi mingguan (berlaku 1 minggu) |

**Mekanisme:**
- User memilih paket → proses pembayaran (via API Gateway, lihat poin 7).
- Setelah pembayaran sukses → booster diaktifkan & limit user di-update.
- Daily/Weekly memiliki **masa berlaku (expiry)** → otomatis nonaktif setelah lewat.

**Komponen Teknis:**
- Tabel `boosters` (`user_id`, `type` [satuan/daily/weekly], `activated_at`, `expires_at`, `status`).
- Tabel `booster_packages` (harga & benefit tiap paket — editable admin).
- Scheduler untuk expire booster daily/weekly.

---

### 7. Pembayaran via API Gateway

**Tujuan:** Integrasi pembayaran untuk donate booster (poin 6) menggunakan **payment gateway API**.

**Pilihan Gateway (contoh):**
- **Midtrans** / **Xendit** / **Tripay** (lokal Indonesia — support QRIS, e-wallet, VA).
- **Stripe** / **PayPal** (internasional).

**Alur Pembayaran:**
```
[User pilih paket booster]
   → backend buat invoice/transaksi via Gateway API
   → user bayar (QRIS / VA / e-wallet / card)
   → Gateway kirim webhook callback (status: paid)
   → backend verifikasi signature webhook
   → aktifkan booster + update limit user
   → notifikasi ke user (GUI / Discord)
```

**Komponen Teknis:**
- Endpoint `POST /payment/create` → buat transaksi.
- Endpoint `POST /payment/webhook` → terima callback gateway (verifikasi signature wajib).
- Tabel `transactions` (`user_id`, `package`, `amount`, `gateway_ref`, `status`, `created_at`, `paid_at`).
- Penanganan status: `pending`, `paid`, `failed`, `expired`.

**Catatan Keamanan:**
- **Verifikasi signature webhook** wajib (cegah pemalsuan).
- Jangan percaya status dari client — selalu konfirmasi ke gateway.
- Simpan log transaksi untuk audit.

---

### 8. Dashboard Admin

**Tujuan:** Panel kontrol bagi admin untuk mengelola seluruh sistem.

**Fitur Dashboard Admin:**
- 📊 **Statistik:** jumlah user aktif, total request, token terpakai, revenue.
- 👥 **Manajemen User:** lihat/edit/ban user, reset limit, lihat HWID & device.
- ⚙️ **Konfigurasi Limit:** atur skema durasi berjenjang (poin 4) & token %.
- 🎁 **Konfigurasi Booster:** atur jumlah free booster (poin 5) & paket donate (poin 6).
- 💳 **Transaksi:** lihat riwayat & status pembayaran (poin 7).
- 🤖 **Manajemen Model:** tambah/edit/hapus model (poin 9).
- 🔐 **Konfigurasi Discord:** set Server ID, role yang diizinkan, batas HWID.
- ⛽ **Manajemen Akun "Bahan Bakar" (Fuel):** input/kelola **akun Gmail upstream Zenmux** (account/password/email) — inilah pengganti `accounts.txt`. Tambah/hapus/disable akun, lihat status quota & login tiap akun. **Hanya admin** yang punya akses ke kredensial ini.
- 📝 **Log & Audit:** log aktivitas, error, dan renew akun.


**Komponen Teknis:**
- Frontend admin: web app (React/Vue/Next.js) atau panel terpisah.
- Backend: endpoint admin terproteksi (`/admin/*`) dengan **role-based access control (RBAC)**.
- Autentikasi admin terpisah (mis. admin login + 2FA).

---

### 9. Penambahan Model Terbaru (Admin)

**Tujuan:** Memungkinkan admin menambah/mengelola daftar model dari dashboard (menggantikan model hard-coded).

**Mekanisme:**
- Admin dapat **menambah model baru** (mis. `anthropic/claude-x`, `openai/gpt-x`) lewat dashboard.
- Field per model: `id`, `display_name`, `upstream_model`, `enabled`, `default?`.
- Daftar model disimpan di database → endpoint `/v1/models` membaca dari DB (dinamis).
- `resolve_model()` & `MODEL_MAP` diubah agar membaca dari DB, bukan hard-coded.

**Komponen Teknis:**
- Tabel `models` (`id`, `display_name`, `upstream_id`, `enabled`, `is_default`, `created_at`).
- Endpoint admin: `POST/PUT/DELETE /admin/models`.
- Refactor `proxy.py`: ganti konstanta `DEFAULT_MODEL` & `MODEL_MAP` → query DB.
- Cache daftar model (refresh berkala) untuk performa.

---

## Arsitektur Target (Gabungan)

```
┌─────────────────────────────────────────────────────────────────────┐
│                       GUI APP USER (Tauri/PyQt)                       │
│  [Server ID] [HWID] [Login Discord]  | Host/Port custom | Status     │
│  (TANPA field Gmail — kredensial fuel ada di admin)                  │
└───────────────┬───────────────────────────────────────────┬──────────┘
                │ session token                              │ proxy local
                ▼                                            ▼
        ┌───────────────┐                          ┌──────────────────┐
        │  AUTH SERVICE │◄── Discord Bot/OAuth      │  PROXY (proxy.py)│
        │ (Discord+HWID)│    + HWID verify          │  OpenAI-compat   │
        └───────┬───────┘                           └────────┬─────────┘
                │                                            │ cloudscraper
                ▼                                            ▼   ▲
   ┌──────────────────────┐                          ┌──────────────┐
   │   BACKEND / API       │                          │  Zenmux.ai   │
   │  - limit & booster    │                          └──────────────┘
   │  - payment gateway    │        ▲ pakai akun Gmail "fuel" dari DB
   │  - model registry     │        │ (dikelola admin)
   │  - fuel account mgr ──┼────────┘
   └─────────┬─────────────┘
             │
        ┌────▼──────┐       ┌──────────────────┐      ┌─────────────────┐
        │ DATABASE  │       │  ADMIN DASHBOARD │      │ PAYMENT GATEWAY │
        │ (users,   │◄─────►│  (web RBAC)      │      │ (Midtrans/dll)  │
        │ usage,    │       │  + Fuel Accounts │      └─────────────────┘
        │ boosters, │       │  (Gmail upstream)│
        │ models,   │       └──────────────────┘
        │ fuel,txns)│
        └───────────┘
```


---

## Roadmap Bertahap (Fase)

| Fase | Fokus | Fitur | Prioritas |
|---|---|---|---|
| **Fase 1** | Fondasi | Backend + Database + Auth (Discord + HWID) | 🔴 Tinggi |
| **Fase 2** | Client | GUI App + Localhost custom field | 🔴 Tinggi |
| **Fase 3** | Kontrol Akses | Limitasi token% + durasi berjenjang | 🟠 Sedang |
| **Fase 4** | Monetisasi | Booster free + donate (satuan/daily/weekly) | 🟠 Sedang |
| **Fase 5** | Pembayaran | Integrasi API Gateway + webhook | 🟠 Sedang |
| **Fase 6** | Administrasi | Dashboard admin (semua konfigurasi) | 🟡 Normal |
| **Fase 7** | Fleksibilitas | Model registry dinamis (tambah model via admin) | 🟡 Normal |

### Checklist Pengembangan

- [ ] **Fase 1** — Setup backend (API), database, auth Discord + HWID
- [ ] **Fase 2** — GUI app (form login + verifikasi) & localhost custom field
- [ ] **Fase 3** — Sistem limitasi (token % + durasi berjenjang 1→24 jam)
- [ ] **Fase 4** — Booster: 1x free + donate (satuan/daily/weekly)
- [ ] **Fase 5** — Integrasi payment gateway + webhook
- [ ] **Fase 6** — Dashboard admin (config limit, booster, user, transaksi)
- [ ] **Fase 7** — Model registry dinamis (admin tambah model)

---

## Pertimbangan Keamanan & Legal

> Penting untuk diperhatikan sebelum menjadikan ini produk berbayar.

- 🔐 **Kredensial:** Enkripsi password & token; jangan simpan plaintext.
- 🔐 **HWID:** Hash sebelum simpan; batasi perangkat per user.
- 🔐 **Endpoint:** Tambahkan autentikasi/rate limiting pada `/v1/*` (saat ini terbuka).
- 🔐 **Webhook pembayaran:** Verifikasi signature wajib.
- 🔐 **Admin:** RBAC + 2FA untuk akses dashboard.
- ⚖️ **Legal/ToS:** Mekanisme **auto-delete akun untuk renew quota** berpotensi melanggar Terms of Service Zenmux/Google. **Monetisasi** layanan yang melanggar ToS pihak ketiga berisiko hukum tinggi — perlu konsultasi & pertimbangan ulang model bisnis.
- ⚖️ **Data user:** Patuhi regulasi data pribadi (mis. UU PDP) untuk penyimpanan email/HWID/transaksi.

---

*Dokumen ini bersifat hidup (living document) — perbarui seiring perkembangan implementasi tiap fase.*

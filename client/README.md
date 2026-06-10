# LLMora — Client (Aplikasi Desktop)

Aplikasi desktop (Flet) untuk user: aktivasi lisensi, login Google, lalu
menjalankan **proxy lokal** yang dipakai di Cline/Roo Code/OpenCode.

```
client/
├─ app.py                  # UI desktop
├─ proxy.py -> ../shared/proxy.py  # symlink (sumber tunggal di shared/)
├─ client_config.py -> ../shared/client_config.py  # symlink
├─ config.json.example     # template alamat server (opsional)
├─ requirements-client.txt
└─ profile.json            # state login (dibuat otomatis, jangan dibagikan)
```

## 1. Persiapan
```bash
cd client
pip install -r requirements-client.txt
python -m playwright install chromium      # sekali saja (unduh browser)
```

## 2. Arahkan ke SERVER
Alamat server dibaca berlapis: **env `LLMORA_SERVER_URL` > `config.json` > default bake-in**.

- **Lokal (server di mesin yang sama):** default sudah `http://127.0.0.1:8080` — tidak perlu apa-apa.
- **Arahkan manual** (mis. ke VPS nanti):
  ```bash
  cp config.json.example config.json     # lalu isi "server_url": "https://api.domainmu.com"
  ```
  atau set env:
  ```bash
  export LLMORA_SERVER_URL=https://api.domainmu.com
  ```

## 3. Jalankan
```bash
cd client
python app.py
```

## 4. Alur pemakaian
1. **Aktivasi** — masukkan **Username Telegram** + **License Key** (didapat dari bot Telegram).
2. **Onboarding** — login akun Google (jendela Chrome terbuka, login sekali).
3. **Home** — klik **Connect**, lalu **salin API Key + Base URL** ke AI client (Cline/Roo).
   - Di Cline: set Base URL = nilai dari kartu API Key, Authorization Bearer = API Key.

## 5. Catatan
- Lisensi & batas pemakaian (max request, durasi, booster) **dikontrol oleh server** —
  proxy lokal minta izin ke server tiap request.
- `profile.json` menyimpan login terakhir di mesin user (jangan didistribusikan).
- Butuh `proxy.py` & `client_config.py` (sudah ada di folder ini) — jangan dihapus.

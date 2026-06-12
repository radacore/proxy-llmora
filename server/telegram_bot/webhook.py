import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from config import config
from sqlalchemy import create_engine, text

logger = logging.getLogger("llmora-bot.webhook")

app = FastAPI(title="LLMora Payment Webhook")

_sync_engine = create_engine(config.DATABASE_URL_SYNC)


def _activate_package_order_sync(conn, transaction_id: int) -> bool:
    """Aktifkan PackageOrder pending untuk transaksi (versi sync SQL, idempotent).

    Return True kalau ada order yang diaktifkan; False kalau transaksi ini
    bukan paket donate (caller fallback ke booster lama).
    """
    row = conn.execute(
        text(
            "SELECT id, tier, duration_hours, is_upgrade, promo_id, user_id, status "
            "FROM package_orders WHERE transaction_id=:tid"
        ),
        {"tid": transaction_id},
    ).fetchone()
    if not row:
        return False
    oid, tier, dur_hours, is_upgrade, promo_id, user_id, status = row
    if status == "active":
        return True

    conn.execute(
        text(
            "UPDATE package_orders SET status='active', active_at=now(), "
            "expires_at=now() + (:dur_hours * interval '1 hour') WHERE id=:id"
        ),
        {"dur_hours": float(dur_hours), "id": oid},
    )
    if is_upgrade:
        conn.execute(
            text(
                "UPDATE package_orders SET status='upgraded', expires_at=now() "
                "WHERE user_id=:uid AND tier='basic' AND status='active'"
            ),
            {"uid": user_id},
        )
    if promo_id:
        conn.execute(
            text("UPDATE promos SET used_count=used_count+1 WHERE id=:pid"),
            {"pid": promo_id},
        )
    return True


def _update_txn(order_id: str, status: str, paid_at: str) -> bool:
    """Update transaction status synchronously - called from webhook context."""
    try:
        with _sync_engine.begin() as conn:
            # Cari transaksi berdasarkan order_id di gateway_ref (JSON)
            rows = conn.execute(
                text(
                    "SELECT id, user_id, package_name, status FROM transactions "
                    "WHERE gateway_ref LIKE :pattern"
                ),
                {"pattern": f'%"order_id": "{order_id}"%'},
            ).fetchall()

            if not rows:
                logger.warning("Webhook: no transaction found for order_id=%s", order_id)
                return False

            txn = rows[0]
            txn_id, user_id, package_name, current_status = txn

            if current_status in ("paid", "success"):
                logger.info("Webhook: txn %s already %s, skipping", txn_id, current_status)
                return True

            if status.upper() in ("PAID", "SUCCESS"):
                conn.execute(
                    text(
                        "UPDATE transactions SET status='paid', paid_at=:paid_at "
                        "WHERE id=:id"
                    ),
                    {"paid_at": paid_at, "id": txn_id},
                )

                if not _activate_package_order_sync(conn, txn_id):
                    conn.execute(
                        text(
                            "INSERT INTO boosters (user_id, booster_type, status, created_at) "
                            "VALUES (:uid, :btype, 'active', now())"
                        ),
                        {"uid": user_id, "btype": f"paid_{package_name}"},
                    )

                logger.info(
                    "Webhook: payment confirmed for txn=%s user=%s package=%s",
                    txn_id, user_id, package_name,
                )
                return True

            return False
    except Exception as e:
        logger.error("Webhook DB error: %s", e)
        return False


async def _confirm_paid_with_gateway(order_id: str) -> bool:
    """Konfirmasi status SUKSES/PAID langsung ke KlikQRIS (sumber kebenaran).

    Mengembalikan True hanya jika gateway sendiri melaporkan transaksi lunas.
    Dengan begitu webhook tidak bisa dipalsukan: payload eksternal hanya jadi
    pemicu, keputusan akhir berasal dari query balik ke gateway.
    """
    try:
        from services import _klikqris_status
        result = await _klikqris_status(order_id)
    except Exception as e:
        logger.error("Gateway confirm error untuk order=%s: %s", order_id, e)
        return False
    if not result.get("success"):
        return False
    gw_status = (result.get("data", {}).get("status", "") or "").upper()
    return gw_status in ("PAID", "SUCCESS")


@app.post("/webhook/payment")
async def webhook_payment(req: Request):
    raw = await req.body()
    try:
        payload = await req.json()
    except Exception:
        logger.warning("Webhook: invalid JSON: %s", raw[:200])
        return {"status": "error", "message": "invalid JSON"}

    order_id = payload.get("order_id", "")
    paid_at = payload.get("payment_date", "")
    signature = payload.get("signature", "")

    logger.info("Webhook received: order=%s", order_id)

    if not order_id:
        return {"status": "error", "message": "missing order_id"}

    # Lapis 1: HMAC wajib (fail-closed). Signature dihitung atas payload
    # TANPA field signature (canonical JSON, sorted keys) — bukan raw body,
    # karena raw body memuat field signature itu sendiri.
    if not config.KLIKQRIS_WEBHOOK_SECRET:
        logger.error("Webhook: KLIKQRIS_WEBHOOK_SECRET belum diset; request ditolak.")
        return {"status": "error", "message": "webhook secret not configured"}
    unsigned_payload = {k: v for k, v in payload.items() if k != "signature"}
    canonical = json.dumps(unsigned_payload, sort_keys=True, separators=(",", ":"))
    expected = hmac.new(
        config.KLIKQRIS_WEBHOOK_SECRET.encode(),
        canonical.encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature or ""):
        logger.warning("Webhook: HMAC signature invalid for order=%s", order_id)
        return {"status": "error", "message": "invalid signature"}

    # Lapis 2 (utama): JANGAN percaya status dari payload. Konfirmasi langsung
    # ke gateway via status API. Ini menutup celah pemalsuan webhook karena
    # penyerang tidak bisa membuat gateway melaporkan transaksi sebagai lunas.
    confirmed = await _confirm_paid_with_gateway(order_id)
    if not confirmed:
        logger.warning("Webhook: gateway TIDAK konfirmasi lunas untuk order=%s", order_id)
        return {"status": "ignored", "message": "not confirmed by gateway"}

    success = _update_txn(order_id, "PAID", paid_at)

    if success:
        return {"status": "ok", "message": "processed"}
    return {"status": "error", "message": "not processed"}


@app.get("/health")
async def health():
    return {"status": "ok"}


# ══════════════════════════════════════════════════════════════════
#  ACTIVATION ENDPOINT — dipanggil oleh desktop app (app.py)
# ══════════════════════════════════════════════════════════════════

def _get_sync_conn():
    """Return sync SQLAlchemy engine for activation endpoint."""
    return _sync_engine


@app.post("/api/activate")
async def api_activate(req: Request):
    """
    Aktivasi lisensi dari desktop app.

    Body: { "license_key": "...", "hwid": "..." }

    Alur:
      1. Validasi license_key ada & aktif di DB
      2. Cek jumlah device terdaftar (max 2)
      3. Register device baru atau update last_seen
      4. Generate API key untuk user jika belum punya
      5. Return { success, api_key, base_url, message }
    """
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}

    license_key = (body.get("license_key") or "").strip()
    hwid = (body.get("hwid") or "").strip()
    telegram_username = (body.get("telegram_username") or "").strip().lstrip("@")

    if not license_key:
        return {"success": False, "message": "license_key wajib diisi"}
    if not hwid:
        return {"success": False, "message": "hwid wajib diisi"}
    if not telegram_username:
        return {"success": False, "message": "username Telegram wajib diisi"}

    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}

    try:
        with engine.begin() as conn:
            # Cari user berdasarkan license_key
            row = conn.execute(
                text(
                    "SELECT id, telegram_id, license_is_active, api_key, telegram_username "
                    "FROM users WHERE license_key = :lk"
                ),
                {"lk": license_key},
            ).fetchone()

            if not row:
                return {"success": False, "message": "License Key tidak ditemukan"}

            user_id, telegram_id, is_active, api_key, owner_username = row

            if not is_active:
                return {"success": False, "message": "License Key tidak aktif"}

            # Validasi username Telegram cocok dengan pemilik lisensi.
            owner_norm = (owner_username or "").strip().lstrip("@").lower()
            input_norm = telegram_username.lower()
            if not owner_norm:
                return {
                    "success": False,
                    "message": "Akun pemilik lisensi belum punya username Telegram. "
                               "Set username di Telegram lalu /login ulang di bot.",
                }
            if owner_norm != input_norm:
                return {
                    "success": False,
                    "message": "Username Telegram tidak cocok dengan pemilik lisensi ini.",
                }

            # Hash HWID
            hwid_hash = hashlib.sha256(hwid.encode()).hexdigest()

            # Cek device sudah terdaftar?
            existing = conn.execute(
                text(
                    "SELECT id FROM devices WHERE user_id = :uid AND hwid_hash = :hh"
                ),
                {"uid": user_id, "hh": hwid_hash},
            ).fetchone()

            if existing:
                conn.execute(
                    text(
                        "UPDATE devices SET last_seen = now() WHERE id = :id"
                    ),
                    {"id": existing[0]},
                )
            else:
                # Cek jumlah device
                dev_count = conn.execute(
                    text("SELECT COUNT(*) FROM devices WHERE user_id = :uid"),
                    {"uid": user_id},
                ).scalar() or 0

                if dev_count >= config.MAX_DEVICES_PER_USER:
                    return {
                        "success": False,
                        "message": f"Maksimal {config.MAX_DEVICES_PER_USER} device. "
                                   f"Reset device di Telegram bot (/devices) atau hubungi admin.",
                    }
                conn.execute(
                    text(
                        "INSERT INTO devices (user_id, hwid_hash, created_at, last_seen) "
                        "VALUES (:uid, :hh, now(), now())"
                    ),
                    {"uid": user_id, "hh": hwid_hash},
                )

            # Generate API key jika belum punya
            if not api_key:
                import secrets
                new_key = "llmora_" + secrets.token_urlsafe(32)
                conn.execute(
                    text("UPDATE users SET api_key = :ak WHERE id = :uid"),
                    {"ak": new_key, "uid": user_id},
                )
                api_key = new_key

            return {
                "success": True,
                "api_key": api_key,
                "base_url": config.PROXY_PUBLIC_URL,
                "message": "Aktivasi berhasil",
            }

    except Exception as e:
        logger.error("Activation error: %s", e)
        return {"success": False, "message": f"System error: {e}"}


# ══════════════════════════════════════════════════════════════════
#  ADMIN AUTH — email/password login + session tokens
# ══════════════════════════════════════════════════════════════════

_ADMIN_SESSION_TTL = 12 * 3600
_LOGIN_RATE_WINDOW = 300
_LOGIN_RATE_MAX_FAILURES = 5
_LOGIN_LOCKOUT_SECONDS = 900
_admin_sessions: dict[str, float] = {}
_session_email: dict[str, str] = {}
_login_attempts: dict[str, list[float]] = {}
_login_lockout: dict[str, float] = {}


def _login_rate_ok(ip: str) -> tuple[bool, str]:
    now = time.time()
    lockout_until = _login_lockout.get(ip)
    if lockout_until is not None:
        if now < lockout_until:
            remaining = int(lockout_until - now)
            return False, f"Terlalu banyak percobaan. Coba lagi nanti ({remaining} detik)."
        _login_lockout.pop(ip, None)

    cutoff = now - _LOGIN_RATE_WINDOW
    attempts = [ts for ts in _login_attempts.get(ip, []) if ts > cutoff]
    if attempts:
        _login_attempts[ip] = attempts
    else:
        _login_attempts.pop(ip, None)

    if len(attempts) >= _LOGIN_RATE_MAX_FAILURES:
        lockout_until = now + _LOGIN_LOCKOUT_SECONDS
        _login_lockout[ip] = lockout_until
        return False, f"Terlalu banyak percobaan. Coba lagi nanti ({_LOGIN_LOCKOUT_SECONDS} detik)."

    return True, ""


def _record_login_failure(ip: str) -> None:
    now = time.time()
    cutoff = now - _LOGIN_RATE_WINDOW
    attempts = [ts for ts in _login_attempts.get(ip, []) if ts > cutoff]
    attempts.append(now)
    _login_attempts[ip] = attempts


def _reset_login_rate(ip: str) -> None:
    _login_attempts.pop(ip, None)
    _login_lockout.pop(ip, None)


def _admin_login_ip(req: Request) -> str:
    forwarded_for = req.headers.get("X-Forwarded-For", "")
    if forwarded_for:
        return forwarded_for.split(",", 1)[0].strip() or "unknown"
    return req.client.host if req.client else "unknown"


def _hash_password(password: str) -> str:
    """Hash password dengan scrypt + salt acak. Format: scrypt$<salt_hex>$<hash_hex>."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    """Verifikasi password. Mendukung hash scrypt baru & SHA-256 lama (legacy)."""
    if stored.startswith("scrypt$"):
        try:
            _, salt_hex, hash_hex = stored.split("$", 2)
            salt = bytes.fromhex(salt_hex)
            dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
            return hmac.compare_digest(dk.hex(), hash_hex)
        except Exception:
            return False
    legacy = hashlib.sha256(password.encode()).hexdigest()
    return hmac.compare_digest(legacy, stored)


def _is_legacy_hash(stored: str) -> bool:
    return not stored.startswith("scrypt$")


def _new_admin_session(email: str) -> str:
    token = secrets.token_hex(32)
    _admin_sessions[token] = time.time() + _ADMIN_SESSION_TTL
    _session_email[token] = email
    return token


def _admin_session_valid(token: str) -> bool:
    expiry = _admin_sessions.get(token)
    if expiry is None:
        return False
    if time.time() > expiry:
        _admin_sessions.pop(token, None)
        _session_email.pop(token, None)
        return False
    return True


def _ensure_admin_seed() -> None:
    if not config.ADMIN_EMAIL or not config.ADMIN_PASSWORD:
        logger.error(
            "ADMIN_EMAIL/ADMIN_PASSWORD belum diset di .env; "
            "seed admin dilewati (fail-closed)."
        )
        return
    engine = _get_sync_conn()
    if not engine:
        return
    with engine.begin() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM admin_users")).scalar_one()
        if count:
            return
        conn.execute(
            text(
                "INSERT INTO admin_users (email, password_hash, is_active, created_at) "
                "VALUES (:email, :password_hash, true, now())"
            ),
            {
                "email": config.ADMIN_EMAIL,
                "password_hash": _hash_password(config.ADMIN_PASSWORD),
            },
        )


def _get_admin_by_email(email: str) -> dict | None:
    engine = _get_sync_conn()
    if not engine:
        return None
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, email, password_hash, is_active "
                "FROM admin_users WHERE email=:email AND is_active=true"
            ),
            {"email": email},
        ).fetchone()
    if not row:
        return None
    return dict(row._mapping)


def _update_admin_password(email: str, new_hash: str) -> None:
    engine = _get_sync_conn()
    if not engine:
        return
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE admin_users SET password_hash=:password_hash WHERE email=:email"),
            {"password_hash": new_hash, "email": email},
        )


# ══════════════════════════════════════════════════════════════════
#  ADMIN ENDPOINTS
# ══════════════════════════════════════════════════════════════════

def _check_admin(req: Request) -> Optional[int]:
    """Validasi admin via API key atau session token. Return user_id jika valid."""
    # Cek session token dulu (X-Admin-Token)
    token = req.headers.get("X-Admin-Token", "")
    if token and _admin_session_valid(token):
        return 1

    # Fallback ke API key (Authorization: Bearer ...)
    auth = req.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        api_key = auth[7:]
        try:
            engine = _get_sync_conn()
            if not engine:
                return None
            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT u.id, u.telegram_id FROM users u "
                        "WHERE u.api_key = :ak AND u.is_banned = 0"
                    ),
                    {"ak": api_key},
                ).fetchone()
                if row:
                    uid, tg_id = row
                    if tg_id in config.ADMIN_IDS:
                        return uid
        except Exception as e:
            logger.error("_check_admin error: %s", e)
    return None


@app.post("/api/admin/login")
async def admin_login(req: Request):
    """Login admin dengan email & password. Return session token."""
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    email = (body.get("email") or "").strip()
    password = (body.get("password") or "").strip()
    if not email or not password:
        return {"success": False, "message": "Email dan password wajib diisi"}
    ip = _admin_login_ip(req)
    rate_ok, rate_message = _login_rate_ok(ip)
    if not rate_ok:
        return {"success": False, "message": rate_message}
    _ensure_admin_seed()
    admin = _get_admin_by_email(email)
    if admin is None:
        _record_login_failure(ip)
        return {"success": False, "message": "Email atau password salah"}
    if not _verify_password(password, admin["password_hash"]):
        _record_login_failure(ip)
        return {"success": False, "message": "Email atau password salah"}
    _reset_login_rate(ip)
    # Auto-upgrade hash legacy (SHA-256) ke scrypt saat login sukses.
    if _is_legacy_hash(admin["password_hash"]):
        _update_admin_password(email, _hash_password(password))
    token = _new_admin_session(email)
    return {"success": True, "token": token, "email": email}


@app.post("/api/admin/change-password")
async def admin_change_password(req: Request):
    """Ganti password admin. Body: { current_password, new_password }"""
    admin_id = _check_admin(req)
    if not admin_id:
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    current = (body.get("current_password") or "").strip()
    new_pwd = (body.get("new_password") or "").strip()
    if not current or not new_pwd:
        return {"success": False, "message": "Current dan new password wajib diisi"}
    if len(new_pwd) < 6:
        return {"success": False, "message": "Password baru minimal 6 karakter"}
    token = req.headers.get("X-Admin-Token", "")
    email = _session_email.get(token)
    if not email:
        return {"success": False, "message": "Unauthorized"}
    admin = _get_admin_by_email(email)
    if admin is None:
        return {"success": False, "message": "Unauthorized"}
    if not _verify_password(current, admin["password_hash"]):
        return {"success": False, "message": "Password saat ini salah"}
    _update_admin_password(email, _hash_password(new_pwd))
    return {"success": True, "message": "Password berhasil diubah"}


@app.get("/api/admin/users")
async def admin_users(req: Request):
    """Daftar semua user (admin only)."""
    admin_id = _check_admin(req)
    if not admin_id:
        return {"success": False, "message": "Unauthorized"}

    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}

    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT u.id, u.telegram_id, u.telegram_username, "
                    "u.api_key, u.license_key, u.license_is_active, "
                    "u.is_banned, u.is_admin, u.created_at, u.last_login, "
                    "u.rate_limit_per_minute, "
                    "(SELECT COUNT(*) FROM devices d WHERE d.user_id=u.id) AS device_count, "
                    "(SELECT COUNT(*) FROM boosters b WHERE b.user_id=u.id AND b.status='active' "
                    "  AND (b.expires_at IS NULL OR b.expires_at>now())) AS booster_active, "
                    "(SELECT COALESCE(SUM(s.total_tokens),0) FROM usage_sessions s WHERE s.user_id=u.id) AS total_tokens, "
                    "(SELECT s.duration_limit_seconds FROM usage_sessions s WHERE s.user_id=u.id AND s.is_active=true ORDER BY s.id DESC LIMIT 1) AS sess_dur, "
                    "(SELECT CAST(EXTRACT(EPOCH FROM (now() - s.started_at)) AS INTEGER) FROM usage_sessions s WHERE s.user_id=u.id AND s.is_active=true ORDER BY s.id DESC LIMIT 1) AS sess_elapsed "
                    "FROM users u ORDER BY u.id"
                )
            ).fetchall()
        users = []
        for r in rows:
            sess_dur = r[14] or 0
            sess_elapsed = r[15] or 0
            sess_active = bool(sess_dur) and sess_elapsed < sess_dur
            users.append({
                "id": r[0],
                "telegram_id": r[1],
                "telegram_username": r[2] or "",
                "has_api_key": bool(r[3]),
                "license_key": r[4] or "",
                "license_active": bool(r[5]),
                "is_banned": bool(r[6]),
                "is_admin": bool(r[7]),
                "created_at": str(r[8]) if r[8] else "",
                "last_login": str(r[9]) if r[9] else "",
                "rate_limit": r[10] or 10,
                "device_count": r[11],
                "booster_active": r[12] or 0,
                "total_tokens": r[13] or 0,
                "session_active": sess_active,
                "session_remaining_seconds": max(0, sess_dur - sess_elapsed) if sess_active else 0,
                "session_duration_seconds": sess_dur,
            })
        return {"success": True, "users": users}
    except Exception as e:
        logger.error("admin_users error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


def _read_global_rate_limit() -> int:
    engine = _get_sync_conn()
    if not engine:
        return 10
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT value FROM site_config WHERE key='global_rate_limit'")
            ).fetchone()
            return int(row[0]) if row else 10
    except Exception:
        return 10


def _write_global_rate_limit(limit: int) -> bool:
    limit = max(1, min(9999, limit))
    engine = _get_sync_conn()
    if not engine:
        return False
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO site_config (key, value, updated_at) "
                    "VALUES ('global_rate_limit', :val, now()) "
                    "ON CONFLICT (key) DO UPDATE SET value=:val, updated_at=now()"
                ),
                {"val": str(limit)},
            )
        return True
    except Exception:
        return False


@app.get("/api/admin/global-rate-limit")
async def admin_get_global_rate(req: Request):
    admin_id = _check_admin(req)
    if not admin_id:
        return {"success": False, "message": "Unauthorized"}
    return {"success": True, "limit": _read_global_rate_limit()}


@app.post("/api/admin/global-rate-limit")
async def admin_set_global_rate(req: Request):
    admin_id = _check_admin(req)
    if not admin_id:
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    new_limit = body.get("limit")
    if not isinstance(new_limit, int) or new_limit < 1:
        return {"success": False, "message": "limit (int >= 1) wajib"}
    ok = _write_global_rate_limit(new_limit)
    if ok:
        return {"success": True, "message": f"Global rate limit -> {new_limit}/menit", "limit": new_limit}
    return {"success": False, "message": "Gagal menyimpan"}


@app.get("/api/admin/dashboard")
async def admin_dashboard(req: Request):
    """Dashboard data: stats, proxy status, recent activity, top users, global rate limit."""
    admin_id = _check_admin(req)
    if not admin_id:
        return {"success": False, "message": "Unauthorized"}

    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}

    try:
        with engine.connect() as conn:
            total_users = conn.execute(text("SELECT COUNT(*) FROM users")).scalar() or 0
            active_licenses = conn.execute(
                text("SELECT COUNT(*) FROM users WHERE license_is_active = true")
            ).scalar() or 0
            total_devices = conn.execute(
                text("SELECT COUNT(*) FROM devices")
            ).scalar() or 0
            active_sessions = conn.execute(
                text("SELECT COUNT(*) FROM usage_sessions WHERE is_active = true")
            ).scalar() or 0
            minutes_total = conn.execute(
                text("SELECT COALESCE(SUM(EXTRACT(EPOCH FROM (now() - started_at)) / 60), 0) "
                     "FROM usage_sessions WHERE is_active = true")
            ).scalar() or 0

            recent = conn.execute(
                text("SELECT s.id, s.user_id, u.telegram_username, "
                     "s.started_at, s.total_tokens, s.is_active "
                     "FROM usage_sessions s LEFT JOIN users u ON u.id = s.user_id "
                     "ORDER BY s.id DESC LIMIT 5")
            ).fetchall()

            top_users = conn.execute(
                text("SELECT s.user_id, u.telegram_username, "
                     "COUNT(*) as session_count, "
                     "COALESCE(SUM(s.total_tokens),0) as total_tokens, "
                     "COALESCE(SUM(s.prompt_tokens),0) as total_prompt, "
                     "COALESCE(SUM(s.completion_tokens),0) as total_completion "
                     "FROM usage_sessions s LEFT JOIN users u ON u.id = s.user_id "
                     "GROUP BY s.user_id, u.telegram_username ORDER BY total_tokens DESC LIMIT 5")
            ).fetchall()

        proxy_info = {"status": "offline", "has_cookies": False, "total_accounts": 0}
        try:
            import httpx
            _proxy_health = f"http://{config.PROXY_DEFAULT_HOST}:{config.PROXY_DEFAULT_PORT}/health"
            async with httpx.AsyncClient(timeout=3) as _hc:
                resp = await _hc.get(_proxy_health)
            if resp.status_code == 200:
                proxy_info = resp.json()
                proxy_info["status"] = "ok"
        except Exception:
            pass

        recent_list = []
        for r in recent:
            recent_list.append({
                "id": r[0], "user_id": r[1], "username": r[2] or "",
                "started_at": str(r[3]) if r[3] else "",
                "tokens": r[4] or 0, "active": bool(r[5]),
            })

        top_list = []
        for r in top_users:
            top_list.append({
                "user_id": r[0], "username": r[1] or "",
                "sessions": r[2], "total_tokens": r[3],
                "prompt_tokens": r[4], "completion_tokens": r[5],
            })

        global_rate_limit = _read_global_rate_limit()

        return {
            "success": True,
            "stats": {
                "total_users": total_users,
                "active_licenses": active_licenses,
                "total_devices": total_devices,
                "active_sessions": active_sessions,
                "minutes_used": round(minutes_total, 1),
            },
            "proxy_health": proxy_info,
            "recent_activity": recent_list,
            "top_users": top_list,
            "global_rate_limit": global_rate_limit,
        }
    except Exception as e:
        logger.error("admin_dashboard error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/stats")
async def admin_stats(req: Request):
    """Statistik penggunaan (admin only)."""
    admin_id = _check_admin(req)
    if not admin_id:
        return {"success": False, "message": "Unauthorized"}

    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}

    try:
        with engine.connect() as conn:
            total_users = conn.execute(text("SELECT COUNT(*) FROM users")).scalar() or 0
            active_licenses = conn.execute(
                text("SELECT COUNT(*) FROM users WHERE license_is_active = true")
            ).scalar() or 0
            total_devices = conn.execute(
                text("SELECT COUNT(*) FROM devices")
            ).scalar() or 0
            active_sessions = conn.execute(
                text("SELECT COUNT(*) FROM usage_sessions WHERE is_active = true")
            ).scalar() or 0

            # Total usage session active minutes
            active_minutes = conn.execute(
                text(
                    "SELECT COALESCE(SUM("
                    "  CASE WHEN ended_at IS NOT NULL "
                    "    THEN EXTRACT(EPOCH FROM (ended_at - started_at)) / 60 "
                    "    ELSE EXTRACT(EPOCH FROM (now() - started_at)) / 60 "
                    "  END"
                    "), 0) FROM usage_sessions"
                )
            ).scalar() or 0

        return {
            "success": True,
            "stats": {
                "total_users": total_users,
                "active_licenses": active_licenses,
                "total_devices": total_devices,
                "active_sessions": active_sessions,
                "total_minutes_used": round(active_minutes, 1),
            },
        }
    except Exception as e:
        logger.error("admin_stats error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/proxy/status")
async def admin_proxy_status(req: Request):
    admin_id = _check_admin(req)
    if not admin_id:
        return {"success": False, "message": "Unauthorized"}
    from services import get_proxy_status
    return {"success": True, **get_proxy_status()}


@app.post("/api/admin/proxy/start")
async def admin_proxy_start(req: Request):
    admin_id = _check_admin(req)
    if not admin_id:
        return {"success": False, "message": "Unauthorized"}
    from services import start_proxy
    result = await start_proxy(config.PROXY_DEFAULT_HOST, config.PROXY_DEFAULT_PORT)
    return result


@app.post("/api/admin/proxy/stop")
async def admin_proxy_stop(req: Request):
    admin_id = _check_admin(req)
    if not admin_id:
        return {"success": False, "message": "Unauthorized"}
    from services import stop_proxy
    result = await stop_proxy()
    return result


@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    return _ADMIN_HTML


_ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>LLMora Admin</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{
  --color-cream:#fff7ed;
  --color-sky:#e0f7ff;
  --color-lilac:#f3e8ff;
  --color-surface:#ffffff;
  --color-surface-soft:#fffaf3;
  --color-text:#223049;
  --color-muted:#68758e;
  --color-line:#e7edf6;
  --color-primary:#0f9f8e;
  --color-primary-2:#2563eb;
  --color-accent:#ff7a59;
  --color-sun:#fbbf24;
  --color-success:#10b981;
  --color-danger:#e11d48;
  --color-violet:#8b5cf6;
  --shadow-soft:0 18px 55px rgba(37,99,235,.14);
  --shadow-card:0 14px 36px rgba(34,48,73,.1);
  --radius-sm:10px;
  --radius-md:16px;
  --radius-lg:24px;
  --space-1:4px;
  --space-2:8px;
  --space-3:12px;
  --space-4:16px;
  --space-5:20px;
  --space-6:24px;
  --space-8:32px;
}
*{margin:0;padding:0;box-sizing:border-box}
html{min-height:100%;background:var(--color-cream)}
body{min-height:100vh;color:var(--color-text);font-family:'Plus Jakarta Sans',-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:radial-gradient(circle at 12% 8%,rgba(255,122,89,.28),transparent 28%),radial-gradient(circle at 90% 5%,rgba(37,99,235,.22),transparent 30%),radial-gradient(circle at 78% 84%,rgba(15,159,142,.18),transparent 32%),linear-gradient(135deg,var(--color-cream) 0%,var(--color-sky) 55%,var(--color-lilac) 100%);overflow-x:hidden}
body:before{content:'';position:fixed;inset:0;pointer-events:none;background-image:linear-gradient(rgba(255,255,255,.38) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.38) 1px,transparent 1px);background-size:36px 36px;mask-image:linear-gradient(to bottom,rgba(0,0,0,.8),rgba(0,0,0,.14));z-index:-1}
.hidden{display:none!important}
#app{position:relative;min-height:100vh}
#login-screen{display:flex;align-items:center;justify-content:center;min-height:100vh;padding:var(--space-6)}
.login-card{position:relative;width:390px;max-width:100%;padding:var(--space-8);text-align:center;overflow:hidden}
.login-card:before{content:'';position:absolute;inset:0;background:linear-gradient(135deg,rgba(255,122,89,.16),rgba(37,99,235,.1),rgba(15,159,142,.12));border-radius:inherit;pointer-events:none}
.login-card>*{position:relative}
.brand-mark{width:64px;height:64px;margin:0 auto var(--space-4);display:grid;place-items:center;border-radius:22px;background:linear-gradient(135deg,var(--color-accent),var(--color-sun) 45%,var(--color-primary));color:#fff;font-size:30px;box-shadow:0 18px 34px rgba(255,122,89,.28)}
.login-card h2{font-size:28px;line-height:1.1;letter-spacing:-.04em;margin-bottom:var(--space-2);font-weight:800}
.login-copy{color:var(--color-muted);font-size:13px;line-height:1.6;margin-bottom:var(--space-5)}
.card{background:rgba(255,255,255,.84);border:1px solid rgba(255,255,255,.76);border-radius:var(--radius-lg);padding:var(--space-5);margin-bottom:var(--space-4);box-shadow:var(--shadow-card);backdrop-filter:blur(18px)}
.card h3{font-size:13px;color:var(--color-muted);margin-bottom:var(--space-3);font-weight:800;text-transform:uppercase;letter-spacing:.08em}
input,select{width:auto;background:rgba(255,255,255,.92);border:1px solid var(--color-line);color:var(--color-text);padding:10px 13px;border-radius:var(--radius-sm);font-size:13px;font-family:inherit;outline:none;box-shadow:inset 0 1px 0 rgba(255,255,255,.9);transition:border-color .18s ease,box-shadow .18s ease,transform .18s ease}
input:focus,select:focus{border-color:var(--color-primary);box-shadow:0 0 0 4px rgba(15,159,142,.14);transform:translateY(-1px)}
input[type=number]{width:64px;text-align:center;margin-right:var(--space-2)}
.login-card input{width:100%;margin-bottom:var(--space-3)}
.btn,.btn-s,.mini{font-family:inherit;transition:transform .18s ease,box-shadow .18s ease,filter .18s ease,background .18s ease}
.btn{background:linear-gradient(135deg,var(--color-primary),var(--color-primary-2));color:#fff;border:none;padding:11px 22px;border-radius:var(--radius-sm);cursor:pointer;font-size:13px;font-weight:800;box-shadow:0 14px 28px rgba(15,159,142,.24)}
.btn:hover,.btn-s:hover,.mini:hover{transform:translateY(-2px);filter:saturate(1.08)}
.btn-s{font-size:11px;padding:8px 13px;background:linear-gradient(135deg,var(--color-primary),var(--color-primary-2));color:#fff;border:none;border-radius:999px;cursor:pointer;font-weight:800;box-shadow:0 10px 22px rgba(37,99,235,.16);white-space:nowrap}
.btn-red{background:linear-gradient(135deg,var(--color-danger),#fb7185)!important;box-shadow:0 10px 22px rgba(225,29,72,.18)}
.nav{position:sticky;top:0;z-index:10;display:flex;align-items:center;gap:var(--space-3);background:rgba(255,255,255,.78);border-bottom:1px solid rgba(255,255,255,.72);padding:var(--space-4) var(--space-6);flex-wrap:wrap;backdrop-filter:blur(18px);box-shadow:0 10px 34px rgba(34,48,73,.08)}
.nav-brand{display:flex;align-items:center;gap:var(--space-2);font-weight:800;font-size:15px;margin-right:var(--space-3);letter-spacing:-.02em}
.nav-brand span{width:32px;height:32px;display:grid;place-items:center;border-radius:12px;background:linear-gradient(135deg,var(--color-accent),var(--color-sun));color:#fff;box-shadow:0 10px 24px rgba(255,122,89,.2)}
.nav-btn{background:rgba(255,255,255,.6);color:var(--color-muted);border:1px solid transparent;padding:8px 13px;border-radius:999px;cursor:pointer;font-size:12px;font-weight:800}
.nav-btn:hover{color:var(--color-text);border-color:rgba(37,99,235,.18);background:rgba(255,255,255,.9)}
.nav-btn.active{background:linear-gradient(135deg,var(--color-text),var(--color-primary-2));color:#fff;box-shadow:0 12px 24px rgba(34,48,73,.18)}
.nav-right{margin-left:auto;display:flex;gap:var(--space-2);align-items:center;font-size:11px;color:var(--color-muted);flex-wrap:wrap}
.shell{padding:var(--space-6);max-width:1180px;margin:0 auto}
.panel-heading{display:flex;justify-content:space-between;align-items:center;margin-bottom:var(--space-4);gap:var(--space-3)}
.panel-title{font-size:20px;font-weight:800;letter-spacing:-.03em}
.panel-kicker{font-size:11px;color:var(--color-muted);font-weight:800;text-transform:uppercase;letter-spacing:.1em}
.grid-2{display:grid;grid-template-columns:1fr 1fr;gap:var(--space-4)}
.stat-grid{display:grid;grid-template-columns:repeat(5,minmax(140px,1fr));gap:var(--space-4);margin-bottom:var(--space-4)}
.stat-card{position:relative;overflow:hidden;background:linear-gradient(145deg,rgba(255,255,255,.92),rgba(255,250,243,.78));border:1px solid rgba(255,255,255,.78);border-radius:var(--radius-lg);padding:var(--space-5);min-width:120px;box-shadow:var(--shadow-card)}
.stat-card:before{content:'';position:absolute;width:92px;height:92px;border-radius:999px;right:-28px;top:-26px;background:linear-gradient(135deg,rgba(255,122,89,.34),rgba(251,191,36,.24))}
.stat-card:nth-child(2):before{background:linear-gradient(135deg,rgba(16,185,129,.32),rgba(45,212,191,.24))}
.stat-card:nth-child(3):before{background:linear-gradient(135deg,rgba(37,99,235,.32),rgba(125,211,252,.24))}
.stat-card:nth-child(4):before{background:linear-gradient(135deg,rgba(139,92,246,.32),rgba(216,180,254,.24))}
.stat-card:nth-child(5):before{background:linear-gradient(135deg,rgba(225,29,72,.26),rgba(251,113,133,.2))}
.stat-card .val{position:relative;font-size:30px;font-weight:800;line-height:1;color:var(--color-text);letter-spacing:-.05em}
.stat-card .label{position:relative;font-size:10px;color:var(--color-muted);margin-top:var(--space-2);font-weight:800;text-transform:uppercase;letter-spacing:.08em}
.c-green{color:var(--color-success)!important}.c-red{color:var(--color-danger)!important}.c-blue{color:var(--color-primary-2)!important}
table{width:100%;border-collapse:separate;border-spacing:0;font-size:12px;background:rgba(255,255,255,.78);border:1px solid var(--color-line);border-radius:var(--radius-md);overflow:hidden}
th{text-align:left;padding:11px 12px;color:var(--color-muted);font-weight:800;border-bottom:1px solid var(--color-line);white-space:nowrap;background:linear-gradient(180deg,#fff,#f8fbff);text-transform:uppercase;letter-spacing:.05em;font-size:10px}
td{padding:11px 12px;border-bottom:1px solid #eef3fa;color:var(--color-text);vertical-align:middle}
tbody tr:last-child td{border-bottom:none}
tr:hover td{background:#fff6e8}
.status-dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;box-shadow:0 0 0 4px rgba(104,117,142,.1)}
.s-active{background:var(--color-success);box-shadow:0 0 0 4px rgba(16,185,129,.16)}
.s-inactive{background:#94a3b8;box-shadow:0 0 0 4px rgba(148,163,184,.16)}
.s-banned{background:var(--color-danger);box-shadow:0 0 0 4px rgba(225,29,72,.16)}
.rate-inp{width:58px;padding:7px 8px;border-radius:var(--radius-sm);border:1px solid var(--color-line);background:#fff;color:var(--color-text);font-size:11px;font-weight:700}
.mini{cursor:pointer;border:none;border-radius:999px;padding:7px 10px;margin-left:var(--space-1);font-size:10px;font-weight:800;color:#fff;box-shadow:0 8px 18px rgba(34,48,73,.12)}
.b-pri{background:linear-gradient(135deg,var(--color-primary),#2dd4bf)}
.b-pri2{background:linear-gradient(135deg,var(--color-primary-2),#7dd3fc)}
.b-ok{background:linear-gradient(135deg,var(--color-success),#34d399);color:#06281a}
.b-err{background:linear-gradient(135deg,var(--color-danger),#fb7185)}
.table-wrap{overflow-x:auto;border-radius:var(--radius-md);box-shadow:var(--shadow-card)}
.muted{color:var(--color-muted)}
.err{color:var(--color-danger);font-size:12px;margin-top:var(--space-2);display:none;font-weight:700}
.inline-form{display:flex;gap:var(--space-2);align-items:center;flex-wrap:wrap}
.form-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(13rem,1fr));gap:var(--space-3);align-items:end}
.form-grid input,.form-grid select{width:100%}
.form-grid input[type=number]{width:100%;text-align:left;margin-right:0}
.field-label{display:block;color:var(--color-muted);font-size:10px;font-weight:800;text-transform:uppercase;letter-spacing:.08em;margin-bottom:var(--space-1)}
.form-actions{display:flex;gap:var(--space-2);align-items:center;flex-wrap:wrap;margin-top:var(--space-3)}
.msg-line{font-size:12px;font-weight:800;color:var(--color-muted)}
.pill{display:inline-flex;align-items:center;gap:var(--space-1);border-radius:999px;padding:var(--space-1) var(--space-2);font-size:10px;font-weight:800;background:var(--color-surface-soft);color:var(--color-muted);border:1px solid var(--color-line);white-space:nowrap}
.ops-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(18rem,1fr));gap:var(--space-4)}
.full-input{width:100%}
.number-wide{width:100%!important;text-align:left!important;margin-right:0!important}
.nowrap{white-space:nowrap}
.password-card{max-width:430px}
.password-card input{display:block;width:100%;margin-bottom:var(--space-3)}
::-webkit-scrollbar{width:8px;height:8px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#cbd7ea;border-radius:999px}
@media(max-width:900px){.stat-grid{grid-template-columns:repeat(2,minmax(140px,1fr))}.nav-right{width:100%;margin-left:0}.shell{padding:var(--space-4)}}
@media(max-width:600px){.grid-2{grid-template-columns:1fr}.stat-grid{grid-template-columns:1fr}.panel-heading{align-items:flex-start;flex-direction:column}.nav{padding:var(--space-3)}.login-card{padding:var(--space-6)}}
@media(max-width:640px){table{font-size:11px}.mini{padding:5px 8px}.btn-s{padding:7px 11px}th,td{padding:9px 10px}}
</style>
</head>
<body>

<div id="app">
  <div id="login-screen">
    <div class="card login-card">
      <div class="brand-mark">&#128274;</div>
      <h2>LLMora Admin</h2>
      <p class="login-copy">Panel internal yang ringan, cerah, dan siap memantau operasional LLMora.</p>
      <input id="login-email" type="email" placeholder="Email" value="admin@llmora.id">
      <input id="login-pass" type="password" placeholder="Password">
      <button class="btn" onclick="doLogin()" style="width:100%">Login</button>
      <p id="login-err" class="err"></p>
    </div>
  </div>

  <div id="dashboard" class="hidden">
    <div class="nav">
      <div class="nav-brand"><span>&#128274;</span> LLMora Admin</div>
      <button class="nav-btn active" onclick="navigate('dashboard',this)">Dashboard</button>
      <button class="nav-btn" onclick="navigate('users',this)">Users</button>
      <button class="nav-btn" onclick="navigate('password',this)">Password</button>
      <button class="nav-btn" onclick="navigate('promo',this)">Promo</button>
      <button class="nav-btn" onclick="navigate('fuel',this)">Fuel</button>
      <button class="nav-btn" onclick="navigate('models',this)">Models</button>
      <button class="nav-btn" onclick="navigate('packages',this)">Paket</button>
      <button class="nav-btn" onclick="navigate('boosters',this)">Booster</button>
      <button class="nav-btn" onclick="navigate('transactions',this)">Transactions</button>
      <button class="nav-btn" onclick="navigate('active-clients',this)">Active Clients</button>
      <button class="nav-btn" onclick="navigate('tools',this)">Tools</button>
      <div class="nav-right">
        <span id="admin-email"></span>
        <button class="btn-s" onclick="refreshAll()">&#8635; Refresh</button>
        <button class="btn-s btn-red" onclick="doLogout()">Logout</button>
      </div>
    </div>

    <div class="shell">
      <div id="panel-dashboard">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Live operations</div>
            <div class="panel-title">Dashboard overview</div>
          </div>
          <span class="muted" style="font-size:12px;font-weight:700">Colorful telemetry for internal admins</span>
        </div>
        <div class="stat-grid" id="stat-cards"></div>

        <div class="grid-2">
          <div class="card">
            <h3>Proxy Status</h3>
            <div id="proxy-status" style="font-size:12px">Loading...</div>
            <div style="display:flex;gap:8px;margin-top:10px">
              <button class="btn-s" onclick="proxyAction('start')" style="background:var(--color-success)">Start</button>
              <button class="btn-s" onclick="proxyAction('stop')" style="background:var(--color-danger)">Stop</button>
              <span id="proxy-action-status" class="muted" style="font-size:11px;font-weight:700"></span>
            </div>
          </div>
          <div class="card">
            <h3>Global Rate Limit (req/min)</h3>
            <div class="inline-form">
              <input type="number" id="grl-input" min="1" max="9999" style="flex:1;max-width:120px">
              <button class="btn-s" onclick="saveGlobalRate()">Save</button>
              <span id="grl-status" class="muted" style="font-size:11px;font-weight:700"></span>
            </div>
          </div>
        </div>

        <div class="grid-2">
          <div class="card">
            <h3>Recent Activity</h3>
            <div id="recent-sessions" style="font-size:12px">Loading...</div>
          </div>
          <div class="card">
            <h3>Top Users</h3>
            <div id="top-users" style="font-size:12px">Loading...</div>
          </div>
        </div>
      </div>

      <div id="panel-users" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Account control</div>
            <div class="panel-title">Users</div>
          </div>
          <span id="user-count" class="muted" style="font-size:12px;font-weight:800"></span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr>
              <th>ID</th><th>TG</th><th>Username</th><th>Status</th><th>Dev</th><th>Booster</th><th>Sesi</th><th>Token</th><th>Rate/mnt</th><th>Aksi</th>
            </tr></thead>
            <tbody id="users-tbody"></tbody>
          </table>
        </div>
      </div>

      <div id="panel-password" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Security</div>
            <div class="panel-title">Admin password</div>
          </div>
        </div>
        <div class="card password-card">
          <h3>Change Admin Password</h3>
          <input id="cp-current" type="password" placeholder="Current password">
          <input id="cp-new" type="password" placeholder="New password (min 6 chars)">
          <input id="cp-confirm" type="password" placeholder="Confirm new password">
          <button class="btn" onclick="changePassword()" style="width:100%">Update Password</button>
          <p id="cp-msg" class="err"></p>
        </div>
      </div>

      <div id="panel-promo" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Campaign control</div>
            <div class="panel-title">Promo</div>
          </div>
          <button class="btn-s" onclick="loadPromos()">&#8635; Refresh Promo</button>
        </div>
        <div class="card">
          <h3>Tambah Promo</h3>
          <div class="form-grid">
            <label><span class="field-label">Code</span><input id="promo-code" placeholder="HEMAT20"></label>
            <label><span class="field-label">Name</span><input id="promo-name" placeholder="Promo Hemat"></label>
            <label><span class="field-label">Discount Type</span><select id="promo-discount-type"><option value="percentage">percentage</option><option value="nominal">nominal</option><option value="bonus_duration">bonus_duration</option><option value="bonus_benefit">bonus_benefit</option></select></label>
            <label><span class="field-label">Discount Value</span><input id="promo-discount-value" type="number" step="0.01" placeholder="20"></label>
            <label><span class="field-label">Eligible Package</span><select id="promo-eligible-package"><option value="all">all</option><option value="basic">basic</option><option value="pro">pro</option></select></label>
            <label><span class="field-label">Day Of Week</span><input id="promo-day" placeholder="opsional"></label>
            <label><span class="field-label">Usage Limit</span><input id="promo-limit" type="number" min="1" placeholder="opsional"></label>
          </div>
          <div class="form-actions"><button class="btn" onclick="createPromo()">Create Promo</button><span id="promo-msg" class="msg-line"></span></div>
        </div>
        <div class="table-wrap">
          <table><thead><tr><th>Code</th><th>Name</th><th>Type</th><th>Value</th><th>Package</th><th>Usage</th><th>Status</th><th>Aksi</th></tr></thead><tbody id="promo-tbody"><tr><td colspan="8">Loading...</td></tr></tbody></table>
        </div>
      </div>

      <div id="panel-fuel" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Fuel accounts</div>
            <div class="panel-title">Fuel</div>
          </div>
          <button class="btn-s" onclick="loadFuel()">&#8635; Refresh Fuel</button>
        </div>
        <div class="card">
          <h3>Tambah Fuel Account</h3>
          <div class="form-grid">
            <label><span class="field-label">Email</span><input id="fuel-email" type="email" placeholder="fuel@example.com"></label>
            <label><span class="field-label">Password</span><input id="fuel-password" type="password" placeholder="Password"></label>
          </div>
          <div class="form-actions"><button class="btn" onclick="addFuel()">Add Fuel</button><span id="fuel-msg" class="msg-line"></span></div>
        </div>
        <div class="table-wrap">
          <table><thead><tr><th>ID</th><th>Email</th><th>Status</th><th>Aksi</th></tr></thead><tbody id="fuel-tbody"><tr><td colspan="4">Loading...</td></tr></tbody></table>
        </div>
      </div>

      <div id="panel-models" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Model routing</div>
            <div class="panel-title">Models</div>
          </div>
          <button class="btn-s" onclick="loadModels()">&#8635; Refresh Models</button>
        </div>
        <div class="card">
          <h3>Tambah Model</h3>
          <div class="form-grid">
            <label><span class="field-label">Display Name</span><input id="model-display-name" placeholder="Claude Opus"></label>
            <label><span class="field-label">Upstream ID</span><input id="model-upstream-id" placeholder="anthropic/claude..."></label>
          </div>
          <div class="form-actions"><button class="btn" onclick="addModel()">Add Model</button><span id="models-msg" class="msg-line"></span></div>
        </div>
        <div class="table-wrap">
          <table><thead><tr><th>ID</th><th>Display</th><th>Upstream</th><th>Default</th><th>Status</th><th>Aksi</th></tr></thead><tbody id="models-tbody"><tr><td colspan="6">Loading...</td></tr></tbody></table>
        </div>
      </div>

      <div id="panel-packages" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Pricing and limits</div>
            <div class="panel-title">Paket</div>
          </div>
          <button class="btn-s" onclick="loadPackages()">&#8635; Refresh Paket</button>
        </div>
        <div class="grid-2">
          <div class="card">
            <h3>Harga Paket</h3>
            <div class="table-wrap"><table><thead><tr><th>Tier</th><th>Price/Day</th><th>Status</th><th>Aksi</th></tr></thead><tbody id="packages-tbody"><tr><td colspan="4">Loading...</td></tr></tbody></table></div>
            <div class="form-actions"><span id="packages-msg" class="msg-line"></span></div>
          </div>
          <div class="card">
            <h3>Limit Durasi</h3>
            <div class="table-wrap"><table><thead><tr><th>Tier</th><th>Session</th><th>Durasi</th><th>Token %</th></tr></thead><tbody id="limits-tbody"><tr><td colspan="4">Loading...</td></tr></tbody></table></div>
          </div>
        </div>
      </div>

      <div id="panel-boosters" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Booster management</div>
            <div class="panel-title">Booster Packages</div>
          </div>
          <button class="btn-s" onclick="loadBoosters()">&#8635; Refresh Booster</button>
        </div>
        <div class="card">
          <h3>Tambah Booster</h3>
          <div class="form-grid">
            <label><span class="field-label">Name</span><input id="booster-name" placeholder="Paket Hemat"></label>
            <label><span class="field-label">Type</span><select id="booster-type"><option value="satuan">satuan</option><option value="daily">daily</option><option value="weekly">weekly</option></select></label>
            <label><span class="field-label">Price (Rp)</span><input id="booster-price" type="number" min="0" step="1000" placeholder="50000"></label>
            <label><span class="field-label">Duration (days)</span><input id="booster-duration" type="number" min="0" placeholder="7"></label>
            <label><span class="field-label">Token Bonus %</span><input id="booster-bonus" type="number" min="0" max="100" step="1" placeholder="10"></label>
            <label><span class="field-label">Description</span><input id="booster-desc" placeholder="Deskripsi opsional"></label>
          </div>
          <div class="form-actions"><button class="btn" onclick="createBooster()">Create Booster</button><span id="booster-msg" class="msg-line"></span></div>
        </div>
        <div class="card">
          <h3>Daftar Booster</h3>
          <div class="table-wrap"><table><thead><tr><th>ID</th><th>Name</th><th>Type</th><th>Price</th><th>Duration</th><th>Bonus</th><th>Status</th><th>Aksi</th></tr></thead><tbody id="booster-tbody"><tr><td colspan="8">Loading...</td></tr></tbody></table></div>
        </div>
      </div>

      <div id="panel-transactions" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Payment history</div>
            <div class="panel-title">Transactions</div>
          </div>
          <button class="btn-s" onclick="loadTransactions()">&#8635; Refresh</button>
        </div>
        <div class="card">
          <h3>Riwayat Transaksi (100 terakhir)</h3>
          <div class="table-wrap"><table><thead><tr><th>ID</th><th>User</th><th>Reference</th><th>Package</th><th>Amount</th><th>Gateway</th><th>Status</th><th>Created</th><th>Paid</th></tr></thead><tbody id="txn-tbody"><tr><td colspan="9">Loading...</td></tr></tbody></table></div>
        </div>
      </div>

      <div id="panel-active-clients" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Live connections</div>
            <div class="panel-title">Active Clients</div>
          </div>
          <button class="btn-s" onclick="loadActiveClients()">&#8635; Refresh</button>
        </div>
        <div class="card">
          <h3>Client Terkoneksi</h3>
          <div class="table-wrap"><table><thead><tr><th>User</th><th>Tier</th><th>Sisa Waktu</th><th>Session</th><th>Rate Limit</th><th>Last Auth</th></tr></thead><tbody id="active-clients-tbody"><tr><td colspan="6">Loading...</td></tr></tbody></table></div>
        </div>
      </div>

      <div id="panel-tools" class="hidden">
        <div class="panel-heading">
          <div>
            <div class="panel-kicker">Manual operations</div>
            <div class="panel-title">Tools</div>
          </div>
          <span class="muted" style="font-size:12px;font-weight:800">Use with care</span>
        </div>
        <div class="ops-grid">
          <div class="card">
            <h3>Force Pay</h3>
            <label><span class="field-label">Reference</span><input id="force-reference" class="full-input" placeholder="Transaction reference"></label>
            <div class="form-actions"><button class="btn" onclick="forcePay()">Force Pay</button></div>
          </div>
          <div class="card">
            <h3>Reset Device</h3>
            <label><span class="field-label">User ID</span><input id="reset-user-id" class="number-wide" type="number" min="1" placeholder="123"></label>
            <div class="form-actions"><button class="btn btn-red" onclick="resetDevice()">Reset Device</button></div>
          </div>
        </div>
        <p id="tools-msg" class="err"></p>
      </div>

      <p id="err-msg" class="err"></p>
    </div>
  </div>
</div>

<script>
let TOKEN = '';
const LOADERS = {promo:loadPromos,fuel:loadFuel,models:loadModels,packages:loadPackages,boosters:loadBoosters,transactions:loadTransactions,'active-clients':loadActiveClients,tools:loadTools};

function esc(v) { return String(v ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }
function val(id) { return document.getElementById(id).value.trim(); }
function panelMsg(id, msg, ok) { showMsg(id,msg,ok?'#10b981':'#e11d48'); }

function showErr(id, msg) { const e=document.getElementById(id); e.textContent=msg; e.style.display=msg?'block':'none'; }
function showMsg(id, msg, c) { const e=document.getElementById(id); e.textContent=msg; e.style.color=c||'#10b981'; e.style.display=msg?'block':'none'; }

async function apiFetch(path, opts) {
  const r = await fetch(path,{headers:{'X-Admin-Token':TOKEN,'Content-Type':'application/json',...(opts?.headers||{})},...(opts?.body?{method:'POST',body:JSON.stringify(opts.body)}:{})});
  return r.json();
}

function doLogin() {
  const e=document.getElementById('login-email').value.trim(), p=document.getElementById('login-pass').value.trim();
  if(!e||!p)return;
  apiFetch('/api/admin/login',{body:{email:e,password:p}}).then(d=>{if(d.success){TOKEN=d.token;document.getElementById('admin-email').textContent='('+d.email+')';document.getElementById('login-screen').style.display='none';document.getElementById('dashboard').classList.remove('hidden');refreshAll();}else showErr('login-err',d.message||'Failed')}).catch(e=>showErr('login-err','Connection failed'));
}
function doLogout(){TOKEN='';document.getElementById('dashboard').classList.add('hidden');document.getElementById('login-screen').style.display='flex'}
function navigate(name,btn){document.querySelectorAll('.nav-btn').forEach(b=>b.classList.remove('active'));btn.classList.add('active');document.querySelectorAll('[id^=panel-]').forEach(p=>p.classList.add('hidden'));document.getElementById('panel-'+name).classList.remove('hidden');const loader=LOADERS[name];if(loader)loader();}

async function refreshAll() {
  showErr('err-msg','');
  try {
    const [dash, users] = await Promise.all([
      apiFetch('/api/admin/dashboard'),
      apiFetch('/api/admin/users')
    ]);
    if (dash.success) renderDashboard(dash);
    if (users.success) renderUsers(users.users);
  } catch(e) { showErr('err-msg','Error: '+e.message); }
}

function renderDashboard(d) {
  const s = d.stats||{};
  const p = d.proxy_health||{};
  document.getElementById('stat-cards').innerHTML = [
    {v:s.total_users||0,l:'Users',c:'c-blue'},
    {v:s.active_licenses||0,l:'Active Licenses',c:'c-green'},
    {v:s.total_devices||0,l:'Devices',c:''},
    {v:s.active_sessions||0,l:'Sessions',c:''},
    {v:(s.total_minutes_used||s.minutes_used||0).toFixed(1),l:'Minutes',c:''}
  ].map(x=>'<div class="stat-card"><div class="val '+x.c+'">'+x.v+'</div><div class="label">'+x.l+'</div></div>').join('');

  const ok = p.status==='ok';
  document.getElementById('proxy-status').innerHTML = '<div style="display:flex;gap:8px;align-items:center;margin-bottom:8px"><span class="status-dot '+(ok?'s-active':'s-banned')+'"></span><strong>'+(ok?'Online':'Offline')+'</strong></div>'+
    '<div style="color:var(--color-muted);line-height:1.7">Accounts: '+ (p.total_accounts||0) +' | Cookies: '+(p.has_cookies?'Yes':'No')+' | Index: '+ (p.account_index||0) +
    (p.has_active_account ? ' | Active: Yes' : '') +'</div>';

  const sess = d.recent_activity||[];
  document.getElementById('recent-sessions').innerHTML = sess.length ? 
    '<table><thead><tr><th>User</th><th>Model</th><th>Tokens</th><th>Time</th></tr></thead><tbody>'+
    sess.map(s=>'<tr><td style="font-family:monospace;font-size:10px">'+(s.user_id||'')+'</td><td>'+(s.model||'-').substring(0,20)+'</td><td>'+(s.tokens||0)+'</td><td style="font-size:10px;color:var(--color-muted)">'+(s.started_at||'').substring(0,16)+'</td></tr>').join('')+
    '</tbody></table>' : '<span style="color:var(--color-muted)">No activity yet</span>';

  const tu = d.top_users||[];
  document.getElementById('top-users').innerHTML = tu.length ?
    '<table><thead><tr><th>User</th><th>Tokens</th><th>Sessions</th></tr></thead><tbody>'+
    tu.map(u=>'<tr><td style="font-family:monospace;font-size:10px">'+(u.user_id||'')+'</td><td>'+(u.total_tokens||0)+'</td><td>'+(u.sessions||u.session_count||0)+'</td></tr>').join('')+
    '</tbody></table>' : '<span style="color:var(--color-muted)">No data yet</span>';

  const grl = d.global_rate_limit;
  if (grl !== undefined) { document.getElementById('grl-input').value = grl; document.getElementById('grl-status').textContent = ''; }
}

function fmtDur(s){ s=parseInt(s||0); if(s<=0) return '-'; const h=Math.floor(s/3600),m=Math.floor((s%3600)/60); return h?(h+'j '+m+'m'):(m+'m'); }

function renderUsers(users) {
  document.getElementById('user-count').textContent = users.length + ' user(s)';
  document.getElementById('users-tbody').innerHTML = users.map(u => {
    const st = u.license_active ? '<span class="status-dot s-active"></span>Aktif'
      : (u.is_banned ? '<span class="status-dot s-banned"></span>Banned'
      : '<span class="status-dot s-inactive"></span>Nonaktif');
    const sesi = u.session_active
      ? '<span style="color:#b7791f;font-weight:800">'+fmtDur(u.session_remaining_seconds)+'</span>' : '-';
    const rate = '<input id="rate-'+u.id+'" type="number" min="1" value="'+(u.rate_limit||10)+'" class="rate-inp"/>'
      + '<button class="mini b-ok" onclick="setRate('+u.id+')">\u2713</button>';
    const banLbl = u.is_banned ? 'Unban' : 'Ban';
    const banCls = u.is_banned ? 'b-ok' : 'b-err';
    const aksi = '<button class="mini b-pri" onclick="grantBooster('+u.id+',\'daily\')">Daily</button>'
      + '<button class="mini b-pri2" onclick="grantBooster('+u.id+',\'weekly\')">Weekly</button>'
      + '<button class="mini '+banCls+'" onclick="toggleBan('+u.id+','+(u.is_banned?1:0)+')">'+banLbl+'</button>';
    return '<tr>'
      + '<td>'+u.id+'</td>'
      + '<td style="font-family:monospace;font-size:10px;color:var(--color-muted)">'+u.telegram_id+'</td>'
      + '<td>@'+(u.telegram_username||'-')+'</td>'
      + '<td>'+st+'</td>'
      + '<td style="text-align:center">'+u.device_count+'</td>'
      + '<td style="text-align:center">'+(u.booster_active||0)+'</td>'
      + '<td>'+sesi+'</td>'
      + '<td style="text-align:right">'+(u.total_tokens||0).toLocaleString()+'</td>'
      + '<td style="white-space:nowrap">'+rate+'</td>'
      + '<td style="white-space:nowrap">'+aksi+'</td>'
      + '</tr>';
  }).join('');
}

async function setRate(uid){
  const el=document.getElementById('rate-'+uid); const v=parseInt(el.value);
  if(isNaN(v)||v<1){ showErr('err-msg','Rate harus angka >= 1'); return; }
  try{ const r=await apiFetch('/api/admin/rate-limit',{body:{user_id:uid,limit:v}});
    if(!r.success) showErr('err-msg',r.message||'Gagal'); else refreshAll();
  }catch(e){ showErr('err-msg','Error: '+e.message); }
}
async function toggleBan(uid,banned){
  try{ const r=await apiFetch('/api/admin/ban',{body:{user_id:uid,banned:!banned}});
    if(!r.success) showErr('err-msg',r.message||'Gagal'); else refreshAll();
  }catch(e){ showErr('err-msg','Error: '+e.message); }
}
async function grantBooster(uid,type){
  try{ const r=await apiFetch('/api/admin/grant-booster',{body:{user_id:uid,type:type}});
    if(!r.success) showErr('err-msg',r.message||'Gagal'); else refreshAll();
  }catch(e){ showErr('err-msg','Error: '+e.message); }
}

async function saveGlobalRate() {
  const v = parseInt(document.getElementById('grl-input').value);
  if (isNaN(v)||v<1) return;
  try {
    const r = await apiFetch('/api/admin/global-rate-limit',{body:{limit:v}});
    document.getElementById('grl-status').textContent = r.success ? 'Saved' : 'Failed';
    if (r.success) setTimeout(()=>document.getElementById('grl-status').textContent='',2000);
  } catch(e) { document.getElementById('grl-status').textContent='Error'; }
}

async function proxyAction(action) {
  const el = document.getElementById('proxy-action-status');
  el.textContent = action === 'start' ? 'Starting...' : 'Stopping...';
  try {
    const r = await apiFetch('/api/admin/proxy/' + action, {method: 'POST'});
    el.textContent = r.success ? (action === 'start' ? 'Started' : 'Stopped') : (r.error || r.message || 'Failed');
    if (r.success) setTimeout(() => el.textContent = '', 2000);
    refreshAll();
  } catch(e) { el.textContent = 'Error'; }
}

async function loadPromos(){
  showErr('err-msg',''); panelMsg('promo-msg','Loading...',true);
  try{
    const d=await apiFetch('/api/admin/promos');
    if(!d.success){ panelMsg('promo-msg',d.message||'Gagal load promo',false); return; }
    const promos=d.promos||[];
    document.getElementById('promo-tbody').innerHTML = promos.length ? promos.map(p=>{
      const active=!!p.is_active;
      const usage=(p.used_count ?? 0)+'/'+(p.usage_limit ?? 'unlimited');
      const status='<span class="status-dot '+(active?'s-active':'s-inactive')+'"></span>'+(active?'Active':'Inactive');
      return '<tr>'
        + '<td><strong>'+esc(p.code)+'</strong></td>'
        + '<td>'+esc(p.name||'-')+'</td>'
        + '<td><span class="pill">'+esc(p.discount_type||'-')+'</span></td>'
        + '<td>'+esc(p.discount_value ?? '-')+'</td>'
        + '<td>'+esc(p.eligible_package||'all')+'</td>'
        + '<td>'+esc(usage)+'</td>'
        + '<td>'+status+'</td>'
        + '<td class="nowrap"><button class="mini b-pri" data-code="'+esc(p.code)+'" onclick="togglePromo(this.dataset.code,'+(!active)+')">'+(active?'Disable':'Enable')+'</button><button class="mini b-err" data-code="'+esc(p.code)+'" onclick="deletePromo(this.dataset.code)">Delete</button></td>'
        + '</tr>';
    }).join('') : '<tr><td colspan="8" class="muted">Belum ada promo</td></tr>';
    panelMsg('promo-msg',promos.length+' promo loaded',true);
  }catch(e){ panelMsg('promo-msg','Error: '+e.message,false); }
}

async function createPromo(){
  const discount=parseFloat(val('promo-discount-value'));
  if(!val('promo-code')||!val('promo-name')||isNaN(discount)){ panelMsg('promo-msg','Code, name, dan discount wajib valid',false); return; }
  const body={code:val('promo-code'),name:val('promo-name'),discount_type:val('promo-discount-type'),discount_value:discount,eligible_package:val('promo-eligible-package')};
  if(val('promo-day')) body.day_of_week=val('promo-day');
  if(val('promo-limit')) body.usage_limit=parseInt(val('promo-limit'));
  try{ const r=await apiFetch('/api/admin/promo-create',{body});
    if(!r.success){ panelMsg('promo-msg',r.message||'Gagal membuat promo',false); return; }
    ['promo-code','promo-name','promo-discount-value','promo-day','promo-limit'].forEach(id=>document.getElementById(id).value='');
    panelMsg('promo-msg','Promo dibuat: '+r.code,true); loadPromos();
  }catch(e){ panelMsg('promo-msg','Error: '+e.message,false); }
}

async function togglePromo(code,active){
  try{ const r=await apiFetch('/api/admin/promo-toggle',{body:{code:code,active:active}});
    if(!r.success) panelMsg('promo-msg',r.message||'Gagal toggle promo',false); else { panelMsg('promo-msg','Promo updated',true); loadPromos(); }
  }catch(e){ panelMsg('promo-msg','Error: '+e.message,false); }
}

async function deletePromo(code){
  if(!confirm('Delete promo '+code+'?')) return;
  try{ const r=await apiFetch('/api/admin/promo-delete',{body:{code:code}});
    if(!r.success) panelMsg('promo-msg',r.message||'Gagal delete promo',false); else { panelMsg('promo-msg','Promo deleted',true); loadPromos(); }
  }catch(e){ panelMsg('promo-msg','Error: '+e.message,false); }
}

async function loadFuel(){
  showErr('err-msg',''); panelMsg('fuel-msg','Loading...',true);
  try{
    const d=await apiFetch('/api/admin/fuel');
    if(!d.success){ panelMsg('fuel-msg',d.message||'Gagal load fuel',false); return; }
    const fuel=d.fuel||[];
    document.getElementById('fuel-tbody').innerHTML = fuel.length ? fuel.map(f=>{
      const active=!!f.is_active;
      return '<tr><td>'+esc(f.id)+'</td><td>'+esc(f.email||'-')+'</td><td><span class="status-dot '+(active?'s-active':'s-inactive')+'"></span>'+(active?'Active':'Inactive')+'</td><td><button class="mini b-err" onclick="delFuel('+f.id+')">Delete</button></td></tr>';
    }).join('') : '<tr><td colspan="4" class="muted">Belum ada fuel account</td></tr>';
    panelMsg('fuel-msg',fuel.length+' account loaded',true);
  }catch(e){ panelMsg('fuel-msg','Error: '+e.message,false); }
}

async function addFuel(){
  const email=val('fuel-email'), password=val('fuel-password');
  if(!email||!password){ panelMsg('fuel-msg','Email dan password wajib diisi',false); return; }
  try{ const r=await apiFetch('/api/admin/fuel-add',{body:{email:email,password:password}});
    if(!r.success){ panelMsg('fuel-msg',r.message||'Gagal add fuel',false); return; }
    document.getElementById('fuel-email').value=''; document.getElementById('fuel-password').value='';
    panelMsg('fuel-msg','Fuel added',true); loadFuel();
  }catch(e){ panelMsg('fuel-msg','Error: '+e.message,false); }
}

async function delFuel(id){
  if(!confirm('Delete fuel account #'+id+'?')) return;
  try{ const r=await apiFetch('/api/admin/fuel-delete',{body:{id:id}});
    if(!r.success) panelMsg('fuel-msg',r.message||'Gagal delete fuel',false); else { panelMsg('fuel-msg','Fuel deleted',true); loadFuel(); }
  }catch(e){ panelMsg('fuel-msg','Error: '+e.message,false); }
}

async function loadModels(){
  showErr('err-msg',''); panelMsg('models-msg','Loading...',true);
  try{
    const d=await apiFetch('/api/admin/models');
    if(!d.success){ panelMsg('models-msg',d.message||'Gagal load models',false); return; }
    const models=d.models||[];
    document.getElementById('models-tbody').innerHTML = models.length ? models.map(m=>{
      const enabled=!!m.enabled;
      return '<tr>'
        + '<td>'+esc(m.id)+'</td><td><strong>'+esc(m.display_name||'-')+'</strong></td><td>'+esc(m.upstream_id||'-')+'</td>'
        + '<td>'+(m.is_default?'<span class="pill">Default</span>':'-')+'</td>'
        + '<td><span class="status-dot '+(enabled?'s-active':'s-inactive')+'"></span>'+(enabled?'Enabled':'Disabled')+'</td>'
        + '<td><button class="mini b-pri" onclick="toggleModel('+m.id+','+(!enabled)+')">'+(enabled?'Disable':'Enable')+'</button></td>'
        + '</tr>';
    }).join('') : '<tr><td colspan="6" class="muted">Belum ada model</td></tr>';
    panelMsg('models-msg',models.length+' model loaded',true);
  }catch(e){ panelMsg('models-msg','Error: '+e.message,false); }
}

async function addModel(){
  const display_name=val('model-display-name'), upstream_id=val('model-upstream-id');
  if(!display_name||!upstream_id){ panelMsg('models-msg','Display name dan upstream ID wajib diisi',false); return; }
  try{ const r=await apiFetch('/api/admin/model-add',{body:{display_name:display_name,upstream_id:upstream_id}});
    if(!r.success){ panelMsg('models-msg',r.message||'Gagal add model',false); return; }
    document.getElementById('model-display-name').value=''; document.getElementById('model-upstream-id').value='';
    panelMsg('models-msg','Model added',true); loadModels();
  }catch(e){ panelMsg('models-msg','Error: '+e.message,false); }
}

async function toggleModel(id,enabled){
  try{ const r=await apiFetch('/api/admin/model-toggle',{body:{id:id,enabled:enabled}});
    if(!r.success) panelMsg('models-msg',r.message||'Gagal toggle model',false); else { panelMsg('models-msg','Model updated',true); loadModels(); }
  }catch(e){ panelMsg('models-msg','Error: '+e.message,false); }
}

async function loadPackages(){
  showErr('err-msg',''); panelMsg('packages-msg','Loading...',true);
  try{
    const [pkgRes, limRes]=await Promise.all([apiFetch('/api/admin/packages'),apiFetch('/api/admin/limits')]);
    if(!pkgRes.success){ panelMsg('packages-msg',pkgRes.message||'Gagal load paket',false); return; }
    const packages=pkgRes.packages||[];
    document.getElementById('packages-tbody').innerHTML = packages.length ? packages.map(p=>{
      const tier=String(p.tier||'');
      const editable=tier==='basic'||tier==='pro';
      const price=editable ? '<input id="pkg-price-'+esc(tier)+'" type="number" step="0.01" value="'+esc(p.price_per_day ?? 0)+'" class="rate-inp number-wide">' : esc(p.price_per_day ?? '-');
      const action=editable ? '<button class="mini b-ok" onclick="updatePackage(\''+esc(tier)+'\')">Save</button>' : '<span class="muted">Read-only</span>';
      return '<tr><td><strong>'+esc(tier)+'</strong><div class="muted">'+esc(p.display_name||'')+'</div></td><td>'+price+'</td><td><span class="status-dot '+(p.is_active?'s-active':'s-inactive')+'"></span>'+(p.is_active?'Active':'Inactive')+'</td><td>'+action+'</td></tr>';
    }).join('') : '<tr><td colspan="4" class="muted">Belum ada paket</td></tr>';
    const limits=limRes.success ? (limRes.limits||[]) : [];
    document.getElementById('limits-tbody').innerHTML = limits.length ? limits.map(l=>'<tr><td>'+esc(l.tier_label||'-')+'</td><td>'+esc(l.session_from)+' - '+esc(l.session_to)+'</td><td>'+fmtDur(l.duration_seconds)+'</td><td>'+esc(l.token_limit_pct ?? '-')+'</td></tr>').join('') : '<tr><td colspan="4" class="muted">Belum ada limit</td></tr>';
    panelMsg('packages-msg','Paket dan limit loaded',true);
  }catch(e){ panelMsg('packages-msg','Error: '+e.message,false); }
}

async function updatePackage(tier){
  const price=parseFloat(val('pkg-price-'+tier));
  if(isNaN(price)){ panelMsg('packages-msg','Price harus angka',false); return; }
  try{ const r=await apiFetch('/api/admin/package-update',{body:{tier:tier,price_per_day:price}});
    if(!r.success) panelMsg('packages-msg',r.message||'Gagal update paket',false); else { panelMsg('packages-msg','Paket updated',true); loadPackages(); }
  }catch(e){ panelMsg('packages-msg','Error: '+e.message,false); }
}

async function loadBoosters(){
  showErr('err-msg',''); panelMsg('booster-msg','Loading...',true);
  try{
    const d=await apiFetch('/api/admin/boosters');
    if(!d.success){ panelMsg('booster-msg',d.message||'Gagal load booster',false); return; }
    const boosters=d.boosters||[];
    document.getElementById('booster-tbody').innerHTML = boosters.length ? boosters.map(b=>{
      const toggle='<button class="mini '+(b.is_active?'b-warn':'b-ok')+'" onclick="toggleBooster('+b.id+','+(!b.is_active)+')">'+(b.is_active?'Disable':'Enable')+'</button>';
      const del='<button class="mini b-red" onclick="deleteBooster('+b.id+')">Delete</button>';
      return '<tr><td>'+esc(b.id)+'</td><td><strong>'+esc(b.name)+'</strong><div class="muted">'+esc(b.description||'')+'</div></td><td>'+esc(b.type)+'</td><td>Rp'+Number(b.price||0).toLocaleString()+'</td><td>'+esc(b.duration_days||0)+' hari</td><td>'+esc(b.token_bonus_pct||0)+'%</td><td><span class="status-dot '+(b.is_active?'s-active':'s-inactive')+'"></span>'+(b.is_active?'Active':'Inactive')+'</td><td>'+toggle+' '+del+'</td></tr>';
    }).join('') : '<tr><td colspan="8" class="muted">Belum ada booster</td></tr>';
    panelMsg('booster-msg',boosters.length+' booster loaded',true);
  }catch(e){ panelMsg('booster-msg','Error: '+e.message,false); }
}

async function createBooster(){
  const name=val('booster-name'); const btype=val('booster-type');
  const price=parseFloat(val('booster-price')); const dur=parseInt(val('booster-duration'));
  const bonus=parseFloat(val('booster-bonus')); const desc=val('booster-desc');
  if(!name){ panelMsg('booster-msg','Name wajib diisi',false); return; }
  if(isNaN(price)){ panelMsg('booster-msg','Price harus angka',false); return; }
  const body={name:name,type:btype,price:price,duration_days:dur||0,token_bonus_pct:bonus||0,description:desc};
  try{ const r=await apiFetch('/api/admin/booster-add',{body});
    if(!r.success) panelMsg('booster-msg',r.message||'Gagal membuat booster',false); else { panelMsg('booster-msg','Booster dibuat: '+r.name,true); loadBoosters(); }
  }catch(e){ panelMsg('booster-msg','Error: '+e.message,false); }
}

async function toggleBooster(id,enabled){
  try{ const r=await apiFetch('/api/admin/booster-toggle',{body:{id:id,enabled:enabled}});
    if(!r.success) panelMsg('booster-msg',r.message||'Gagal toggle booster',false); else { panelMsg('booster-msg','Booster updated',true); loadBoosters(); }
  }catch(e){ panelMsg('booster-msg','Error: '+e.message,false); }
}

async function deleteBooster(id){
  if(!confirm('Hapus booster #'+id+'?')) return;
  try{ const r=await apiFetch('/api/admin/booster-delete',{body:{id:id}});
    if(!r.success) panelMsg('booster-msg',r.message||'Gagal hapus booster',false); else { panelMsg('booster-msg','Booster deleted',true); loadBoosters(); }
  }catch(e){ panelMsg('booster-msg','Error: '+e.message,false); }
}

async function loadTransactions(){
  showErr('err-msg','');
  try{
    const d=await apiFetch('/api/admin/transactions');
    if(!d.success){ showMsg('tools-msg',d.message||'Gagal load transaksi','#e11d48'); return; }
    const txns=d.transactions||[];
    document.getElementById('txn-tbody').innerHTML = txns.length ? txns.map(t=>{
      const status=t.status==='paid'?'<span style="color:#10b981;font-weight:700">Paid</span>':t.status==='pending'?'<span style="color:#f59e0b;font-weight:700">Pending</span>':'<span style="color:#e11d48;font-weight:700">'+esc(t.status)+'</span>';
      return '<tr><td>'+esc(t.id)+'</td><td>'+esc(t.telegram_username||t.user_id)+'</td><td><code>'+esc(t.reference)+'</code></td><td>'+esc(t.package_name)+'</td><td>Rp'+Number(t.amount||0).toLocaleString()+'</td><td>'+esc(t.gateway||'-')+'</td><td>'+status+'</td><td>'+esc(t.created_at||'-')+'</td><td>'+esc(t.paid_at||'-')+'</td></tr>';
    }).join('') : '<tr><td colspan="9" class="muted">Belum ada transaksi</td></tr>';
  }catch(e){ showMsg('tools-msg','Error: '+e.message,'#e11d48'); }
}

async function loadActiveClients(){
  showErr('err-msg','');
  try{
    const d=await apiFetch('/api/admin/active-clients');
    if(!d.success){ showMsg('tools-msg',d.message||'Gagal load clients','#e11d48'); return; }
    const clients=d.clients||[];
    function fmtTime(s){if(s<=0)return'00:00:00';const h=Math.floor(s/3600);const m=Math.floor((s%3600)/60);const sec=s%60;return String(h).padStart(2,'0')+':'+String(m).padStart(2,'0')+':'+String(sec).padStart(2,'0');}
    document.getElementById('active-clients-tbody').innerHTML = clients.length ? clients.map(c=>{
      const tierBadge=c.tier&&c.tier!=='-'?'<span style="background:#10b981;color:#fff;padding:2px 8px;border-radius:4px;font-size:11px;font-weight:700">'+esc(c.tier.toUpperCase())+'</span>':'<span class="muted">-</span>';
      const pkgRem=c.package_remaining>0?'<span style="color:#10b981">'+fmtTime(c.package_remaining)+'</span>':'<span class="muted">-</span>';
      return '<tr><td>'+esc(c.username||c.user_id)+'</td><td>'+tierBadge+'</td><td>'+fmtTime(c.remaining_seconds)+'</td><td>#'+esc(c.session_number)+'</td><td>'+esc(c.rate_limit)+'/min</td><td>'+esc(c.started_at||'-')+'</td></tr>';
    }).join('') : '<tr><td colspan="6" class="muted">Tidak ada client terkoneksi</td></tr>';
  }catch(e){ showMsg('tools-msg','Error: '+e.message,'#e11d48'); }
}

function loadTools(){ showErr('err-msg',''); showMsg('tools-msg',''); }

async function forcePay(){
  const reference=val('force-reference');
  if(!reference){ showMsg('tools-msg','Reference wajib diisi','#e11d48'); return; }
  try{ const r=await apiFetch('/api/admin/force-pay',{body:{reference:reference}});
    showMsg('tools-msg',r.success?('Force-pay OK untuk '+reference+(r.note?' - '+r.note:'')):(r.message||'Force-pay gagal'),r.success?'#10b981':'#e11d48');
  }catch(e){ showMsg('tools-msg','Error: '+e.message,'#e11d48'); }
}

async function resetDevice(){
  const user_id=parseInt(val('reset-user-id'));
  if(isNaN(user_id)||user_id<1){ showMsg('tools-msg','User ID harus angka', '#e11d48'); return; }
  try{ const r=await apiFetch('/api/admin/reset-device',{body:{user_id:user_id}});
    showMsg('tools-msg',r.success?('Device reset OK, deleted '+(r.deleted||0)):(r.message||'Reset gagal'),r.success?'#10b981':'#e11d48');
  }catch(e){ showMsg('tools-msg','Error: '+e.message,'#e11d48'); }
}

async function changePassword() {
  const cur=document.getElementById('cp-current').value.trim(), np=document.getElementById('cp-new').value.trim(), cf=document.getElementById('cp-confirm').value.trim();
  if(!cur||!np||!cf){showMsg('cp-msg','All fields required','#e11d48');return;}
  if(np!==cf){showMsg('cp-msg','Passwords do not match','#e11d48');return;}
  if(np.length<6){showMsg('cp-msg','Min 6 characters','#e11d48');return;}
  try {
    const r = await apiFetch('/api/admin/change-password',{body:{current_password:cur,new_password:np}});
    if(r.success){showMsg('cp-msg','Password changed. Please login again.','#10b981');setTimeout(doLogout,1200);} else showMsg('cp-msg',r.message||'Failed','#e11d48');
  } catch(e) { showMsg('cp-msg','Error: '+e.message,'#e11d48'); }
}
</script>
</body>
</html>
"""


# ══════════════════════════════════════════════════════════════════
#  PROXY CONTROL — dipakai proxy LOKAL untuk validasi & batasi pemakaian
# ══════════════════════════════════════════════════════════════════

def _check_proxy_secret(req: Request) -> bool:
    """True kalau request /api/proxy/* boleh diproses.

    FAIL-CLOSED: header X-Proxy-Secret WAJIB cocok (konstan-waktu).
    Kalau PROXY_SHARED_SECRET tidak diset, SEMUA request ditolak.
    """
    secret = config.PROXY_SHARED_SECRET
    if not secret:
        logger.error(
            "PROXY_SHARED_SECRET belum diset; /api/proxy/* DITOLAK (fail-closed). "
            "Set PROXY_SHARED_SECRET di .env."
        )
        return False
    return hmac.compare_digest(req.headers.get("X-Proxy-Secret", ""), secret)


def _booster_bonus_seconds(conn, user_id: int) -> int:
    """Total bonus durasi (detik) dari booster AKTIF & belum kedaluwarsa.
    daily -> +1 hari, weekly -> +7 hari, satuan/lainnya -> +1 jam."""
    rows = conn.execute(
        text(
            "SELECT booster_type FROM boosters "
            "WHERE user_id=:uid AND status='active' "
            "AND (expires_at IS NULL OR expires_at > now())"
        ),
        {"uid": user_id},
    ).fetchall()
    bonus = 0
    for (btype,) in rows:
        t = (btype or "").lower()
        if "weekly" in t:
            bonus += 7 * 86400
        elif "daily" in t:
            bonus += 86400
        else:
            bonus += 3600
    return bonus


def _validate_proxy_client(conn, api_key: str, hwid: str):
    """Return (user_row, reason). user_row=None kalau tidak valid."""
    if not api_key:
        return None, "api_key wajib"
    if not hwid:
        return None, "hwid wajib"
    row = conn.execute(
        text(
            "SELECT id, is_banned, license_is_active, rate_limit_per_minute "
            "FROM users WHERE api_key=:ak"
        ),
        {"ak": api_key},
    ).fetchone()
    if not row:
        return None, "API key tidak dikenal"
    uid, banned, lic_active, rpm = row
    if banned:
        return None, "Akun di-ban"
    if not lic_active:
        return None, "Lisensi tidak aktif"
    hwid_hash = hashlib.sha256(hwid.encode()).hexdigest()
    dev = conn.execute(
        text("SELECT id FROM devices WHERE user_id=:uid AND hwid_hash=:hh"),
        {"uid": uid, "hh": hwid_hash},
    ).fetchone()
    if not dev:
        return None, "Perangkat (HWID) tidak terdaftar"
    return {"id": uid, "rpm": rpm or 10}, ""


@app.post("/api/proxy/authorize")
async def proxy_authorize(req: Request):
    """Dipanggil proxy lokal untuk validasi client + ambil limit (durasi+booster).
    Body: { api_key, hwid }"""
    if not _check_proxy_secret(req):
        return {"success": False, "allowed": False, "message": "Proxy secret tidak valid"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    api_key = (body.get("api_key") or "").strip()
    hwid = (body.get("hwid") or "").strip()

    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            user, reason = _validate_proxy_client(conn, api_key, hwid)
            if not user:
                return {"success": False, "allowed": False, "message": reason}
            uid = user["id"]

            # Model donate: paket aktif (PackageOrder) jadi gate utama.
            order = conn.execute(
                text(
                    "SELECT id, tier, "
                    "CAST(EXTRACT(EPOCH FROM (expires_at - now())) AS INTEGER) AS remaining "
                    "FROM package_orders WHERE user_id=:uid AND status='active' "
                    "AND expires_at > now() ORDER BY id DESC LIMIT 1"
                ),
                {"uid": uid},
            ).fetchone()
            if order:
                oid, otier, oremaining = order
                return {
                    "success": True,
                    "allowed": (oremaining or 0) > 0,
                    "user_id": uid,
                    "package_order_id": oid,
                    "tier": otier,
                    "rate_limit_per_minute": user["rpm"],
                    "remaining_seconds": max(0, oremaining or 0),
                }

            # Sesi aktif yang belum kedaluwarsa?
            sess = conn.execute(
                text(
                    "SELECT id, session_number, duration_limit_seconds, "
                    "CAST(EXTRACT(EPOCH FROM (now() - started_at)) AS INTEGER) AS elapsed "
                    "FROM usage_sessions WHERE user_id=:uid AND is_active=true "
                    "ORDER BY id DESC LIMIT 1"
                ),
                {"uid": uid},
            ).fetchone()

            if sess and sess[3] is not None and sess[3] < sess[2]:
                sid, snum, dur, elapsed = sess
            else:
                # Tutup sesi lama (kalau ada) lalu buat sesi baru.
                if sess:
                    conn.execute(
                        text("UPDATE usage_sessions SET is_active=0, ended_at=now() WHERE id=:id"),
                        {"id": sess[0]},
                    )
                last = conn.execute(
                    text("SELECT COALESCE(MAX(session_number),0) FROM usage_sessions WHERE user_id=:uid"),
                    {"uid": uid},
                ).scalar() or 0
                snum = last + 1
                tier = conn.execute(
                    text(
                        "SELECT duration_seconds FROM limit_config "
                        "WHERE :n BETWEEN session_from AND session_to ORDER BY id LIMIT 1"
                    ),
                    {"n": snum},
                ).fetchone()
                base = tier[0] if tier else 3600
                dur = base + _booster_bonus_seconds(conn, uid)
                res = conn.execute(
                    text(
                        "INSERT INTO usage_sessions (user_id, session_number, duration_limit_seconds, "
                        "prompt_tokens, completion_tokens, total_tokens, started_at, is_active) "
                        "VALUES (:uid, :n, :dur, 0, 0, 0, now(), 1)"
                    ),
                    {"uid": uid, "n": snum, "dur": dur},
                )
                sid = res.lastrowid
                elapsed = 0

            remaining = max(0, dur - (elapsed or 0))
            return {
                "success": True,
                "allowed": remaining > 0,
                "user_id": uid,
                "session_id": sid,
                "session_number": snum,
                "rate_limit_per_minute": user["rpm"],
                "duration_seconds": dur,
                "remaining_seconds": remaining,
            }
    except Exception as e:
        logger.error("proxy_authorize error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/proxy/usage")
async def proxy_usage(req: Request):
    """Dipanggil proxy lokal untuk catat token & cek sesi masih berlaku.
    Body: { api_key, hwid, prompt_tokens, completion_tokens }"""
    if not _check_proxy_secret(req):
        return {"success": False, "allowed": False, "message": "Proxy secret tidak valid"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    api_key = (body.get("api_key") or "").strip()
    hwid = (body.get("hwid") or "").strip()
    pt = int(body.get("prompt_tokens") or 0)
    ct = int(body.get("completion_tokens") or 0)

    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            user, reason = _validate_proxy_client(conn, api_key, hwid)
            if not user:
                return {"success": False, "allowed": False, "message": reason}
            uid = user["id"]
            sess = conn.execute(
                text(
                    "SELECT id, duration_limit_seconds, "
                    "CAST(EXTRACT(EPOCH FROM (now() - started_at)) AS INTEGER) AS elapsed "
                    "FROM usage_sessions WHERE user_id=:uid AND is_active=true "
                    "ORDER BY id DESC LIMIT 1"
                ),
                {"uid": uid},
            ).fetchone()
            if not sess:
                return {"success": True, "allowed": False, "message": "Tidak ada sesi aktif"}
            sid, dur, elapsed = sess
            if (elapsed or 0) >= dur:
                conn.execute(
                    text("UPDATE usage_sessions SET is_active=0, ended_at=now() WHERE id=:id"),
                    {"id": sid},
                )
                return {"success": True, "allowed": False, "message": "Durasi sesi habis", "remaining_seconds": 0}
            if pt or ct:
                conn.execute(
                    text(
                        "UPDATE usage_sessions SET prompt_tokens=prompt_tokens+:pt, "
                        "completion_tokens=completion_tokens+:ct, total_tokens=total_tokens+:tt "
                        "WHERE id=:id"
                    ),
                    {"pt": pt, "ct": ct, "tt": pt + ct, "id": sid},
                )
            return {"success": True, "allowed": True, "remaining_seconds": max(0, dur - (elapsed or 0))}
    except Exception as e:
        logger.error("proxy_usage error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/rate-limit")
async def admin_set_rate_limit(req: Request):
    """Set rate limit (request/menit) per user. Body: { user_id, limit }"""
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    try:
        uid = int(body.get("user_id"))
        lim = max(1, min(9999, int(body.get("limit"))))
    except (TypeError, ValueError):
        return {"success": False, "message": "user_id & limit harus angka"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE users SET rate_limit_per_minute=:l WHERE id=:u"),
                {"l": lim, "u": uid},
            )
        return {"success": True, "user_id": uid, "limit": lim}
    except Exception as e:
        logger.error("admin_set_rate_limit error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/ban")
async def admin_ban(req: Request):
    """Ban/unban user. Body: { user_id, banned (opsional; kalau tak ada -> toggle) }"""
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    try:
        uid = int(body.get("user_id"))
    except (TypeError, ValueError):
        return {"success": False, "message": "user_id harus angka"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            cur = conn.execute(
                text("SELECT is_banned FROM users WHERE id=:u"), {"u": uid}
            ).fetchone()
            if not cur:
                return {"success": False, "message": "User tidak ditemukan"}
            if "banned" in body:
                new_val = bool(body.get("banned"))
            else:
                new_val = not cur[0]
            conn.execute(
                text("UPDATE users SET is_banned=:b WHERE id=:u"),
                {"b": new_val, "u": uid},
            )
        return {"success": True, "user_id": uid, "is_banned": bool(new_val)}
    except Exception as e:
        logger.error("admin_ban error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/grant-booster")
async def admin_grant_booster(req: Request):
    """Beri booster ke user (durasi bertambah). Body: { user_id, type: satuan|daily|weekly }"""
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    try:
        uid = int(body.get("user_id"))
    except (TypeError, ValueError):
        return {"success": False, "message": "user_id harus angka"}
    btype = (body.get("type") or "daily").lower()
    bonus = {"weekly": 7 * 86400, "daily": 86400}.get(btype, 3600)
    exp_sql = {
        "weekly": "now() + interval '7 days'",
        "daily": "now() + interval '1 day'",
    }.get(btype, "NULL")
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            u = conn.execute(text("SELECT id FROM users WHERE id=:u"), {"u": uid}).fetchone()
            if not u:
                return {"success": False, "message": "User tidak ditemukan"}
            conn.execute(
                text(
                    "INSERT INTO boosters (user_id, booster_type, status, activated_at, expires_at) "
                    f"VALUES (:u, :t, 'active', now(), {exp_sql})"
                ),
                {"u": uid, "t": f"admin_{btype}"},
            )
            # Perpanjang juga sesi aktif yang sedang berjalan (efek langsung).
            conn.execute(
                text(
                    "UPDATE usage_sessions SET duration_limit_seconds=duration_limit_seconds+:b "
                    "WHERE user_id=:u AND is_active=true"
                ),
                {"b": bonus, "u": uid},
            )
        return {"success": True, "user_id": uid, "type": btype, "bonus_seconds": bonus}
    except Exception as e:
        logger.error("admin_grant_booster error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/promos")
async def admin_promos(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, code, name, promo_type, discount_type, discount_value, "
                    "eligible_package, day_of_week, usage_limit, used_count, is_active "
                    "FROM promos ORDER BY id DESC"
                )
            ).mappings().all()
        return {"success": True, "promos": [dict(row) for row in rows]}
    except Exception as e:
        logger.error("admin_promos error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/promo-create")
async def admin_promo_create(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    code = (body.get("code") or "").strip()
    name = (body.get("name") or code).strip()
    promo_type = (body.get("promo_type") or "manual").strip()
    discount_type = (body.get("discount_type") or "").strip().lower()
    eligible_package = (body.get("eligible_package") or "all").strip().lower()
    day_of_week = body.get("day_of_week")
    usage_limit_raw = body.get("usage_limit")
    if not code:
        return {"success": False, "message": "code wajib diisi"}
    if discount_type not in ("percentage", "nominal", "bonus_duration", "bonus_benefit"):
        return {"success": False, "message": "discount_type tidak valid"}
    if eligible_package not in ("basic", "pro", "all"):
        return {"success": False, "message": "eligible_package harus basic/pro/all"}
    try:
        discount_value = float(body.get("discount_value"))
        usage_limit = None if usage_limit_raw in (None, "") else int(usage_limit_raw)
    except (TypeError, ValueError):
        return {"success": False, "message": "discount_value dan usage_limit harus angka"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            existing = conn.execute(
                text("SELECT id FROM promos WHERE code=:code"), {"code": code}
            ).fetchone()
            if existing:
                return {"success": False, "message": "Kode promo sudah ada"}
            row = conn.execute(
                text(
                    "INSERT INTO promos (code, name, promo_type, discount_type, discount_value, "
                    "eligible_package, day_of_week, usage_limit, used_count, is_active, created_at) "
                    "VALUES (:code, :name, :promo_type, :discount_type, :discount_value, "
                    ":eligible_package, :day_of_week, :usage_limit, 0, true, now()) "
                    "RETURNING id"
                ),
                {
                    "code": code,
                    "name": name,
                    "promo_type": promo_type,
                    "discount_type": discount_type,
                    "discount_value": discount_value,
                    "eligible_package": eligible_package,
                    "day_of_week": day_of_week,
                    "usage_limit": usage_limit,
                },
            ).fetchone()
        if row is None:
            return {"success": False, "message": "Promo gagal dibuat"}
        return {"success": True, "id": row[0], "code": code}
    except Exception as e:
        logger.error("admin_promo_create error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/promo-toggle")
async def admin_promo_toggle(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    code = (body.get("code") or "").strip()
    active = body.get("active")
    if not code:
        return {"success": False, "message": "code wajib diisi"}
    if not isinstance(active, bool):
        return {"success": False, "message": "active harus boolean"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("UPDATE promos SET is_active=:active WHERE code=:code"),
                {"active": active, "code": code},
            )
        if result.rowcount == 0:
            return {"success": False, "message": "Promo tidak ditemukan"}
        return {"success": True, "code": code, "is_active": active}
    except Exception as e:
        logger.error("admin_promo_toggle error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/promo-delete")
async def admin_promo_delete(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    code = (body.get("code") or "").strip()
    if not code:
        return {"success": False, "message": "code wajib diisi"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            result = conn.execute(text("DELETE FROM promos WHERE code=:code"), {"code": code})
        return {"success": True, "deleted": result.rowcount}
    except Exception as e:
        logger.error("admin_promo_delete error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/fuel")
async def admin_fuel(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text("SELECT id, email, is_active FROM fuel_accounts ORDER BY id DESC")
            ).mappings().all()
        return {"success": True, "fuel": [dict(row) for row in rows]}
    except Exception as e:
        logger.error("admin_fuel error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/fuel-add")
async def admin_fuel_add(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    email = (body.get("email") or "").strip()
    password = body.get("password") or ""
    if not email or not password:
        return {"success": False, "message": "email dan password wajib diisi"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        from crypto_util import encrypt_secret
        with engine.begin() as conn:
            row = conn.execute(
                text(
                    "INSERT INTO fuel_accounts (email, password, is_active, created_at) "
                    "VALUES (:email, :password, true, now()) RETURNING id"
                ),
                {"email": email, "password": encrypt_secret(password)},
            ).fetchone()
        if row is None:
            return {"success": False, "message": "Fuel account gagal dibuat"}
        return {"success": True, "id": row[0], "email": email}
    except Exception as e:
        logger.error("admin_fuel_add error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/fuel-delete")
async def admin_fuel_delete(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    try:
        account_id = int(body.get("id"))
    except (TypeError, ValueError):
        return {"success": False, "message": "id harus angka"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            result = conn.execute(text("DELETE FROM fuel_accounts WHERE id=:id"), {"id": account_id})
        return {"success": True, "deleted": result.rowcount}
    except Exception as e:
        logger.error("admin_fuel_delete error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/models")
async def admin_models(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, display_name, upstream_id, enabled, is_default, created_at "
                    "FROM models ORDER BY display_name"
                )
            ).mappings().all()
        return {"success": True, "models": [dict(row) for row in rows]}
    except Exception as e:
        logger.error("admin_models error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/model-add")
async def admin_model_add(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    display_name = (body.get("display_name") or "").strip()
    upstream_id = (body.get("upstream_id") or "").strip()
    if not display_name or not upstream_id:
        return {"success": False, "message": "display_name dan upstream_id wajib diisi"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            row = conn.execute(
                text(
                    "INSERT INTO models (display_name, upstream_id, enabled, is_default, created_at) "
                    "VALUES (:display_name, :upstream_id, true, false, now()) RETURNING id"
                ),
                {"display_name": display_name, "upstream_id": upstream_id},
            ).fetchone()
        if row is None:
            return {"success": False, "message": "Model gagal dibuat"}
        return {"success": True, "id": row[0], "display_name": display_name}
    except Exception as e:
        logger.error("admin_model_add error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/model-toggle")
async def admin_model_toggle(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    enabled = body.get("enabled")
    try:
        model_id = int(body.get("id"))
    except (TypeError, ValueError):
        return {"success": False, "message": "id harus angka"}
    if not isinstance(enabled, bool):
        return {"success": False, "message": "enabled harus boolean"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("UPDATE models SET enabled=:enabled WHERE id=:id"),
                {"enabled": enabled, "id": model_id},
            )
        if result.rowcount == 0:
            return {"success": False, "message": "Model tidak ditemukan"}
        return {"success": True, "id": model_id, "enabled": enabled}
    except Exception as e:
        logger.error("admin_model_toggle error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/boosters")
async def admin_boosters(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, name, description, price, type, duration_days, "
                    "token_bonus_pct, is_active FROM booster_packages ORDER BY id"
                )
            ).mappings().all()
        return {"success": True, "boosters": [dict(row) for row in rows]}
    except Exception as e:
        logger.error("admin_boosters error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/booster-add")
async def admin_booster_add(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    name = (body.get("name") or "").strip()
    description = (body.get("description") or "").strip()
    btype = (body.get("type") or "satuan").strip().lower()
    if not name:
        return {"success": False, "message": "name wajib diisi"}
    if btype not in ("satuan", "daily", "weekly"):
        return {"success": False, "message": "type harus satuan/daily/weekly"}
    try:
        price = float(body.get("price", 0))
        duration_days = int(body.get("duration_days", 0))
        token_bonus_pct = float(body.get("token_bonus_pct", 0))
    except (TypeError, ValueError):
        return {"success": False, "message": "price, duration_days, token_bonus_pct harus angka"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            row = conn.execute(
                text(
                    "INSERT INTO booster_packages (name, description, price, type, "
                    "duration_days, token_bonus_pct, is_active, created_at) "
                    "VALUES (:name, :desc, :price, :type, :dur, :bonus, true, now()) "
                    "RETURNING id"
                ),
                {"name": name, "desc": description, "price": price,
                 "type": btype, "dur": duration_days, "bonus": token_bonus_pct},
            ).fetchone()
        if row is None:
            return {"success": False, "message": "Booster gagal dibuat"}
        return {"success": True, "id": row[0], "name": name}
    except Exception as e:
        logger.error("admin_booster_add error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/booster-toggle")
async def admin_booster_toggle(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    try:
        booster_id = int(body.get("id"))
    except (TypeError, ValueError):
        return {"success": False, "message": "id harus angka"}
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return {"success": False, "message": "enabled harus boolean"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("UPDATE booster_packages SET is_active=:active WHERE id=:id"),
                {"active": enabled, "id": booster_id},
            )
        if result.rowcount == 0:
            return {"success": False, "message": "Booster tidak ditemukan"}
        return {"success": True, "id": booster_id, "is_active": enabled}
    except Exception as e:
        logger.error("admin_booster_toggle error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/booster-delete")
async def admin_booster_delete(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    try:
        booster_id = int(body.get("id"))
    except (TypeError, ValueError):
        return {"success": False, "message": "id harus angka"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM booster_packages WHERE id=:id"),
                {"id": booster_id},
            )
        if result.rowcount == 0:
            return {"success": False, "message": "Booster tidak ditemukan"}
        return {"success": True, "deleted": result.rowcount}
    except Exception as e:
        logger.error("admin_booster_delete error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/packages")
async def admin_packages(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, tier, display_name, price_per_day, is_active "
                    "FROM donate_packages ORDER BY id"
                )
            ).mappings().all()
        return {"success": True, "packages": [dict(row) for row in rows]}
    except Exception as e:
        logger.error("admin_packages error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/package-update")
async def admin_package_update(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    tier = (body.get("tier") or "").strip().lower()
    if tier not in ("basic", "pro"):
        return {"success": False, "message": "tier harus basic/pro"}
    try:
        price_per_day = float(body.get("price_per_day"))
    except (TypeError, ValueError):
        return {"success": False, "message": "price_per_day harus angka"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("UPDATE donate_packages SET price_per_day=:price WHERE tier=:tier"),
                {"price": price_per_day, "tier": tier},
            )
        if result.rowcount == 0:
            return {"success": False, "message": "Paket tidak ditemukan"}
        return {"success": True, "tier": tier, "price_per_day": price_per_day}
    except Exception as e:
        logger.error("admin_package_update error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/limits")
async def admin_limits(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, tier_label, session_from, session_to, duration_seconds, token_limit_pct "
                    "FROM limit_config ORDER BY session_from"
                )
            ).mappings().all()
        return {"success": True, "limits": [dict(row) for row in rows]}
    except Exception as e:
        logger.error("admin_limits error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/transactions")
async def admin_transactions(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT t.id, t.user_id, u.telegram_username, t.reference, "
                    "t.package_name, t.amount, t.gateway, t.status, "
                    "t.created_at, t.paid_at "
                    "FROM transactions t "
                    "LEFT JOIN users u ON t.user_id = u.id "
                    "ORDER BY t.id DESC LIMIT 100"
                )
            ).mappings().all()
        return {"success": True, "transactions": [dict(row) for row in rows]}
    except Exception as e:
        logger.error("admin_transactions error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.get("/api/admin/active-clients")
async def admin_active_clients(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT u.id, u.telegram_username, u.api_key, "
                    "s.session_number, s.duration_limit_seconds, "
                    "CAST(EXTRACT(EPOCH FROM (now() - s.started_at)) AS INTEGER) AS elapsed, "
                    "s.started_at, "
                    "COALESCE(po.tier, '-') AS tier, "
                    "u.rate_limit_per_minute, "
                    "CASE WHEN po.id IS NOT NULL THEN "
                    "  CAST(EXTRACT(EPOCH FROM (po.expires_at - now())) AS INTEGER) "
                    "ELSE 0 END AS package_remaining "
                    "FROM usage_sessions s "
                    "JOIN users u ON s.user_id = u.id "
                    "LEFT JOIN package_orders po ON po.user_id = u.id "
                    "  AND po.status = 'active' AND po.expires_at > now() "
                    "WHERE s.is_active = true "
                    "ORDER BY s.started_at DESC"
                )
            ).fetchall()
        clients = []
        for r in rows:
            dur = r[4] or 0
            elapsed = r[5] or 0
            remaining = max(0, dur - elapsed)
            clients.append({
                "user_id": r[0],
                "username": r[1] or "",
                "has_api_key": bool(r[2]),
                "session_number": r[3],
                "duration_seconds": dur,
                "remaining_seconds": remaining,
                "started_at": str(r[6]) if r[6] else "",
                "tier": r[7],
                "rate_limit": r[8] or 10,
                "package_remaining": r[9] or 0,
            })
        return {"success": True, "clients": clients}
    except Exception as e:
        logger.error("admin_active_clients error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/force-pay")
async def admin_force_pay(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    reference = (body.get("reference") or "").strip()
    if not reference:
        return {"success": False, "message": "reference wajib diisi"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            txn = conn.execute(
                text("SELECT id FROM transactions WHERE reference=:reference"),
                {"reference": reference},
            ).fetchone()
            if not txn:
                return {"success": False, "message": "Transaksi tidak ditemukan"}
            txn_id = int(txn[0])
            conn.execute(
                text("UPDATE transactions SET status='paid', paid_at=now() WHERE id=:id"),
                {"id": txn_id},
            )
            activated = _activate_package_order_sync(conn, txn_id)
        result = {"success": True, "reference": reference, "transaction_id": txn_id}
        if not activated:
            result["note"] = "PackageOrder tidak ditemukan; transaksi tetap ditandai paid"
        return result
    except Exception as e:
        logger.error("admin_force_pay error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


@app.post("/api/admin/reset-device")
async def admin_reset_device(req: Request):
    if not _check_admin(req):
        return {"success": False, "message": "Unauthorized"}
    try:
        body = await req.json()
    except Exception:
        return {"success": False, "message": "Invalid JSON"}
    try:
        user_id = int(body.get("user_id"))
    except (TypeError, ValueError):
        return {"success": False, "message": "user_id harus angka"}
    engine = _get_sync_conn()
    if not engine:
        return {"success": False, "message": "Database tidak tersedia"}
    try:
        with engine.begin() as conn:
            result = conn.execute(text("DELETE FROM devices WHERE user_id=:uid"), {"uid": user_id})
        logger.warning(
            "ADMIN RESET DEVICE: user_id=%d, deleted=%d devices (bypasses 2x/week limit)",
            user_id, result.rowcount,
        )
        return {
            "success": True, "user_id": user_id, "deleted": result.rowcount,
            "note": "Admin reset bypass limit 2x/minggu",
        }
    except Exception as e:
        logger.error("admin_reset_device error: %s", e)
        return {"success": False, "message": f"Error: {e}"}


def _validate_required_secrets() -> None:
    missing = []
    if not config.PROXY_SHARED_SECRET:
        missing.append("PROXY_SHARED_SECRET")
    if not config.KLIKQRIS_WEBHOOK_SECRET:
        missing.append("KLIKQRIS_WEBHOOK_SECRET")
    if not os.getenv("FUEL_ENC_KEY", "").strip():
        missing.append("FUEL_ENC_KEY")
    if missing:
        raise SystemExit(
            "FATAL: secret wajib belum diset di .env: " + ", ".join(missing)
            + ". Server menolak start (fail-closed)."
        )


def _ensure_admin_table() -> None:
    from database import Base
    import models  # noqa: F401 — registrasi semua model ke Base.metadata
    Base.metadata.create_all(_sync_engine)


def run_webhook():
    import uvicorn
    _validate_required_secrets()
    _ensure_admin_table()
    _ensure_admin_seed()
    # Produksi: panel admin di 0.0.0.0:8080 wajib di belakang HTTPS reverse-proxy.
    uvicorn.run(app, host=config.WEBHOOK_HOST, port=config.PAYMENT_WEBHOOK_PORT, log_level="info")


if __name__ == "__main__":
    run_webhook()

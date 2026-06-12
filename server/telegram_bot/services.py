import json
import logging
import secrets
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional

import httpx

from sqlalchemy import select, update, func, delete
from sqlalchemy.ext.asyncio import AsyncSession

from database import AsyncSessionLocal
from models import (
    User, Device, UsageSession, LimitConfig,
    Booster, BoosterPackage, BoosterConfig,
    Transaction, AIModel, FuelAccount, UserProxyConfig,
    DonatePackage, Promo, PackageOrder,
    _utcnow,
)
import billing
from config import config

logger = logging.getLogger("llmora-bot.services")

TZ = timezone.utc


# ══════════════════════════════════════════════════════════════
#  UTILITY
# ══════════════════════════════════════════════════════════════

def format_duration(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}j")
    if m:
        parts.append(f"{m}m")
    if s:
        parts.append(f"{s}d")
    return " ".join(parts) if parts else "0d"


def format_duration_used(start: datetime) -> str:
    elapsed = int((_utcnow() - start).total_seconds())
    return format_duration(elapsed)


def get_session_marker(session_num: int) -> str:
    if session_num <= 5:
        return ("🟢" if session_num <= 3 else "🟡")
    return "🔴"


# ══════════════════════════════════════════════════════════════
#  AUTH SERVICE
# ══════════════════════════════════════════════════════════════

async def register_or_login(
    telegram_id: int,
    username: str,
    hwid: str,
    db: AsyncSession,
) -> dict:
    result = await db.execute(select(User).where(User.telegram_id == telegram_id))
    user = result.scalar_one_or_none()

    if user:
        if user.is_banned:
            return {"success": False, "reason": "banned"}
        user.last_login = _utcnow()
        await db.commit()
        return {"success": True, "user": user, "is_new": False}

    free_count = 1
    cfg = await db.execute(
        select(BoosterConfig).where(BoosterConfig.key == "free_booster_count")
    )
    cfg_row = cfg.scalar_one_or_none()
    if cfg_row:
        free_count = int(cfg_row.value)

    user = User(
        telegram_id=telegram_id,
        telegram_username=username,
        free_booster_remaining=free_count,
        last_login=_utcnow(),
    )
    db.add(user)
    await db.commit()
    return {"success": True, "user": user, "is_new": True}


async def get_user_by_telegram_id(telegram_id: int, db: AsyncSession) -> Optional[User]:
    result = await db.execute(select(User).where(User.telegram_id == telegram_id))
    return result.scalar_one_or_none()


async def get_user_devices(user_id: int, db: AsyncSession) -> list[Device]:
    result = await db.execute(select(Device).where(Device.user_id == user_id))
    return list(result.scalars().all())


def generate_api_key() -> str:
    return "llmora_" + secrets.token_urlsafe(32)


async def get_or_create_api_key(user_id: int, db: AsyncSession) -> Optional[str]:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return None
    if user.api_key:
        return user.api_key
    user.api_key = generate_api_key()
    await db.commit()
    return user.api_key


def generate_license_key() -> str:
    """License Key format: LLMORA-XXXXXXXXXXXXXXXX (16 hex uppercase)."""
    return "LLMORA-" + secrets.token_hex(8).upper()


async def get_or_create_license(user_id: int, db: AsyncSession) -> dict:
    """
    Ambil license user; kalau belum ada, BUAT otomatis (GRATIS) lalu aktifkan.

    License Key GRATIS untuk semua user — donasi/pembelian (/buy) hanya untuk
    menambah limit lewat fitur Booster, BUKAN untuk mendapatkan lisensi.

    Idempotent: aman dipanggil berkali-kali (login, /my_license, dll).
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return {"success": False, "reason": "User not found"}

    created = False

    # Generate license key unik kalau belum punya
    if not user.license_key:
        for _ in range(5):
            candidate = generate_license_key()
            dup = await db.execute(select(User).where(User.license_key == candidate))
            if dup.scalar_one_or_none() is None:
                user.license_key = candidate
                created = True
                break

    # License gratis langsung aktif
    if not user.license_is_active:
        user.license_is_active = True
        created = True

    if created:
        await db.commit()

    return {
        "success": True,
        "license_key": user.license_key,
        "license_is_active": user.license_is_active,
        "created": created,
    }


# ══════════════════════════════════════════════════════════════
#  LICENSE / DEVICE SERVICE
# ══════════════════════════════════════════════════════════════

import math

async def get_user_license_info(user_id: int, db: AsyncSession) -> dict:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return {"has_license": False, "license_key": None, "device_count": 0}
    devices = await get_user_devices(user_id, db)
    return {
        "has_license": bool(user.license_key and user.license_is_active),
        "license_key": user.license_key,
        "license_is_active": user.license_is_active,
        "device_count": len(devices),
        "max_devices": config.MAX_DEVICES_PER_USER,
        "device_reset_count": user.device_reset_count,
        "device_reset_week": user.device_reset_week,
    }


async def reset_user_devices(user_id: int, db: AsyncSession) -> dict:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return {"success": False, "reason": "User not found"}

    current_week = math.floor(datetime.now(TZ).timestamp() / 604800)

    if user.device_reset_week != current_week:
        user.device_reset_count = 0
        user.device_reset_week = current_week

    if user.device_reset_count >= 2:
        return {
            "success": False,
            "reason": "Batas reset mingguan tercapai (maks 2x/minggu). Hubungi admin.",
        }

    await db.execute(delete(Device).where(Device.user_id == user_id))
    user.device_reset_count += 1
    await db.commit()
    return {"success": True, "resets_remaining": 2 - user.device_reset_count}


async def admin_reset_user_devices(user_id: int, db: AsyncSession) -> dict:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return {"success": False, "reason": "User not found"}
    await db.execute(delete(Device).where(Device.user_id == user_id))
    await db.commit()
    return {"success": True}


# ══════════════════════════════════════════════════════════════
#  USAGE / LIMIT SERVICE
# ══════════════════════════════════════════════════════════════

async def get_or_create_session(user_id: int, db: AsyncSession) -> UsageSession:
    result = await db.execute(
        select(UsageSession)
        .where(UsageSession.user_id == user_id, UsageSession.is_active == True)
        .order_by(UsageSession.id.desc())
        .limit(1)
    )
    session = result.scalar_one_or_none()
    if session:
        return session

    prev = await db.execute(
        select(func.max(UsageSession.session_number))
        .where(UsageSession.user_id == user_id)
    )
    prev_num = prev.scalar() or 0
    session_num = prev_num + 1

    limit_configs = await db.execute(
        select(LimitConfig).order_by(LimitConfig.session_from)
    )
    tiers = list(limit_configs.scalars().all())
    duration = config.DEFAULT_SESSION_DURATION
    for t in tiers:
        if t.session_from <= session_num <= t.session_to:
            duration = t.duration_seconds
            break
    if not tiers:
        duration = config.DEFAULT_SESSION_DURATION

    session = UsageSession(
        user_id=user_id,
        session_number=session_num,
        duration_limit_seconds=duration,
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return session


async def record_token_usage(user_id: int, prompt_tokens: int, completion_tokens: int, db: AsyncSession):
    session = await get_or_create_session(user_id, db)
    session.prompt_tokens += prompt_tokens
    session.completion_tokens += completion_tokens
    session.total_tokens += (prompt_tokens + completion_tokens)
    await db.commit()


async def check_usage_limit(user_id: int, db: AsyncSession) -> dict:
    session = await get_or_create_session(user_id, db)
    elapsed = (_utcnow() - session.started_at).total_seconds()
    over_duration = elapsed > session.duration_limit_seconds

    cfg = await db.execute(
        select(LimitConfig).order_by(LimitConfig.session_from).limit(1)
    )
    tier = cfg.scalar_one_or_none()
    token_limit_pct = tier.token_limit_pct if tier else 100.0

    boosters = await db.execute(
        select(Booster).where(
            Booster.user_id == user_id,
            Booster.status == "active",
        )
    )
    active_boosters = list(boosters.scalars().all())
    for b in active_boosters:
        if b.expires_at and _utcnow() > b.expires_at:
            b.status = "expired"

    return {
        "session": session,
        "over_duration": over_duration,
        "token_limit_pct": token_limit_pct,
        "active_boosters": len(active_boosters),
    }


async def get_user_usage_summary(user_id: int, db: AsyncSession) -> dict:
    session = await get_or_create_session(user_id, db)

    tiers = await db.execute(
        select(LimitConfig).where(
            LimitConfig.session_from <= session.session_number,
            LimitConfig.session_to >= session.session_number,
        ).order_by(LimitConfig.session_from).limit(1)
    )
    tier = tiers.scalar_one_or_none()
    token_pct = tier.token_limit_pct if tier else 100.0
    tokens_limit = int(config.DEFAULT_TOKEN_LIMIT * token_pct / 100.0)
    remaining = max(0, tokens_limit - session.total_tokens)
    duration_used = format_duration_used(session.started_at)
    duration_limit = format_duration(session.duration_limit_seconds)

    booster_count = await db.execute(
        select(func.count(Booster.id))
        .where(Booster.user_id == user_id, Booster.status == "active")
    )

    next_tier_text = ""
    next_tiers = await db.execute(
        select(LimitConfig)
        .where(LimitConfig.session_from > session.session_number)
        .order_by(LimitConfig.session_from)
        .limit(1)
    )
    next_tier = next_tiers.scalar_one_or_none()
    if next_tier:
        dur_jam = next_tier.duration_seconds // 3600
        next_tier_text = f"+{dur_jam}j (sesi {next_tier.session_from})"
    else:
        dur_jam = session.duration_limit_seconds // 3600
        next_tier_text = f"{dur_jam}j (maks)"

    order_result = await db.execute(
        select(PackageOrder)
        .where(
            PackageOrder.user_id == user_id,
            PackageOrder.status == "active",
            PackageOrder.expires_at > func.now(),
        )
        .order_by(PackageOrder.id.desc())
        .limit(1)
    )
    active_order = order_result.scalar_one_or_none()
    package_tier = active_order.tier if active_order else None
    package_remaining_seconds = 0
    if active_order and active_order.expires_at:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        exp = active_order.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        package_remaining_seconds = max(0, int((exp - now).total_seconds()))

    return {
        "session_num": session.session_number,
        "session_marker": get_session_marker(session.session_number),
        "tokens_used": session.total_tokens,
        "tokens_limit": tokens_limit,
        "tokens_remaining": remaining,
        "duration_used": duration_used,
        "duration_limit": duration_limit,
        "active_boosters": booster_count.scalar() or 0,
        "next_tier_text": next_tier_text,
        "package_tier": package_tier,
        "package_remaining_seconds": package_remaining_seconds,
    }


# ══════════════════════════════════════════════════════════════
#  BOOSTER SERVICE
# ══════════════════════════════════════════════════════════════

async def claim_free_booster(user_id: int, db: AsyncSession) -> dict:
    user_result = await db.execute(select(User).where(User.id == user_id))
    user = user_result.scalar_one_or_none()
    if not user:
        return {"success": False, "reason": "no_user"}
    if user.free_booster_remaining <= 0:
        return {"success": False, "reason": "no_free"}

    booster = Booster(user_id=user_id, booster_type="free_satuan")
    db.add(booster)
    user.free_booster_remaining -= 1
    await db.commit()
    return {"success": True, "remaining": user.free_booster_remaining}


async def get_available_packages(db: AsyncSession) -> list[BoosterPackage]:
    result = await db.execute(
        select(BoosterPackage).where(BoosterPackage.is_active == True)
    )
    return list(result.scalars().all())


async def get_booster_config_value(key: str, default: str = "1", db: Optional[AsyncSession] = None) -> str:
    if db:
        result = await db.execute(
            select(BoosterConfig).where(BoosterConfig.key == key)
        )
        row = result.scalar_one_or_none()
        return row.value if row else default
    return default


# ══════════════════════════════════════════════════════════════
#  PAYMENT SERVICE — KlikQRIS Integration
# ══════════════════════════════════════════════════════════════

def _klikqris_headers() -> dict:
    return {
        "Content-Type": "application/json",
        "x-api-key": config.KLIKQRIS_API_KEY,
        "id_merchant": config.KLIKQRIS_MERCHANT_ID,
    }


async def _klikqris_create(order_id: str, amount: int, keterangan: str = "") -> dict:
    url = f"{config.KLIKQRIS_BASE_URL}/qris/create"
    payload = {
        "order_id": order_id,
        "id_merchant": config.KLIKQRIS_MERCHANT_ID,
        "amount": amount,
        "keterangan": keterangan,
    }
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, json=payload, headers=_klikqris_headers())
    if resp.status_code not in (200, 201):
        logger.error("KlikQRIS create failed: %s %s", resp.status_code, resp.text)
        return {"success": False, "error": f"HTTP {resp.status_code}"}
    data = resp.json()
    if not data.get("status"):
        logger.error("KlikQRIS create error: %s", data)
        return {"success": False, "error": data.get("message", "Unknown error")}
    return {"success": True, "data": data["data"]}


async def _klikqris_status(order_id: str) -> dict:
    url = f"{config.KLIKQRIS_BASE_URL}/qris/status/{order_id}"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, headers=_klikqris_headers())
    if resp.status_code not in (200, 201):
        logger.error("KlikQRIS status failed: %s %s", resp.status_code, resp.text)
        return {"success": False, "error": f"HTTP {resp.status_code}"}
    data = resp.json()
    if not data.get("status"):
        return {"success": False, "error": data.get("message", "Unknown error")}
    return {"success": True, "data": data["data"]}


async def create_payment(user_id: int, package_name: str, db: AsyncSession) -> dict:
    pkg_result = await db.execute(
        select(BoosterPackage).where(
            BoosterPackage.name == package_name,
            BoosterPackage.is_active == True,
        )
    )
    pkg = pkg_result.scalar_one_or_none()
    if not pkg:
        return {"success": False, "reason": "invalid_package"}

    txn = Transaction(
        user_id=user_id,
        package_name=package_name,
        amount=pkg.price,
        gateway="klikqris",
    )
    db.add(txn)
    await db.commit()
    await db.refresh(txn)

    # Kirim ke KlikQRIS API
    amount_int = int(pkg.price)
    qris_result = await _klikqris_create(
        order_id=txn.reference,
        amount=amount_int,
        keterangan=f"Pembayaran booster {package_name}",
    )

    if not qris_result["success"]:
        txn.status = "failed"
        await db.commit()
        return {
            "success": False,
            "reason": "gateway_error",
            "error": qris_result.get("error", "Gagal hubungi payment gateway"),
        }

    qris_data = qris_result["data"]
    # Simpan gateway_ref sebagai JSON: {order_id, qris_url, signature, total_amount}
    txn.gateway_ref = json.dumps({
        "order_id": qris_data["order_id"],
        "qris_url": qris_data.get("qris_url", ""),
        "signature": qris_data.get("signature", ""),
        "total_amount": qris_data.get("total_amount", str(amount_int)),
    })
    await db.commit()

    total_amount = qris_data.get("total_amount", str(amount_int))
    qris_url = qris_data.get("qris_url", "")

    return {
        "success": True,
        "transaction": txn,
        "qris_url": qris_url,
        "total_amount": total_amount,
        "order_id": qris_data["order_id"],
        "signature": qris_data.get("signature", ""),
        "expired_at": qris_data.get("expired_at", ""),
    }


async def verify_payment(reference: str, db: AsyncSession) -> dict:
    result = await db.execute(
        select(Transaction).where(Transaction.reference == reference)
    )
    txn = result.scalar_one_or_none()
    if not txn:
        return {"success": False, "reason": "not_found"}

    if txn.status == "paid":
        return {"success": True, "transaction": txn, "status": "paid"}

    # Parse gateway_ref untuk dapat order_id KlikQRIS
    gateway_data = {}
    if txn.gateway_ref:
        try:
            gateway_data = json.loads(txn.gateway_ref)
        except (json.JSONDecodeError, TypeError):
            pass

    order_id = gateway_data.get("order_id", txn.reference)

    # Poll KlikQRIS status
    qris_result = await _klikqris_status(order_id)
    if not qris_result["success"]:
        return {
            "success": False,
            "reason": "gateway_error",
            "error": qris_result.get("error", "Gagal cek status"),
        }

    qris_status = qris_result["data"].get("status", "").upper()

    if qris_status in ("SUCCESS", "PAID"):
        txn.status = "paid"
        txn.paid_at = _utcnow()
        await db.commit()

        activated = await activate_package_order_by_txn(txn.id, db)
        if not activated:
            booster = Booster(
                user_id=txn.user_id,
                booster_type=f"paid_{txn.package_name}",
            )
            db.add(booster)
            await db.commit()

        return {"success": True, "transaction": txn, "status": "paid"}
    elif qris_status == "EXPIRED":
        return {"success": False, "reason": "expired", "transaction": txn, "status": "expired"}
    else:
        return {"success": False, "reason": "pending", "transaction": txn, "status": "pending"}


# ══════════════════════════════════════════════════════════════
#  PROXY MANAGER
# ══════════════════════════════════════════════════════════════

_proxy_process: Optional[asyncio.subprocess.Process] = None


async def start_proxy(host: Optional[str] = None, port: Optional[int] = None) -> dict:
    global _proxy_process
    host = host or config.PROXY_DEFAULT_HOST
    port = port or config.PROXY_DEFAULT_PORT
    if _proxy_process and _proxy_process.returncode is None:
        return {"success": False, "error": "Proxy sudah berjalan"}

    try:
        proxy_args = [
            "python3", config.PROXY_SCRIPT_PATH,
            "--host", host,
            "--port", str(port),
            "--accounts", config.ACCOUNTS_FILE,
        ]
        _proxy_process = await asyncio.create_subprocess_exec(
            *proxy_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        health_url = f"http://{host}:{port}/health"
        for attempt in range(120):
            if _proxy_process.returncode is not None:
                return {
                    "success": False,
                    "error": f"Proxy gagal start (exit code: {_proxy_process.returncode})",
                }
            try:
                async with httpx.AsyncClient() as client:
                    r = await client.get(health_url, timeout=2)
                if r.status_code == 200:
                    logger.info("Proxy health check OK setelah %ds", attempt)
                    return {
                        "success": True,
                        "host": host,
                        "port": port,
                        "base_url": f"http://{host}:{port}",
                    }
            except (httpx.RequestError, httpx.TimeoutException):
                pass
            await asyncio.sleep(1)
        _proxy_process.terminate()
        try:
            await asyncio.wait_for(_proxy_process.wait(), timeout=5)
        except (asyncio.TimeoutError, ProcessLookupError):
            _proxy_process.kill()
        _proxy_process = None
        return {"success": False, "error": "Proxy tidak merespon setelah 120s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def stop_proxy() -> dict:
    global _proxy_process
    if not _proxy_process or _proxy_process.returncode is not None:
        return {"success": False, "error": "Proxy tidak berjalan"}
    try:
        _proxy_process.terminate()
        await asyncio.wait_for(_proxy_process.wait(), timeout=10)
    except asyncio.TimeoutError:
        _proxy_process.kill()
        await _proxy_process.wait()
    except Exception:
        pass
    _proxy_process = None
    return {"success": True}


def get_proxy_status() -> dict:
    global _proxy_process
    running = _proxy_process is not None and _proxy_process.returncode is None
    return {"running": running}


# ══════════════════════════════════════════════════════════════
#  ADMIN SERVICE
# ══════════════════════════════════════════════════════════════

async def get_all_users(db: AsyncSession) -> list[User]:
    result = await db.execute(select(User).order_by(User.created_at.desc()))
    return list(result.scalars().all())


async def get_user_detail(telegram_id: int, db: AsyncSession) -> Optional[dict]:
    user = await get_user_by_telegram_id(telegram_id, db)
    if not user:
        return None

    devices = await get_user_devices(user.id, db)
    session_count = await db.execute(
        select(func.count(UsageSession.id)).where(UsageSession.user_id == user.id)
    )
    txn_count = await db.execute(
        select(func.count(Transaction.id)).where(Transaction.user_id == user.id)
    )

    return {
        "user": user,
        "device_count": len(devices),
        "session_count": session_count.scalar() or 0,
        "txn_count": txn_count.scalar() or 0,
    }


async def toggle_ban(telegram_id: int, ban: bool, db: AsyncSession) -> bool:
    result = await db.execute(select(User).where(User.telegram_id == telegram_id))
    user = result.scalar_one_or_none()
    if not user:
        return False
    user.is_banned = ban
    await db.commit()
    return True


async def get_system_stats(db: AsyncSession) -> dict:
    total_users = await db.execute(select(func.count(User.id)))
    active_users = await db.execute(
        select(func.count(User.id)).where(User.is_active == True, User.is_banned == False)
    )
    banned_users = await db.execute(
        select(func.count(User.id)).where(User.is_banned == True)
    )
    active_sessions = await db.execute(
        select(func.count(UsageSession.id)).where(UsageSession.is_active == True)
    )
    total_tokens = await db.execute(select(func.coalesce(func.sum(UsageSession.total_tokens), 0)))
    fuel_total = await db.execute(select(func.count(FuelAccount.id)))
    fuel_active = await db.execute(
        select(func.count(FuelAccount.id)).where(FuelAccount.is_active == True)
    )
    total_revenue = await db.execute(
        select(func.coalesce(func.sum(Transaction.amount), 0)).where(Transaction.status == "paid")
    )
    total_boosters = await db.execute(select(func.count(Booster.id)))

    return {
        "total_users": total_users.scalar() or 0,
        "active_users": active_users.scalar() or 0,
        "banned_users": banned_users.scalar() or 0,
        "active_sessions": active_sessions.scalar() or 0,
        "total_tokens": int(total_tokens.scalar() or 0),
        "fuel_total": fuel_total.scalar() or 0,
        "fuel_active": fuel_active.scalar() or 0,
        "total_revenue": int(total_revenue.scalar() or 0),
        "total_boosters_claimed": total_boosters.scalar() or 0,
    }


# ══════════════════════════════════════════════════════════════
#  FUEL ACCOUNT SERVICE
# ══════════════════════════════════════════════════════════════

async def get_all_fuel_accounts(db: AsyncSession) -> list[FuelAccount]:
    result = await db.execute(select(FuelAccount).order_by(FuelAccount.created_at.desc()))
    return list(result.scalars().all())


async def add_fuel_account(email: str, password: str, db: AsyncSession) -> dict:
    existing = await db.execute(select(FuelAccount).where(FuelAccount.email == email))
    if existing.scalar_one_or_none():
        return {"success": False, "reason": "Email sudah terdaftar"}
    from crypto_util import encrypt_secret
    account = FuelAccount(email=email, password=encrypt_secret(password))
    db.add(account)
    await db.commit()
    return {"success": True, "account": account}


async def delete_fuel_account(account_id: int, db: AsyncSession) -> bool:
    result = await db.execute(select(FuelAccount).where(FuelAccount.id == account_id))
    acct = result.scalar_one_or_none()
    if not acct:
        return False
    await db.delete(acct)
    await db.commit()
    return True


# ══════════════════════════════════════════════════════════════
#  MODEL SERVICE
# ══════════════════════════════════════════════════════════════

async def get_all_models(db: AsyncSession) -> list[AIModel]:
    result = await db.execute(select(AIModel).order_by(AIModel.display_name))
    return list(result.scalars().all())


async def add_model(display_name: str, upstream_id: str, db: AsyncSession) -> AIModel:
    model = AIModel(display_name=display_name, upstream_id=upstream_id)
    db.add(model)
    await db.commit()
    await db.refresh(model)
    return model


async def seed_default_models(db: AsyncSession):
    existing = await db.execute(select(func.count(AIModel.id)))
    if (existing.scalar() or 0) > 0:
        return
    defaults = [
        ("claude-opus-4.8", "anthropic/claude-opus-4.8:amazon-bedrock"),
        ("claude-sonnet-4.6", "anthropic/claude-sonnet-4.6:amazon-bedrock"),
        ("gpt-4o", "openai/gpt-4o"),
        ("gpt-4o-mini", "openai/gpt-4o-mini"),
    ]
    for name, upstream in defaults:
        db.add(AIModel(display_name=name, upstream_id=upstream))
    await db.commit()


async def seed_default_limit_config(db: AsyncSession):
    existing = await db.execute(select(func.count(LimitConfig.id)))
    if (existing.scalar() or 0) > 0:
        return
    tiers = [
        ("Sesi 1", 1, 1, 3600, 100.0),
        ("Sesi 2", 2, 2, 7200, 100.0),
        ("Sesi 3", 3, 3, 10800, 100.0),
        ("Sesi 4", 4, 4, 14400, 100.0),
        ("Sesi 5+", 5, 999, 86400, 100.0),
    ]
    for label, frm, to, dur, pct in tiers:
        db.add(LimitConfig(
            tier_label=label, session_from=frm, session_to=to,
            duration_seconds=dur, token_limit_pct=pct,
        ))
    await db.commit()


async def seed_default_booster_packages(db: AsyncSession):
    existing = await db.execute(select(func.count(BoosterPackage.id)))
    if (existing.scalar() or 0) > 0:
        return
    pkgs = [
        ("satuan", "Booster Satuan — tambah limit 1x pemakaian", 15000, "satuan", 0, 50),
        ("daily", "Booster Daily — aktif 1 hari penuh", 35000, "daily", 1, 100),
        ("weekly", "Booster Weekly — aktif 7 hari", 100000, "weekly", 7, 200),
    ]
    for name, desc, price, typ, days, bonus in pkgs:
        db.add(BoosterPackage(
            name=name, description=desc, price=price,
            type=typ, duration_days=days, token_bonus_pct=bonus,
        ))
    await db.commit()


async def seed_default_donate_packages(db: AsyncSession):
    existing = await db.execute(select(func.count(DonatePackage.id)))
    if (existing.scalar() or 0) > 0:
        return
    pkgs = [
        ("basic", "Basic", billing.BASIC_PRICE_PER_DAY),
        ("pro", "Pro", billing.PRO_PRICE_PER_DAY),
    ]
    for tier, name, price in pkgs:
        db.add(DonatePackage(tier=tier, display_name=name, price_per_day=price))
    await db.commit()


# ══════════════════════════════════════════════════════════════
#  DONATE PACKAGE SERVICE (checkout + prorate upgrade)
# ══════════════════════════════════════════════════════════════

def _promo_to_spec(promo: Optional[Promo]) -> Optional[billing.PromoSpec]:
    if promo is None:
        return None
    return billing.PromoSpec(
        discount_type=promo.discount_type,
        discount_value=promo.discount_value,
        eligible_package=promo.eligible_package,
        promo_type=promo.promo_type,
        day_of_week=promo.day_of_week,
        start_at=promo.start_at,
        end_at=promo.end_at,
        usage_limit=promo.usage_limit,
        used_count=promo.used_count,
        is_active=promo.is_active,
    )


async def get_donate_package(tier: str, db: AsyncSession) -> Optional[DonatePackage]:
    result = await db.execute(
        select(DonatePackage).where(
            DonatePackage.tier == tier.lower(),
            DonatePackage.is_active == True,
        )
    )
    return result.scalar_one_or_none()


async def get_promo_by_code(code: str, db: AsyncSession) -> Optional[Promo]:
    if not code:
        return None
    result = await db.execute(select(Promo).where(Promo.code == code.strip()))
    return result.scalar_one_or_none()


async def get_active_order(user_id: int, db: AsyncSession) -> Optional[PackageOrder]:
    """Order paket yang sedang aktif (status=active & belum expired)."""
    result = await db.execute(
        select(PackageOrder)
        .where(
            PackageOrder.user_id == user_id,
            PackageOrder.status == "active",
        )
        .order_by(PackageOrder.id.desc())
        .limit(1)
    )
    order = result.scalar_one_or_none()
    if order and order.expires_at and _utcnow() > order.expires_at:
        return None
    return order


async def quote_checkout(tier: str, days: int, promo_code: str, db: AsyncSession) -> dict:
    """Hitung harga checkout paket baru (read-only, untuk preview & create)."""
    pkg = await get_donate_package(tier, db)
    if not pkg:
        return {"success": False, "reason": "invalid_package"}
    if days < 1:
        return {"success": False, "reason": "invalid_days"}

    promo = await get_promo_by_code(promo_code, db) if promo_code else None
    result = billing.calculate_checkout(
        price_per_day=pkg.price_per_day,
        days=days,
        package_tier=pkg.tier,
        admin_fee=config.ADMIN_FEE,
        promo=_promo_to_spec(promo),
        now=_utcnow(),
    )
    return {
        "success": True,
        "tier": pkg.tier,
        "days": days,
        "package_price": result.package_price,
        "admin_fee": result.admin_fee,
        "total_payment": result.total_payment,
        "duration_hours": result.duration_hours,
        "promo_applied": result.promo_applied,
        "promo_id": promo.id if (promo and result.promo_applied) else None,
    }


async def quote_upgrade(user_id: int, pro_days: int, promo_code: str, db: AsyncSession) -> dict:
    """Hitung biaya upgrade Basic->Pro dari order Basic aktif (read-only)."""
    order = await get_active_order(user_id, db)
    if not order:
        return {"success": False, "reason": "no_active_order"}
    if order.tier != "basic":
        return {"success": False, "reason": "not_basic"}
    if not order.active_at:
        return {"success": False, "reason": "order_not_active"}
    if pro_days < 1:
        return {"success": False, "reason": "invalid_days"}

    promo = await get_promo_by_code(promo_code, db) if promo_code else None
    basic_pkg = await get_donate_package("basic", db)
    pro_pkg = await get_donate_package("pro", db)
    basic_price = basic_pkg.price_per_day if basic_pkg else billing.BASIC_PRICE_PER_DAY
    pro_price = pro_pkg.price_per_day if pro_pkg else billing.PRO_PRICE_PER_DAY
    result = billing.calculate_upgrade_basic_to_pro(
        basic_days=order.days,
        basic_active_at=order.active_at,
        pro_days=pro_days,
        admin_fee=config.ADMIN_FEE,
        now=_utcnow(),
        promo=_promo_to_spec(promo),
        basic_price_per_day=basic_price,
        pro_price_per_day=pro_price,
    )
    return {
        "success": True,
        "order_id": order.id,
        "pro_days": pro_days,
        "payment": result.payment,
        "admin_fee": result.admin_fee,
        "diff": result.diff,
        "upgrade_fee": result.upgrade_fee,
        "pro_duration_hours": result.pro_duration_hours,
        "remaining_basic_value": result.remaining_basic_value,
        "promo_applied": result.promo_applied,
        "promo_id": promo.id if (promo and result.promo_applied) else None,
        "note": result.note,
    }


async def _create_donate_transaction(
    user_id: int, tier: str, total_payment: float, keterangan: str, db: AsyncSession,
) -> dict:
    """Buat Transaction + panggil KlikQRIS. Return dict berisi txn & data QRIS."""
    txn = Transaction(
        user_id=user_id, package_name=tier, amount=total_payment, gateway="klikqris",
    )
    db.add(txn)
    await db.commit()
    await db.refresh(txn)

    qris_result = await _klikqris_create(
        order_id=txn.reference, amount=int(total_payment), keterangan=keterangan,
    )
    if not qris_result["success"]:
        txn.status = "failed"
        await db.commit()
        return {"success": False, "reason": "gateway_error",
                "error": qris_result.get("error", "Gagal hubungi payment gateway"), "txn": txn}

    qris_data = qris_result["data"]
    txn.gateway_ref = json.dumps({
        "order_id": qris_data["order_id"],
        "qris_url": qris_data.get("qris_url", ""),
        "signature": qris_data.get("signature", ""),
        "total_amount": qris_data.get("total_amount", str(int(total_payment))),
    })
    await db.commit()
    return {"success": True, "txn": txn, "qris": qris_data}


async def create_donate_payment(user_id: int, tier: str, days: int, promo_code: str, db: AsyncSession) -> dict:
    """Checkout paket baru: quote -> Transaction -> PackageOrder(pending) -> KlikQRIS."""
    q = await quote_checkout(tier, days, promo_code, db)
    if not q["success"]:
        return q

    created = await _create_donate_transaction(
        user_id, q["tier"], q["total_payment"], f"Paket {q['tier']} {days} hari", db,
    )
    if not created["success"]:
        return created
    txn = created["txn"]

    order = PackageOrder(
        user_id=user_id, tier=q["tier"], days=days, duration_hours=q["duration_hours"],
        package_price=q["package_price"], admin_fee=q["admin_fee"], total_paid=q["total_payment"],
        promo_id=q.get("promo_id"), is_upgrade=False,
        transaction_id=txn.id, status="pending",
    )
    db.add(order)
    await db.commit()

    qris = created["qris"]
    return {
        "success": True, "transaction": txn, "order_id": order.id,
        "qris_url": qris.get("qris_url", ""),
        "total_amount": qris.get("total_amount", str(int(q["total_payment"]))),
        "expired_at": qris.get("expired_at", ""),
    }


async def create_upgrade_payment(user_id: int, pro_days: int, promo_code: str, db: AsyncSession) -> dict:
    """Upgrade Basic->Pro: quote -> Transaction -> PackageOrder(pending,is_upgrade) -> KlikQRIS."""
    q = await quote_upgrade(user_id, pro_days, promo_code, db)
    if not q["success"]:
        return q

    created = await _create_donate_transaction(
        user_id, "pro", q["payment"], f"Upgrade ke Pro {pro_days} hari", db,
    )
    if not created["success"]:
        return created
    txn = created["txn"]

    order = PackageOrder(
        user_id=user_id, tier="pro", days=pro_days, duration_hours=q["pro_duration_hours"],
        package_price=q["payment"] - q["admin_fee"], admin_fee=q["admin_fee"], total_paid=q["payment"],
        promo_id=q.get("promo_id"), is_upgrade=True,
        upgrade_log=json.dumps({
            "from_order_id": q["order_id"], "diff": q["diff"],
            "upgrade_fee": q["upgrade_fee"], "remaining_basic_value": q["remaining_basic_value"],
        }),
        transaction_id=txn.id, status="pending",
    )
    db.add(order)
    await db.commit()

    qris = created["qris"]
    return {
        "success": True, "transaction": txn, "order_id": order.id,
        "qris_url": qris.get("qris_url", ""),
        "total_amount": qris.get("total_amount", str(int(q["payment"]))),
        "expired_at": qris.get("expired_at", ""),
    }


async def create_promo(
    code: str, discount_type: str, discount_value: float,
    db: AsyncSession, name: str = "", eligible_package: str = "all",
    promo_type: str = "manual", day_of_week: Optional[str] = None,
    usage_limit: Optional[int] = None,
) -> dict:
    existing = await db.execute(select(Promo).where(Promo.code == code.strip()))
    if existing.scalar_one_or_none():
        return {"success": False, "reason": "duplicate_code"}
    if discount_type not in ("percentage", "nominal", "bonus_duration", "bonus_benefit"):
        return {"success": False, "reason": "invalid_discount_type"}
    if eligible_package not in ("basic", "pro", "all"):
        return {"success": False, "reason": "invalid_eligible_package"}
    promo = Promo(
        code=code.strip(), name=name or code.strip(),
        promo_type=promo_type, discount_type=discount_type,
        discount_value=discount_value, eligible_package=eligible_package,
        day_of_week=day_of_week, usage_limit=usage_limit,
    )
    db.add(promo)
    await db.commit()
    await db.refresh(promo)
    return {"success": True, "promo": promo}


async def list_promos(db: AsyncSession) -> list[Promo]:
    result = await db.execute(select(Promo).order_by(Promo.id.desc()))
    return list(result.scalars().all())


async def set_promo_active(code: str, active: bool, db: AsyncSession) -> bool:
    result = await db.execute(select(Promo).where(Promo.code == code.strip()))
    promo = result.scalar_one_or_none()
    if not promo:
        return False
    promo.is_active = active
    await db.commit()
    return True


async def activate_package_order_by_txn(transaction_id: int, db: AsyncSession) -> bool:
    """Aktifkan PackageOrder pending milik suatu transaksi (idempotent).

    Dipanggil saat pembayaran SUKSES. Set active_at/expires_at, tutup order Basic
    lama jika ini upgrade, dan increment used_count promo.
    """
    result = await db.execute(
        select(PackageOrder).where(PackageOrder.transaction_id == transaction_id)
    )
    order = result.scalar_one_or_none()
    if not order:
        return False
    if order.status == "active":
        return True

    now = _utcnow()
    order.active_at = now
    order.expires_at = now + timedelta(hours=order.duration_hours)
    order.status = "active"

    if order.is_upgrade:
        await db.execute(
            update(PackageOrder)
            .where(
                PackageOrder.user_id == order.user_id,
                PackageOrder.tier == "basic",
                PackageOrder.status == "active",
            )
            .values(status="upgraded", expires_at=now)
        )

    if order.promo_id:
        await db.execute(
            update(Promo).where(Promo.id == order.promo_id)
            .values(used_count=Promo.used_count + 1)
        )

    await db.commit()
    return True

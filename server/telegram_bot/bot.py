import logging
from datetime import datetime
from html import escape
from typing import Optional

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, filters,
)

import models  # noqa: F401 — trigger SQLAlchemy table registration
from config import config
from database import AsyncSessionLocal, init_db
from messages import *
from services import (
    register_or_login, get_user_by_telegram_id,
    start_proxy, stop_proxy, get_proxy_status,
    get_user_usage_summary, claim_free_booster,
    get_available_packages, create_payment, verify_payment,
    get_all_users, get_user_detail, toggle_ban,
    get_system_stats, get_all_fuel_accounts,
    add_fuel_account, delete_fuel_account,
    seed_default_models, seed_default_limit_config,
    seed_default_booster_packages, seed_default_donate_packages,
    get_user_devices,
    get_or_create_api_key, get_user_license_info,
    reset_user_devices, get_or_create_license,
    quote_checkout, quote_upgrade,
    create_donate_payment, create_upgrade_payment,
)

logger = logging.getLogger("llmora-bot.bot")


# ── Guard ──────────────────────────────────────────────────────────────

async def _resolve_user(update: Update) -> Optional["models.User"]:
    u = update.effective_user
    if not u:
        return None
    async with AsyncSessionLocal() as db:
        user = await get_user_by_telegram_id(u.id, db)
        if not user or user.is_banned:
            return None
        return user


def _escape_md(text: str) -> str:
    """Escape underscore untuk Telegram Markdown agar command seperti proxy_config tidak rusak."""
    return text.replace("_", "\\_")


async def _reply(update: Update, text: str, **kwargs):
    msg = update.effective_message
    if msg:
        if kwargs.get("parse_mode") in ("Markdown", "MarkdownV2"):
            text = _escape_md(text)
        await msg.reply_text(text, **kwargs)


def _main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📊 Status"), KeyboardButton("💳 Beli Paket")],
            [KeyboardButton("⬆️ Upgrade"), KeyboardButton("🚀 Booster")],
            [KeyboardButton("📜 Lisensi"), KeyboardButton("❓ Bantuan")],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Pilih menu atau ketik perintah…",
    )


def _admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        u = update.effective_user
        if not u or u.id not in config.ADMIN_IDS:
            await _reply(update, "⛔ Akses ditolak. Hanya admin.")
            return
        return await func(update, context)
    return wrapper


# ── Handlers ───────────────────────────────────────────────────────────

async def _get_tid(update: Update) -> int | None:
    u = update.effective_user
    return u.id if u else None


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u:
        return
    await _reply(
        update,
        f"👋 Selamat datang, @{escape(u.username or 'user')}!\n\n"
        "Pilih menu di bawah untuk mulai.",
        reply_markup=_main_menu_kb(),
    )


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _reply(
        update,
        "📋 Menu utama\n\nPilih fitur yang ingin kamu gunakan:",
        reply_markup=_main_menu_kb(),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = HELP_TEXT.format(max_devices=config.MAX_DEVICES_PER_USER)
    await _reply(update, msg, parse_mode="Markdown")


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u:
        return
    tid = u.id
    username = u.username or ""

    async with AsyncSessionLocal() as db:
        result = await register_or_login(tid, username, "", db)
        # License Key GRATIS: langsung dibuat & diaktifkan saat login.
        if result["success"] and result.get("user"):
            await get_or_create_license(result["user"].id, db)

    if not result["success"]:
        reason_map = {
            "banned": "🚫 Akun kamu telah di-ban. Hubungi admin.",
            "max_devices": "⚠️ Gagal login. Hubungi admin.",
        }
        await _reply(update,
            reason_map.get(result["reason"], "❌ Login gagal."),
        )
        return

    await _reply(update, LOGIN_SUCCESS, parse_mode="Markdown")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        summary = await get_user_usage_summary(user.id, db)
    proxy = get_proxy_status()

    msg = USAGE_STATUS.format(
        session_num=summary["session_num"],
        duration_used=summary["duration_used"],
        duration_limit=summary["duration_limit"],
        tokens_used=summary["tokens_used"],
        tokens_limit=summary["tokens_limit"],
        tokens_remaining=summary["tokens_remaining"],
        boosters_active=summary["active_boosters"],
        next_session_limit=summary["next_tier_text"],
    )
    msg += f"\n\n🌐 Proxy: {'🟢 Berjalan' if proxy['running'] else '🔴 Berhenti'}"
    await _reply(update, msg, parse_mode="Markdown")


async def cmd_api_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        api_key = await get_or_create_api_key(user.id, db)

    if not api_key:
        await _reply(update, "❌ Gagal mendapatkan API key.")
        return

    base_url = config.PROXY_PUBLIC_URL
    msg = API_KEY_INSTRUCTIONS.format(api_key=api_key, base_url=base_url)
    await _reply(update, msg, parse_mode="Markdown")


async def cmd_my_license(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        # License GRATIS untuk semua user — buat otomatis kalau belum ada.
        await get_or_create_license(user.id, db)
        info = await get_user_license_info(user.id, db)

    if not info["license_key"]:
        # Sangat jarang terjadi (mis. gagal commit) — beri pesan informatif.
        await _reply(update, NO_LICENSE, parse_mode="Markdown")
        return

    status = "✅ Aktif" if info["license_is_active"] else "❌ Tidak aktif"
    await _reply(update, LICENSE_INFO.format(
        license_key=info["license_key"],
        status=status,
        device_count=info["device_count"],
        max_devices=info["max_devices"],
    ), parse_mode="Markdown")


async def cmd_devices(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        info = await get_user_license_info(user.id, db)
        devices = await get_user_devices(user.id, db)

    if info["device_count"] == 0:
        await _reply(update, DEVICE_EMPTY)
        return

    current_week = int(datetime.now().timestamp() / 604800)
    if info["device_reset_week"] != current_week:
        resets_remaining = 2
    else:
        resets_remaining = 2 - info["device_reset_count"]

    dev_lines = []
    for i, d in enumerate(devices, 1):
        hwid_short = d.hwid_hash[:16] if d.hwid_hash else "?"
        label = d.label or f"Device {i}"
        last_seen = d.last_seen.strftime("%d/%m %H:%M") if d.last_seen else "-"
        dev_lines.append(f"  {i}. `{hwid_short}...` — {label} (terakhir: {last_seen})")

    await _reply(update, DEVICE_LIST.format(
        device_list="\n".join(dev_lines),
        resets_remaining=max(0, resets_remaining),
    ), parse_mode="Markdown")


async def cmd_reset_device(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        info = await get_user_license_info(user.id, db)
        if info["device_count"] == 0:
            await _reply(update, "📱 Belum ada perangkat terdaftar.")
            return

        current_week = int(datetime.now().timestamp() / 604800)
        if info["device_reset_week"] != current_week:
            resets_remaining = 2
        else:
            resets_remaining = 2 - info["device_reset_count"]

        if info["device_reset_count"] >= 2 and info["device_reset_week"] == current_week:
            await _reply(update, DEVICE_RESET_LIMIT)
            return

        await _reply(update, DEVICE_RESET_CONFIRM.format(
            device_count=info["device_count"],
            resets_remaining=max(0, resets_remaining),
        ), parse_mode="Markdown")


async def cmd_reset_device_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        result = await reset_user_devices(user.id, db)

    if result["success"]:
        await _reply(update, DEVICE_RESET_OK)
    else:
        await _reply(update, result.get("reason", "Gagal reset device."))


@_admin_only
async def cmd_admin_reset_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await _reply(update, "Gunakan: /admin_reset_user <telegram_id>")
        return

    try:
        target_id = int(args[0])
    except ValueError:
        await _reply(update, "❌ Telegram ID harus berupa angka.")
        return

    from services import admin_reset_user_devices
    async with AsyncSessionLocal() as db:
        result = await admin_reset_user_devices(target_id, db)

    if result["success"]:
        await _reply(update, f"✅ Semua perangkat user `{target_id}` berhasil direset.", parse_mode="Markdown")
    else:
        await _reply(update, result.get("reason", "❌ Gagal reset device user."))


@_admin_only
async def cmd_proxy_start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    result = await start_proxy(config.PROXY_DEFAULT_HOST, config.PROXY_DEFAULT_PORT)
    if result["success"]:
        await _reply(update, 
            PROXY_STARTED.format(base_url=result["base_url"]),
            parse_mode="Markdown",
        )
    else:
        await _reply(update, 
            PROXY_ERROR.format(error=result.get("error", "Unknown"), port=config.PROXY_DEFAULT_PORT),
            parse_mode="Markdown",
        )


@_admin_only
async def cmd_proxy_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await stop_proxy()
    if result["success"]:
        await _reply(update, PROXY_STOPPED, parse_mode="Markdown")
    else:
        await _reply(update, 
            f"⚠️ {result.get('error', 'Proxy tidak berjalan')}"
        )


@_admin_only
async def cmd_proxy_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    args = context.args
    if not args or len(args) < 2:
        host = config.PROXY_DEFAULT_HOST
        port = config.PROXY_DEFAULT_PORT
        msg = PROXY_STATUS.format(
            status="berjalan" if get_proxy_status()["running"] else "berhenti",
            host=host,
            port=port,
            base_url=f"http://{host}:{port}",
        )
        await _reply(update, msg, parse_mode="Markdown")
        return

    host = args[0].strip()
    try:
        port = int(args[1].strip())
        if not (1024 <= port <= 65535):
            raise ValueError
    except ValueError:
        await _reply(update, "⚠️ Port harus angka antara 1024-65535.")
        return

    async with AsyncSessionLocal() as db:
        from models import UserProxyConfig
        from sqlalchemy import select
        result = await db.execute(
            select(UserProxyConfig).where(UserProxyConfig.user_id == user.id)
        )
        pcfg = result.scalar_one_or_none()
        if pcfg:
            pcfg.host = host
            pcfg.port = port
        else:
            db.add(UserProxyConfig(user_id=user.id, host=host, port=port))
        await db.commit()

    await _reply(update, 
        f"✅ Konfigurasi proxy disimpan:\n"
        f"Host: `{host}`\nPort: `{port}`\n\n"
        f"Gunakan /admin_proxy_start untuk memulai.",
        parse_mode="Markdown",
    )


async def cmd_claim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        result = await claim_free_booster(user.id, db)

    if result["success"]:
        await _reply(update, 
            BOOSTER_CLAIM_SUCCESS.format(remaining=result["remaining"]),
            parse_mode="Markdown",
        )
    else:
        await _reply(update, BOOSTER_CLAIM_EMPTY, parse_mode="Markdown")


async def cmd_buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        packages = await get_available_packages(db)

    if context.args:
        pkg_name = context.args[0].lower()
        async with AsyncSessionLocal() as db:
            result = await create_payment(user.id, pkg_name, db)
        if result["success"]:
            txn = result["transaction"]
            qris_url = result.get("qris_url", "")
            total_amount = result.get("total_amount", str(txn.amount))

            msg = QRIS_PAYMENT_CREATED.format(
                package=pkg_name,
                amount=txn.amount,
                total_amount=total_amount,
                reference=txn.reference,
                expired_at=result.get("expired_at", "60 menit"),
            )

            chat = update.effective_chat
            if qris_url and chat:
                try:
                    await context.bot.send_photo(
                        chat_id=chat.id,
                        photo=qris_url,
                        caption=msg,
                        parse_mode="Markdown",
                    )
                except Exception as e:
                    logger.warning("Gagal kirim QR photo: %s", e)
                    await _reply(update, msg + f"\n\nQR: {qris_url}", parse_mode="Markdown")
            else:
                await _reply(update, msg, parse_mode="Markdown")
        else:
            reason = result.get("reason", "")
            if reason == "invalid_package":
                await _reply(update, 
                    f"❌ Paket `{pkg_name}` tidak tersedia.\n"
                    "Gunakan /buy untuk melihat daftar paket.",
                    parse_mode="Markdown",
                )
            else:
                await _reply(update, 
                    f"❌ Gagal buat pembayaran: {result.get('error', 'Unknown error')}",
                )
        return

    if not packages:
        await _reply(update, "📦 Belum ada paket booster tersedia.")
        return

    pkg_satuan = next((p for p in packages if p.type == "satuan"), None)
    pkg_daily = next((p for p in packages if p.type == "daily"), None)
    pkg_weekly = next((p for p in packages if p.type == "weekly"), None)

    price_satuan = int(pkg_satuan.price) if pkg_satuan else 0
    price_daily = int(pkg_daily.price) if pkg_daily else 0
    price_weekly = int(pkg_weekly.price) if pkg_weekly else 0
    token_bonus = int(pkg_satuan.token_bonus_pct) if pkg_satuan else 50

    msg = PACKAGE_LIST.format(
        satuan="✅" if pkg_satuan else "❌",
        daily="✅" if pkg_daily else "❌",
        weekly="✅" if pkg_weekly else "❌",
        price_satuan=price_satuan,
        price_daily=price_daily,
        price_weekly=price_weekly,
        token_bonus=token_bonus,
    )
    await _reply(update, msg, parse_mode="Markdown")


async def cmd_boosters(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        from models import Booster
        from sqlalchemy import select
        result = await db.execute(
            select(Booster).where(
                Booster.user_id == user.id,
                Booster.status == "active",
            )
        )
        active_boosters = list(result.scalars().all())
        packages = await get_available_packages(db)

    active_lines = "\n".join(
        f"• {b.booster_type}" for b in active_boosters
    ) or "Tidak ada booster aktif"

    pkg_lines = "\n".join(
        f"• `{p.name}` — Rp{int(p.price):,}" for p in packages
    ) or "Tidak ada paket"

    await _reply(update, 
        BOOSTER_LIST.format(
            active_boosters=active_lines,
            packages=pkg_lines,
            free_remaining=user.free_booster_remaining,
        ),
        parse_mode="Markdown",
    )


async def cmd_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await _reply(update, 
            "Gunakan: `/payment <referensi>`\n"
            "Contoh: `/payment INV-123`",
            parse_mode="Markdown",
        )
        return

    ref = args[0].strip()
    async with AsyncSessionLocal() as db:
        result = await verify_payment(ref, db)

    if result["success"]:
        txn = result.get("transaction")
        pkg_name = txn.package_name if txn else "..."
        await _reply(update, PAYMENT_SUCCESS.format(package=pkg_name), parse_mode="Markdown")
    else:
        reason = result.get("reason", "")
        status = result.get("status", "unknown")
        if reason == "not_found":
            await _reply(update, f"❌ Transaksi `{ref}` tidak ditemukan.")
        elif reason == "expired":
            await _reply(update, 
                f"⏰ *Pembayaran Kadaluwarsa*\n\n"
                f"Transaksi `{ref}` sudah expired.\n"
                "Silakan buat pembayaran baru dengan /buy",
                parse_mode="Markdown",
            )
        elif reason == "gateway_error":
            await _reply(update, 
                f"⚠️ Gagal cek status: {result.get('error', 'Unknown error')}",
            )
        else:
            await _reply(update, 
                f"⏳ *Pembayaran Belum Lunas*\n\n"
                f"Status: `{status}`\n"
                f"Referensi: `{ref}`\n\n"
                "Scan QRIS dan bayar, lalu cek lagi nanti.",
                parse_mode="Markdown",
            )


# ── Admin Handlers ─────────────────────────────────────────────────────

@_admin_only
async def cmd_admin_forcepay(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Force pay — untuk testing, tandai transaksi sebagai lunas tanpa bayar beneran."""
    args = context.args
    if not args:
        await _reply(update, "Gunakan: `/admin_forcepay <referensi>`", parse_mode="Markdown")
        return
    ref = args[0].strip()
    async with AsyncSessionLocal() as db:
        from models import Booster, Transaction, _utcnow
        from sqlalchemy import select
        txn_result = await db.execute(
            select(Transaction).where(Transaction.reference == ref)
        )
        txn = txn_result.scalar_one_or_none()
        if not txn:
            await _reply(update, f"❌ Transaksi `{ref}` tidak ditemukan.")
            return
        if txn.status == "paid":
            await _reply(update, f"⚠️ Transaksi `{ref}` sudah lunas sebelumnya.")
            return
        txn.status = "paid"
        txn.paid_at = _utcnow()
        booster = Booster(
            user_id=txn.user_id,
            booster_type=f"paid_{txn.package_name}",
        )
        db.add(booster)
        await db.commit()
    await _reply(update,
        f"✅ *Force Pay Berhasil!*\n\n"
        f"Referensi: `{ref}`\n"
        f"Paket: `{txn.package_name}`\n"
        f"Booster sudah diberikan ke user.",
        parse_mode="Markdown",
    )


@_admin_only
async def cmd_admin_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    async with AsyncSessionLocal() as db:
        users = await get_all_users(db)
    if not users:
        await _reply(update, "📭 Belum ada user terdaftar.")
        return
    lines = ["👥 *Daftar User:*\n"]
    for u in users:
        marker = "🚫" if u.is_banned else ("⭐" if u.is_admin else "👤")
        lines.append(f"{marker} `{u.telegram_id}` @{escape(u.telegram_username or '-')} "
                     f"(devices: {len(u.devices) if hasattr(u, 'devices') else '?'})")
    await _reply(update, "\n".join(lines), parse_mode="Markdown")


@_admin_only
async def cmd_admin_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await _reply(update, "Gunakan: `/admin_user <telegram_id>`")
        return
    try:
        tid = int(args[0])
    except ValueError:
        await _reply(update, "ID harus angka.")
        return
    async with AsyncSessionLocal() as db:
        detail = await get_user_detail(tid, db)
    if not detail:
        await _reply(update, f"User `{tid}` tidak ditemukan.")
        return
    u = detail["user"]
    status = "✅ Aktif" if (u.is_active and not u.is_banned) else ("🚫 Banned" if u.is_banned else "❌ Nonaktif")
    await _reply(update, 
        ADMIN_USER_DETAIL.format(
            telegram_id=u.telegram_id,
            username=escape(u.telegram_username or "-"),
            status=status,
            is_admin="✅ Ya" if u.is_admin else "❌ Tidak",
            device_count=detail["device_count"],
            session_count=detail["session_count"],
            free_boosters=u.free_booster_remaining,
            txn_count=detail["txn_count"],
            created_at=u.created_at.strftime("%Y-%m-%d %H:%M") if u.created_at else "-",
            last_login=u.last_login.strftime("%Y-%m-%d %H:%M") if u.last_login else "-",
        ),
        parse_mode="Markdown",
    )


@_admin_only
async def cmd_admin_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await _reply(update, "Gunakan: `/admin_ban <telegram_id>`")
        return
    try:
        tid = int(args[0])
    except ValueError:
        await _reply(update, "ID harus angka.")
        return
    async with AsyncSessionLocal() as db:
        ok = await toggle_ban(tid, True, db)
    await _reply(update, 
        f"✅ User `{tid}` telah di-ban." if ok else f"❌ User `{tid}` tidak ditemukan."
    )


@_admin_only
async def cmd_admin_unban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await _reply(update, "Gunakan: `/admin_unban <telegram_id>`")
        return
    try:
        tid = int(args[0])
    except ValueError:
        await _reply(update, "ID harus angka.")
        return
    async with AsyncSessionLocal() as db:
        ok = await toggle_ban(tid, False, db)
    await _reply(update, 
        f"✅ User `{tid}` telah di-unban." if ok else f"❌ User `{tid}` tidak ditemukan."
    )


@_admin_only
async def cmd_admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    async with AsyncSessionLocal() as db:
        stats = await get_system_stats(db)
    await _reply(update, 
        STATS_REPORT.format(**stats),
        parse_mode="Markdown",
    )


@_admin_only
async def cmd_admin_fuel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    async with AsyncSessionLocal() as db:
        accounts = await get_all_fuel_accounts(db)
    if not accounts:
        await _reply(update, "⛽ Belum ada akun bahan bakar.")
        return
    lines = ["⛽ *Akun Bahan Bakar (Fuel):*\n"]
    for a in accounts:
        marker = "✅" if a.is_active else "❌"
        lines.append(f"{marker} `{a.id}` `{escape(a.email)}` — quota: {a.quota_remaining or 'unknown'}")
    await _reply(update, "\n".join(lines), parse_mode="Markdown")


@_admin_only
async def cmd_admin_fuel_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args or "|" not in " ".join(args):
        await _reply(update, "Gunakan: `/admin_fuel_add email|password`")
        return
    text = " ".join(args)
    email, password = text.split("|", 1)
    async with AsyncSessionLocal() as db:
        result = await add_fuel_account(email.strip(), password.strip(), db)
    if result["success"]:
        await _reply(update, 
            f"✅ Akun `{escape(email.strip())}` ditambahkan."
        )
    else:
        await _reply(update, 
            f"❌ {escape(result.get('reason', 'Gagal'))}"
        )


@_admin_only
async def cmd_admin_fuel_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await _reply(update, "Gunakan: `/admin_fuel_del <id>`")
        return
    try:
        aid = int(args[0])
    except ValueError:
        await _reply(update, "ID harus angka.")
        return
    async with AsyncSessionLocal() as db:
        ok = await delete_fuel_account(aid, db)
    await _reply(update, 
        f"✅ Akun fuel `{aid}` dihapus." if ok else f"❌ Akun `{aid}` tidak ditemukan."
    )


@_admin_only
async def cmd_admin_models(update: Update, context: ContextTypes.DEFAULT_TYPE):
    async with AsyncSessionLocal() as db:
        from services import get_all_models
        models = await get_all_models(db)
    if not models:
        await _reply(update, "🤖 Belum ada model terdaftar.")
        return
    lines = ["🤖 *Model Terdaftar:*\n"]
    for m in models:
        marker = "✅" if m.enabled else "❌"
        star = "⭐" if m.is_default else ""
        lines.append(f"{marker}{star} `{escape(m.display_name)}` → `{escape(m.upstream_id)}`")
    await _reply(update, "\n".join(lines), parse_mode="Markdown")


@_admin_only
async def cmd_admin_model_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args or len(args) < 2:
        await _reply(update, 
            "Gunakan: `/admin_model_add <display_name> <upstream_id>`"
        )
        return
    name = args[0]
    upstream = " ".join(args[1:])
    async with AsyncSessionLocal() as db:
        from services import add_model
        model = await add_model(name, upstream, db)
    await _reply(update, 
        f"✅ Model `{escape(model.display_name)}` ditambahkan.\n"
        f"Upstream: `{escape(model.upstream_id)}`"
    )


@_admin_only
async def cmd_admin_limit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    async with AsyncSessionLocal() as db:
        from models import LimitConfig
        from sqlalchemy import select
        result = await db.execute(select(LimitConfig).order_by(LimitConfig.session_from))
        tiers = list(result.scalars().all())
    if not tiers:
        await _reply(update, "⚙️ Belum ada konfigurasi limit.")
        return
    lines = ["⚙️ *Konfigurasi Limit (Berjenjang):*\n"]
    for t in tiers:
        dur = f"{t.duration_seconds//3600}j" if t.duration_seconds >= 3600 else f"{t.duration_seconds//60}m"
        lines.append(f"• Sesi {t.session_from}-{t.session_to}: {dur}, token {t.token_limit_pct}%")
    await _reply(update, "\n".join(lines), parse_mode="Markdown")


@_admin_only
async def cmd_admin_promos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    async with AsyncSessionLocal() as db:
        from services import list_promos
        promos = await list_promos(db)
    if not promos:
        await _reply(update, "🎟️ Belum ada promo.")
        return
    lines = ["🎟️ *Daftar Promo:*\n"]
    for p in promos:
        mark = "✅" if p.is_active else "❌"
        used = f"{p.used_count}/{p.usage_limit}" if p.usage_limit else str(p.used_count)
        lines.append(
            f"{mark} `{escape(p.code)}` — {escape(p.discount_type)} {p.discount_value} "
            f"({escape(p.eligible_package)}) used={used}"
        )
    await _reply(update, "\n".join(lines), parse_mode="Markdown")


@_admin_only
async def cmd_admin_promo_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args or len(args) < 3:
        await _reply(update,
            "Gunakan: `/admin_promo_add <kode> <percentage|nominal|bonus_duration|bonus_benefit> "
            "<nilai> [basic|pro|all] [usage_limit]`\n"
            "Contoh: `/admin_promo_add JUMAT20 percentage 20 all`",
            parse_mode="Markdown",
        )
        return
    code = args[0]
    dtype = args[1].lower()
    try:
        value = float(args[2])
    except ValueError:
        await _reply(update, "❌ Nilai diskon harus angka.")
        return
    eligible = args[3].lower() if len(args) > 3 else "all"
    usage_limit = None
    if len(args) > 4:
        try:
            usage_limit = int(args[4])
        except ValueError:
            await _reply(update, "❌ usage_limit harus angka.")
            return

    async with AsyncSessionLocal() as db:
        from services import create_promo
        result = await create_promo(
            code, dtype, value, db,
            eligible_package=eligible, usage_limit=usage_limit,
        )
    if not result.get("success"):
        reason = result.get("reason", "")
        msg = {
            "duplicate_code": f"❌ Kode `{code}` sudah ada.",
            "invalid_discount_type": "❌ discount_type tidak valid.",
            "invalid_eligible_package": "❌ eligible_package harus basic/pro/all.",
        }.get(reason, f"❌ Gagal: {reason}")
        await _reply(update, msg, parse_mode="Markdown")
        return
    await _reply(update, f"✅ Promo `{escape(code)}` dibuat.", parse_mode="Markdown")


@_admin_only
async def cmd_admin_promo_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args or len(args) < 2 or args[1].lower() not in ("on", "off"):
        await _reply(update, "Gunakan: `/admin_promo_toggle <kode> <on|off>`", parse_mode="Markdown")
        return
    code = args[0]
    active = args[1].lower() == "on"
    async with AsyncSessionLocal() as db:
        from services import set_promo_active
        ok = await set_promo_active(code, active, db)
    if not ok:
        await _reply(update, f"❌ Promo `{escape(code)}` tidak ditemukan.", parse_mode="Markdown")
        return
    await _reply(update, f"✅ Promo `{escape(code)}` { 'diaktifkan' if active else 'dinonaktifkan' }.", parse_mode="Markdown")


# ── Donate Packages (Basic/Pro + upgrade) ──────────────────────────────

async def _send_qris(update, context, result: dict, package_label: str):
    """Kirim QR pembayaran (foto + caption) dari hasil create_*_payment."""
    txn = result["transaction"]
    msg = QRIS_PAYMENT_CREATED.format(
        package=package_label,
        amount=int(txn.amount),
        total_amount=result.get("total_amount", str(int(txn.amount))),
        reference=txn.reference,
        expired_at=result.get("expired_at", "60 menit"),
    )
    qris_url = result.get("qris_url", "")
    chat = update.effective_chat
    if qris_url and chat:
        try:
            await context.bot.send_photo(
                chat_id=chat.id, photo=qris_url, caption=msg, parse_mode="Markdown",
            )
            return
        except Exception as e:
            logger.warning("Gagal kirim QR photo: %s", e)
            await _reply(update, msg + f"\n\nQR: {qris_url}", parse_mode="Markdown")
            return
    await _reply(update, msg, parse_mode="Markdown")


async def cmd_donate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    args = context.args or []
    if not args:
        async with AsyncSessionLocal() as db:
            q_basic = await quote_checkout("basic", 1, "", db)
            q_pro = await quote_checkout("pro", 1, "", db)
        lines = ["📦 *Paket Donate (per hari, 24 jam, token unlimited):*\n"]
        if q_basic.get("success"):
            lines.append(f"• `basic` — Rp{int(q_basic['package_price']):,}/hari + admin Rp{int(q_basic['admin_fee']):,}")
        if q_pro.get("success"):
            lines.append(f"• `pro` — Rp{int(q_pro['package_price']):,}/hari + admin Rp{int(q_pro['admin_fee']):,}")
        lines.append("\nBeli: `/donate <basic|pro> <hari> [kode_promo]`")
        lines.append("Contoh: `/donate basic 3`")
        await _reply(update, "\n".join(lines), parse_mode="Markdown")
        return

    tier = args[0].lower()
    if tier not in ("basic", "pro"):
        await _reply(update, "❌ Tier harus `basic` atau `pro`.", parse_mode="Markdown")
        return
    try:
        days = int(args[1]) if len(args) > 1 else 1
    except ValueError:
        await _reply(update, "❌ Jumlah hari harus angka.", parse_mode="Markdown")
        return
    if days < 1:
        await _reply(update, "❌ Jumlah hari minimal 1.", parse_mode="Markdown")
        return
    promo_code = args[2].strip() if len(args) > 2 else ""

    async with AsyncSessionLocal() as db:
        result = await create_donate_payment(user.id, tier, days, promo_code, db)

    if not result.get("success"):
        reason = result.get("reason", "")
        if reason == "invalid_package":
            await _reply(update, f"❌ Paket `{tier}` tidak tersedia.", parse_mode="Markdown")
        elif reason == "gateway_error":
            await _reply(update, f"❌ Gagal buat pembayaran: {result.get('error', 'gateway error')}")
        else:
            await _reply(update, f"❌ Gagal: {reason}")
        return

    await _send_qris(update, context, result, f"{tier} {days} hari")


async def cmd_upgrade(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    args = context.args or []
    pro_days = 1
    if args:
        try:
            pro_days = int(args[0])
        except ValueError:
            await _reply(update, "❌ Jumlah hari harus angka.", parse_mode="Markdown")
            return
    promo_code = args[1].strip() if len(args) > 1 else ""

    async with AsyncSessionLocal() as db:
        quote = await quote_upgrade(user.id, pro_days, promo_code, db)
    if not quote.get("success"):
        reason = quote.get("reason", "")
        msg = {
            "no_active_order": "❌ Tidak ada paket Basic aktif untuk di-upgrade.",
            "not_basic": "❌ Upgrade hanya dari paket Basic yang aktif.",
            "order_not_active": "❌ Paket Basic belum aktif.",
            "invalid_days": "❌ Jumlah hari minimal 1.",
        }.get(reason, f"❌ Gagal: {reason}")
        await _reply(update, msg, parse_mode="Markdown")
        return

    async with AsyncSessionLocal() as db:
        result = await create_upgrade_payment(user.id, pro_days, promo_code, db)
    if not result.get("success"):
        await _reply(update, f"❌ Gagal buat pembayaran upgrade: {result.get('error', result.get('reason', 'error'))}")
        return

    await _send_qris(update, context, result, f"Upgrade Pro {pro_days} hari")


async def on_menu_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return

    await q.answer()
    data = q.data or ""
    if not data.startswith("menu:"):
        return

    action = data.split(":", 1)[1]
    handlers = {
        "status": cmd_status,
        "buy": cmd_buy,
        "upgrade": cmd_upgrade,
        "boosters": cmd_boosters,
        "claim": cmd_claim,
        "apikey": cmd_api_key,
        "license": cmd_my_license,
        "devices": cmd_devices,
        "help": cmd_help,
    }
    handler = handlers.get(action)
    if not handler:
        return

    context.args = []
    await handler(update, context)


# ── Fallback ───────────────────────────────────────────────────────────

async def cmd_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _reply(update, UNKNOWN_COMMAND, parse_mode="Markdown")


async def on_menu_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return

    txt = (update.message.text or "").strip()
    handlers = {
        "📊 Status": cmd_status,
        "💳 Beli Paket": cmd_buy,
        "⬆️ Upgrade": cmd_upgrade,
        "🚀 Booster": cmd_boosters,
        "📜 Lisensi": cmd_my_license,
        "❓ Bantuan": cmd_help,
    }
    handler = handlers.get(txt)
    if handler:
        context.args = []
        await handler(update, context)
        return

    await cmd_unknown(update, context)


# ── Bootstrap ──────────────────────────────────────────────────────────

async def post_init(application: Application):
    await init_db()
    async with AsyncSessionLocal() as db:
        await seed_default_models(db)
        await seed_default_limit_config(db)
        await seed_default_booster_packages(db)
        await seed_default_donate_packages(db)
    logger.info("Database siap dengan data default.")

    logger.info("Auto-start proxy di background task...")
    application.create_task(_auto_start_proxy())
    logger.info("Bot siap menerima perintah.")


async def _auto_start_proxy():
    try:
        result = await start_proxy(
            config.PROXY_DEFAULT_HOST, config.PROXY_DEFAULT_PORT
        )
        if result["success"]:
            logger.info(
                "Proxy auto-started pada %s:%s",
                result["host"], result["port"],
            )
        else:
            logger.warning(
                "Proxy auto-start: %s", result.get("error", "unknown")
            )
    except Exception as e:
        logger.warning("Proxy auto-start gagal: %s", e)


def build_app() -> Application:
    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("login", cmd_login))
    app.add_handler(CommandHandler("api_key", cmd_api_key))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("claim", cmd_claim))
    app.add_handler(CommandHandler("my_license", cmd_my_license))
    app.add_handler(CommandHandler("devices", cmd_devices))
    app.add_handler(CommandHandler("reset_device", cmd_reset_device))
    app.add_handler(CommandHandler("reset_device_confirm", cmd_reset_device_confirm))
    app.add_handler(CommandHandler("buy", cmd_buy))
    app.add_handler(CommandHandler("boosters", cmd_boosters))
    app.add_handler(CommandHandler("payment", cmd_payment))
    app.add_handler(CommandHandler("donate", cmd_donate))
    app.add_handler(CommandHandler("upgrade", cmd_upgrade))

    app.add_handler(CommandHandler("admin_users", cmd_admin_users))
    app.add_handler(CommandHandler("admin_user", cmd_admin_user))
    app.add_handler(CommandHandler("admin_ban", cmd_admin_ban))
    app.add_handler(CommandHandler("admin_unban", cmd_admin_unban))
    app.add_handler(CommandHandler("admin_stats", cmd_admin_stats))
    app.add_handler(CommandHandler("admin_fuel", cmd_admin_fuel))
    app.add_handler(CommandHandler("admin_fuel_add", cmd_admin_fuel_add))
    app.add_handler(CommandHandler("admin_fuel_del", cmd_admin_fuel_del))
    app.add_handler(CommandHandler("admin_models", cmd_admin_models))
    app.add_handler(CommandHandler("admin_model_add", cmd_admin_model_add))
    app.add_handler(CommandHandler("admin_proxy_start", cmd_proxy_start))
    app.add_handler(CommandHandler("admin_proxy_stop", cmd_proxy_stop))
    app.add_handler(CommandHandler("admin_proxy_config", cmd_proxy_config))
    app.add_handler(CommandHandler("admin_limit", cmd_admin_limit))
    app.add_handler(CommandHandler("admin_forcepay", cmd_admin_forcepay))
    app.add_handler(CommandHandler("admin_reset_user", cmd_admin_reset_user))
    app.add_handler(CommandHandler("admin_promos", cmd_admin_promos))
    app.add_handler(CommandHandler("admin_promo_add", cmd_admin_promo_add))
    app.add_handler(CommandHandler("admin_promo_toggle", cmd_admin_promo_toggle))

    app.add_handler(CallbackQueryHandler(on_menu_cb, pattern="^menu:"))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_menu_text))

    return app

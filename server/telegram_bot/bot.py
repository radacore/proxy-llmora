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

    tier = summary.get("package_tier")
    pkg_rem = summary.get("package_remaining_seconds", 0)
    if tier and pkg_rem > 0:
        hours = pkg_rem // 3600
        mins = (pkg_rem % 3600) // 60
        package_info = f"✅ {tier.upper()} (sisa {hours}j {mins}m)"
    elif tier:
        package_info = f"⏳ {tier.upper()} (kedaluwarsa)"
    else:
        package_info = "❌ Tidak ada paket aktif"

    msg = USAGE_STATUS.format(
        package_info=package_info,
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


# ── Buy / Boosters / Payment ───────────────────────────────────────────

async def cmd_buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        packages = await get_available_packages(db)

    if not packages:
        await _reply(update, "📭 Belum ada paket tersedia.")
        return

    lines = ["📦 *Paket Tersedia:*\n"]
    for p in packages:
        lines.append(f"• `{p.name}` — Rp{p.price:,}/hari ({p.description or '-'})")
    lines.append("\nBeli: `/donate <basic|pro> <hari> [kode_promo]`")
    await _reply(update, "\n".join(lines), parse_mode="Markdown")


async def cmd_boosters(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        summary = await get_user_usage_summary(user.id, db)

    boosters = summary.get("boosters", [])
    if not boosters:
        await _reply(update, "🚀 Kamu belum punya booster. Beli paket untuk mendapatkannya!")
        return

    lines = ["🚀 *Booster Aktif:*\n"]
    for b in boosters:
        lines.append(f"• `{b['type']}` — berlaku s/d {b['expires_at']}")
    await _reply(update, "\n".join(lines), parse_mode="Markdown")


async def cmd_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    args = context.args
    if not args:
        await _reply(update, "Gunakan: `/payment <referensi>`", parse_mode="Markdown")
        return

    ref = args[0].strip()
    async with AsyncSessionLocal() as db:
        result = await verify_payment(ref, db)

    if not result.get("success"):
        await _reply(update, f"❌ {result.get('reason', 'Pembayaran tidak ditemukan.')}")
        return

    await _reply(update, f"✅ Pembayaran `{ref}` sudah lunas!", parse_mode="Markdown")


async def cmd_check_payment_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Alias untuk /payment — cek status pembayaran."""
    await cmd_payment(update, context)


async def cmd_claim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await _resolve_user(update)
    if not user:
        await _reply(update, "🔐 Kamu belum login. Gunakan /login dulu.")
        return

    async with AsyncSessionLocal() as db:
        result = await claim_free_booster(user.id, db)

    if not result.get("success"):
        reason = result.get("reason", "")
        if reason == "already_claimed":
            await _reply(update, "⚠️ Kamu sudah claim booster gratis minggu ini.")
        else:
            await _reply(update, f"❌ Gagal claim: {reason}")
        return

    await _reply(update, "✅ Booster gratis berhasil di-claim! 🚀")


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

    app.add_handler(CallbackQueryHandler(on_menu_cb, pattern="^menu:"))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_menu_text))

    return app

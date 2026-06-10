"""
LLMora Proxy — Telegram Bot Controller
Start: python main.py
"""
import logging
import sys
import multiprocessing

from telegram import Update
from config import config
from bot import build_app
from webhook import run_webhook


def setup_logging():
    level = getattr(logging, config.LOG_LEVEL.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stdout,
    )


def main():
    setup_logging()
    logger = logging.getLogger("llmora-bot")

    if not config.TELEGRAM_BOT_TOKEN or config.TELEGRAM_BOT_TOKEN == "your_bot_token_here":
        logger.error("TELEGRAM_BOT_TOKEN belum diisi. Copy .env ke .env dan isi tokennya.")
        sys.exit(1)

    # Start webhook server di background process
    webhook_process = None
    if config.KLIKQRIS_API_KEY and config.KLIKQRIS_MERCHANT_ID:
        logger.info("Memulai Payment Webhook server di port %d...", config.PAYMENT_WEBHOOK_PORT)
        webhook_process = multiprocessing.Process(target=run_webhook, daemon=True)
        webhook_process.start()
        logger.info("Payment Webhook berjalan di port %d (PID %d)", config.PAYMENT_WEBHOOK_PORT, webhook_process.pid)
    else:
        logger.warning("KlikQRIS tidak dikonfigurasi, webhook tidak aktif.")

    logger.info("Memulai LLMora Bot...")
    app = build_app()

    logger.info(
        "Bot siap. Admin IDs: %s | Max devices/user: %d | Proxy: %s:%d",
        config.ADMIN_IDS,
        config.MAX_DEVICES_PER_USER,
        config.PROXY_DEFAULT_HOST,
        config.PROXY_DEFAULT_PORT,
    )

    try:
        app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
    finally:
        if webhook_process and webhook_process.is_alive():
            logger.info("Menghentikan webhook server...")
            webhook_process.terminate()
            webhook_process.join()


if __name__ == "__main__":
    main()

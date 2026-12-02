"""Entrypoint to run the Tally Telegram Bot."""

from __future__ import annotations

import logging

from backend.bot.telegram_bot import TallyTelegramBot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

if __name__ == "__main__":
    TallyTelegramBot().run_polling()

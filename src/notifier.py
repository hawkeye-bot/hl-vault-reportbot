import asyncio
import logging
import time
from datetime import datetime

from telegram import Bot

from src.config import settings

log = logging.getLogger(__name__)

# Belt-and-suspenders on top of the Bot's own (usually ~5s) request timeouts:
# if the underlying connection pool ever wedges (observed in practice - a
# connection stuck in CLOSE_WAIT can hang a send indefinitely regardless of
# the configured per-request timeouts), this guarantees the poll loop still
# gets control back instead of freezing forever.
SEND_TIMEOUT_SECONDS = 20


def _in_quiet_hours(now: datetime | None = None) -> bool:
    """True during the configured quiet-hours window (settings.quiet_hours_start
    to settings.quiet_hours_end, local time), when non-critical messages are
    held. Read live, so a /config change applies to the very next send."""
    hour = (now or datetime.now()).hour
    return hour >= settings.quiet_hours_start or hour < settings.quiet_hours_end


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str):
        self.bot = Bot(token=token)
        self.chat_id = chat_id
        self.last_sent_at: float = time.monotonic()

    async def send(self, message: str, reply_markup=None, force: bool = False) -> None:
        """Send a message, unless it's quiet hours (23:00-06:00) and this isn't
        a forced (critical) message."""
        if not force and _in_quiet_hours():
            return
        try:
            await asyncio.wait_for(
                self.bot.send_message(
                    chat_id=self.chat_id,
                    text=message,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                ),
                timeout=SEND_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            log.warning("Telegram send timed out after %ss, skipping", SEND_TIMEOUT_SECONDS)
            return
        self.last_sent_at = time.monotonic()

    async def send_photo(
        self,
        photo: bytes,
        caption: str = "",
        reply_markup=None,
        force: bool = False,
        caption_above: bool = False,
    ) -> None:
        """Send a photo, optionally with a caption, subject to the same
        quiet-hours and timeout handling as send(). `caption_above` puts the
        caption above the photo instead of Telegram's default of below."""
        if not force and _in_quiet_hours():
            return
        try:
            await asyncio.wait_for(
                self.bot.send_photo(
                    chat_id=self.chat_id,
                    photo=photo,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    show_caption_above_media=caption_above,
                ),
                timeout=SEND_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            log.warning("Telegram photo send timed out after %ss, skipping", SEND_TIMEOUT_SECONDS)
            return
        self.last_sent_at = time.monotonic()

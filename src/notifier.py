import asyncio
import logging
import time
from datetime import datetime

from telegram import Bot, ReplyKeyboardMarkup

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
    """Sends the automatic reports to settings.effective_report_chat_id -
    read on every send, so a /config change of the report chat applies to
    the very next message."""

    def __init__(self, token: str):
        self.bot = Bot(token=token)
        self.last_sent_at: float = time.monotonic()

    @property
    def chat_id(self) -> str:
        return settings.effective_report_chat_id

    def _markup(self, reply_markup):
        # Channels only support inline keyboards, so the persistent reply
        # keyboard is dropped when reports go to a separate (channel) chat.
        if isinstance(reply_markup, ReplyKeyboardMarkup) and settings.reports_separate:
            return None
        return reply_markup

    async def send(self, message: str, reply_markup=None, force: bool = False) -> bool:
        """Send a message, unless it's quiet hours (23:00-06:00) and this isn't
        a forced (critical) message. Returns whether it was sent."""
        if not force and _in_quiet_hours():
            return False
        try:
            await asyncio.wait_for(
                self.bot.send_message(
                    chat_id=self.chat_id,
                    text=message,
                    parse_mode="HTML",
                    reply_markup=self._markup(reply_markup),
                ),
                timeout=SEND_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            log.warning("Telegram send timed out after %ss, skipping", SEND_TIMEOUT_SECONDS)
            return False
        self.last_sent_at = time.monotonic()
        return True

    async def send_photo(
        self,
        photo: bytes,
        caption: str = "",
        reply_markup=None,
        force: bool = False,
        caption_above: bool = False,
    ) -> bool:
        """Send a photo, optionally with a caption, subject to the same
        quiet-hours and timeout handling as send(). `caption_above` puts the
        caption above the photo instead of Telegram's default of below.
        Returns whether it was sent."""
        if not force and _in_quiet_hours():
            return False
        try:
            await asyncio.wait_for(
                self.bot.send_photo(
                    chat_id=self.chat_id,
                    photo=photo,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=self._markup(reply_markup),
                    show_caption_above_media=caption_above,
                ),
                timeout=SEND_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            log.warning("Telegram photo send timed out after %ss, skipping", SEND_TIMEOUT_SECONDS)
            return False
        self.last_sent_at = time.monotonic()
        return True

import asyncio
import logging
import time
from datetime import datetime

from telegram import Bot, ReplyKeyboardMarkup

from src.config import TELEGRAM_CHAT_ID, settings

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
    """Sends the automatic reports to the private chat (TELEGRAM_CHAT_ID) and,
    when a separate report chat is set (settings.report_chat_id, e.g. a
    channel), to that one too. Targets are read on every send, so a /config
    change of the report chat applies to the very next message."""

    def __init__(self, token: str):
        self.bot = Bot(token=token)
        self.last_sent_at: float = time.monotonic()

    @staticmethod
    def _targets(to: str) -> list[str]:
        """`to`: "both" (private chat, plus the report chat if separate),
        "private" (private chat only) or "report" (report chat only)."""
        if to == "report":
            return [settings.effective_report_chat_id]
        targets = [TELEGRAM_CHAT_ID]
        if to == "both" and settings.reports_separate:
            targets.append(settings.effective_report_chat_id)
        return targets

    @staticmethod
    def _markup(chat_id: str, reply_markup):
        # Channels only support inline keyboards, so the persistent reply
        # keyboard is only attached to the private chat's copy.
        if isinstance(reply_markup, ReplyKeyboardMarkup) and chat_id != TELEGRAM_CHAT_ID:
            return None
        return reply_markup

    async def _deliver(self, what: str, send_one, to: str) -> bool:
        """Runs send_one(chat_id) for every target, each on its own timeout,
        so one chat failing doesn't stop the other from getting the message.
        Returns whether any target got it; if none did and one raised, that
        error is re-raised so callers' fallbacks (e.g. photo -> text) still
        kick in."""
        sent = False
        error: Exception | None = None
        for chat_id in self._targets(to):
            try:
                await asyncio.wait_for(send_one(chat_id), timeout=SEND_TIMEOUT_SECONDS)
                sent = True
            except asyncio.TimeoutError:
                log.warning(
                    "Telegram %s to %s timed out after %ss, skipping",
                    what, chat_id, SEND_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                log.warning("Telegram %s to %s failed: %s", what, chat_id, exc)
                error = error or exc
        if sent:
            self.last_sent_at = time.monotonic()
        elif error is not None:
            raise error
        return sent

    async def send(
        self, message: str, reply_markup=None, force: bool = False, to: str = "both"
    ) -> bool:
        """Send a message, unless it's quiet hours (23:00-06:00) and this isn't
        a forced (critical) message. `to` picks the targets (see _targets):
        "report" for /post_account, "private" for startup notices. Returns whether it was sent anywhere."""
        if not force and _in_quiet_hours():
            return False
        return await self._deliver(
            "send",
            lambda chat_id: self.bot.send_message(
                chat_id=chat_id,
                text=message,
                parse_mode="HTML",
                reply_markup=self._markup(chat_id, reply_markup),
            ),
            to,
        )

    async def send_photo(
        self,
        photo: bytes,
        caption: str = "",
        reply_markup=None,
        force: bool = False,
        caption_above: bool = False,
        to: str = "both",
    ) -> bool:
        """Send a photo, optionally with a caption, subject to the same
        quiet-hours, timeout and target handling as send(). `caption_above`
        puts the caption above the photo instead of Telegram's default of
        below. Returns whether it was sent anywhere."""
        if not force and _in_quiet_hours():
            return False
        return await self._deliver(
            "photo send",
            lambda chat_id: self.bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=caption,
                parse_mode="HTML",
                reply_markup=self._markup(chat_id, reply_markup),
                show_caption_above_media=caption_above,
            ),
            to,
        )

    async def send_document(
        self,
        document: bytes,
        filename: str,
        caption: str = "",
        reply_markup=None,
        force: bool = False,
        to: str = "both",
    ) -> bool:
        """Send a file (e.g. the performance report PDF), with the same
        quiet-hours, timeout and target handling as send(). Returns whether
        it was sent anywhere."""
        if not force and _in_quiet_hours():
            return False
        return await self._deliver(
            "document send",
            lambda chat_id: self.bot.send_document(
                chat_id=chat_id,
                document=document,
                filename=filename,
                caption=caption,
                parse_mode="HTML",
                reply_markup=self._markup(chat_id, reply_markup),
            ),
            to,
        )

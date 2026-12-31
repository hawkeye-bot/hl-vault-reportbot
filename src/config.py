import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "30"))
LIQUIDATION_WARN_THRESHOLD = float(os.getenv("LIQUIDATION_WARN_THRESHOLD", "0.1"))
# When the perps strategy started trading (YYYY-MM-DD, local time) - the
# performance report's "since start" and first month begin here. Empty means
# the last 90 days (see main.py's _performance_start_ms).
PERFORMANCE_START_DATE = os.getenv("PERFORMANCE_START_DATE", "").strip()

# Daily HYPE buy alert (main.py's _maybe_alert_hype_buy, src/hype_dca.py).
# settings.hype_base_usdc is the initial investment that's never spent; 0
# turns the alert off. Profit since the last HYPE buy is split:
# settings.hype_take_out_pct of it can buy HYPE, the rest stays in the wallet.
# Ladder: HYPE_DCA_BASE_AMOUNT USD a day within HYPE_DCA_STEP below
# HYPE_DCA_MAX_PRICE, doubling per further step down; nothing at or above it.
HYPE_DCA_MAX_PRICE = float(os.getenv("HYPE_DCA_MAX_PRICE", "95"))
HYPE_DCA_STEP = float(os.getenv("HYPE_DCA_STEP", "10"))
HYPE_DCA_BASE_AMOUNT = float(os.getenv("HYPE_DCA_BASE_AMOUNT", "10"))
# With a perps position open, the alert is only sent if unrealized PnL is
# better than -HYPE_DCA_MAX_DRAWDOWN of equity.
HYPE_DCA_MAX_DRAWDOWN = float(os.getenv("HYPE_DCA_MAX_DRAWDOWN", "0.001"))

# The perps bot's trailing take-profit (src/trailing.py). These mirror its live
# passivbot config and must be updated along with it: close_trailing_grid_ratio
# (0 turns the trailing TP rows off), total_wallet_exposure_limit / n_positions,
# close_trailing_threshold_pct and close_trailing_retracement_pct.
TRAILING_TP_GRID_RATIO = float(os.getenv("TRAILING_TP_GRID_RATIO", "-0.394"))
TRAILING_TP_EXPOSURE_LIMIT = float(os.getenv("TRAILING_TP_EXPOSURE_LIMIT", "1.25"))
TRAILING_TP_THRESHOLD = float(os.getenv("TRAILING_TP_THRESHOLD", "0.03"))
TRAILING_TP_RETRACEMENT = float(os.getenv("TRAILING_TP_RETRACEMENT", "0.033"))

# Page holding the perps bot's passivbot config, as raw text with the JSON in
# <pre> tags (a MediaWiki page with action=raw). Its live.approved_coins are
# the coins the delisting and news watches cover. Empty: every coin ever traded.
APPROVED_COINS_URL = os.getenv("APPROVED_COINS_URL", "").strip()

# Claude model that judges a coin's news (src/ai_news.py), run through Claude
# Code on the owner's subscription. Empty turns it off: keyword filter only.
AI_NEWS_MODEL = os.getenv("AI_NEWS_MODEL", "opus").strip()


@dataclass
class Settings:
    """Settings editable at runtime via /config. Read through the shared
    `settings` instance on every use (never copied into a local or a
    module-level constant), so a change made by /config takes effect
    without a restart. /config also writes each change to .env so it
    survives the next restart."""

    vault_address: str
    user_address: str
    heartbeat_interval_seconds: int
    heartbeat_fast_interval_seconds: int
    quiet_hours_start: int
    quiet_hours_end: int
    vault_tracking_enabled: bool
    perps_tracking_enabled: bool
    # Where the automatic reports (fills, warnings, heartbeats, startup
    # notice) go, e.g. a channel. Empty means TELEGRAM_CHAT_ID. Commands and
    # /config always stay in TELEGRAM_CHAT_ID.
    report_chat_id: str
    # Share (%) of the profit since the last HYPE buy that can be taken out
    # to buy HYPE; the rest stays in the perps wallet.
    hype_take_out_pct: int
    # The initial investment (USDC) that HYPE buys never dip into. Update it
    # after adding or withdrawing funds. 0 turns the HYPE buy alert off.
    hype_base_usdc: float

    @property
    def effective_report_chat_id(self) -> str:
        return self.report_chat_id or TELEGRAM_CHAT_ID

    @property
    def reports_separate(self) -> bool:
        return self.effective_report_chat_id != TELEGRAM_CHAT_ID


settings = Settings(
    vault_address=os.environ["VAULT_ADDRESS"],
    user_address=os.environ["USER_ADDRESS"],
    heartbeat_interval_seconds=int(os.getenv("HEARTBEAT_INTERVAL_SECONDS", "1800")),
    heartbeat_fast_interval_seconds=int(os.getenv("HEARTBEAT_FAST_INTERVAL_SECONDS", "900")),
    quiet_hours_start=int(os.getenv("QUIET_HOURS_START", "23")),
    quiet_hours_end=int(os.getenv("QUIET_HOURS_END", "6")),
    vault_tracking_enabled=_env_bool("VAULT_TRACKING_ENABLED", True),
    perps_tracking_enabled=_env_bool("PERPS_TRACKING_ENABLED", True),
    report_chat_id=os.getenv("TELEGRAM_REPORT_CHAT_ID", "").strip(),
    hype_take_out_pct=int(os.getenv("HYPE_DCA_TAKE_OUT_PCT", "50")),
    hype_base_usdc=float(os.getenv("HYPE_DCA_BASE_USDC", "0") or 0),
)

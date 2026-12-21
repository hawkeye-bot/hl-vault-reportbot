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
# the first point in the history where the account held real capital.
PERFORMANCE_START_DATE = os.getenv("PERFORMANCE_START_DATE", "").strip()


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
)

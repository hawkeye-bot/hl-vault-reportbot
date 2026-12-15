import os
from dotenv import load_dotenv

load_dotenv()


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
VAULT_ADDRESS = os.environ["VAULT_ADDRESS"]
USER_ADDRESS = os.environ["USER_ADDRESS"]
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "30"))
LIQUIDATION_WARN_THRESHOLD = float(os.getenv("LIQUIDATION_WARN_THRESHOLD", "0.1"))
HEARTBEAT_INTERVAL_SECONDS = int(os.getenv("HEARTBEAT_INTERVAL_SECONDS", "1800"))
HEARTBEAT_FAST_INTERVAL_SECONDS = int(os.getenv("HEARTBEAT_FAST_INTERVAL_SECONDS", "900"))
QUIET_HOURS_START = int(os.getenv("QUIET_HOURS_START", "23"))
QUIET_HOURS_END = int(os.getenv("QUIET_HOURS_END", "6"))
VAULT_TRACKING_ENABLED = _env_bool("VAULT_TRACKING_ENABLED", True)
PERPS_TRACKING_ENABLED = _env_bool("PERPS_TRACKING_ENABLED", True)

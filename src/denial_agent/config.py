"""Central configuration. Values come from environment variables / .env."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"

# Upload guard rails
MAX_UPLOAD_MB = 25
MAX_UPLOAD_ROWS = 100_000
MAX_XLSX_EXPANDED_MB = 300     # what an .xlsx may expand to once unzipped (zip-bomb guard)

SCHEMA_VERSION = "1.0"

ROLES = ("analyst", "reviewer", "admin")

APP_NAME = "Denial Intelligence"
DEFAULT_PROVIDER_NAME = "Your Health System"   # placeholder until an admin sets the real name
MAX_PROVIDER_NAME_LEN = 80

# AI explanations (M6). Off until an admin turns it on; credentials come from ANTHROPIC_API_KEY / .env or `ant auth login`.
AI_MODEL = os.environ.get("DENIAL_AI_MODEL", "claude-opus-5-5")
AI_SETTING_KEY = "ai_enabled"


def db_path() -> Path:
    raw = os.environ.get("DENIAL_DB_PATH")
    path = Path(raw) if raw else DATA_DIR / "denial_agent.db"
    if not path.is_absolute():
        path = ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def db_url() -> str:
    return "sqlite:///" + db_path().as_posix()


def cookie_key() -> str:
    """Secret for signing login cookies (env var, else a persisted random key)."""
    env = os.environ.get("AUTH_COOKIE_KEY")
    if env:
        return env
    key_file = DATA_DIR / ".cookie_key"
    if key_file.exists():
        return key_file.read_text(encoding="utf-8").strip()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(48)
    key_file.write_text(key, encoding="utf-8")
    try:
        os.chmod(key_file, 0o600)          # owner-only where the OS supports it (a no-op for group/other bits on Windows)
    except OSError:
        pass
    return key

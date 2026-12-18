"""Settings, read from environment variables or a local .env file.

The hotel key is never written in the code. Put it in .env (which git ignores)
or set HOTEL_API_KEY in your terminal.
"""
import os
from pathlib import Path

DEFAULT_BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"


def load_dotenv(path: str = ".env") -> None:
    """Tiny .env reader so we need no extra packages."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


class Config:
    def __init__(self) -> None:
        load_dotenv()
        env = os.environ.get
        self.base_url = env("HOTEL_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
        self.api_key = env("HOTEL_API_KEY", "").strip()
        # The API allows 5 requests a second. We stay under it so that you can
        # still make a few calls by hand while the program runs.
        self.max_rps = float(env("HOTEL_MAX_RPS", "4"))
        self.http_timeout = float(env("HOTEL_HTTP_TIMEOUT", "10"))
        self.state_file = env("HOTEL_STATE_FILE", "state.json")
        self.commands_file = env("HOTEL_COMMANDS_FILE", "commands.jsonl")
        self.log_file = env("HOTEL_LOG_FILE", "agent.log")
        self.cleaners = int(env("HOTEL_CLEANERS", "2"))
        # How far ahead (hotel minutes) we book a clean room for a guest.
        self.lookahead_min = int(env("HOTEL_LOOKAHEAD_MIN", "120"))

        # Optional AI service. Any one of these keys turns it on.
        self.llm_provider = env("LLM_PROVIDER", "").strip().lower()
        self.llm_model = env("LLM_MODEL", "").strip()
        self.llm_base_url = env("LLM_BASE_URL", "").strip()
        self.anthropic_key = env("ANTHROPIC_API_KEY", "").strip()
        self.openai_key = env("OPENAI_API_KEY", "").strip()
        self.gemini_key = (env("GEMINI_API_KEY", "") or env("GOOGLE_API_KEY", "")).strip()
        self.llm_timeout = float(env("LLM_TIMEOUT", "15"))

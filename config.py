"""Environment configuration.

Values can come from (in priority order):
  1. Real environment variables set in the Botkeep panel
  2. A `.env` file next to bot.py (copy `.env.example` to `.env` and fill it)
Panel variables always win; the .env file is only a fallback.
"""
import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent


def _load_dotenv() -> None:
    """Tiny .env loader (no extra dependency). Existing env vars win."""
    for candidate in (REPO_ROOT / ".env", Path.cwd() / ".env"):
        try:
            if not candidate.is_file():
                continue
            for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].lstrip()
                key, sep, value = line.partition("=")
                if not sep:
                    continue
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                if key:
                    os.environ.setdefault(key, value)
            return  # first .env found is enough
        except Exception:
            continue


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    owner_id: int | None
    port: int
    base_url: str            # public URL of this app, e.g. https://your-app.botkeep... (no trailing /)
    max_input_mb: int
    preview_timeout_sec: int
    sub_wait_sec: int
    encode_timeout_sec: int
    ffmpeg_threads: int
    work_dir: Path

    @property
    def max_input_bytes(self) -> int:
        return self.max_input_mb * 1024 * 1024

    @property
    def preview_base(self) -> str:
        return self.base_url.rstrip("/") if self.base_url else f"http://localhost:{self.port}"


def load_config() -> Config:
    _load_dotenv()
    missing = [n for n in ("API_ID", "API_HASH", "BOT_TOKEN") if not os.environ.get(n, "").strip()]
    if missing:
        raise SystemExit(
            "Missing required environment variables: " + ", ".join(missing) +
            "\nFix EITHER way: (1) add them in Botkeep's Environment Variables for this server, "
            "OR (2) create a .env file next to bot.py (copy .env.example -> .env, fill real values: "
            "API_ID/API_HASH from my.telegram.org, BOT_TOKEN from @BotFather). "
            "Then press Start again in Botkeep."
        )
    owner_raw = os.environ.get("OWNER_ID", "").strip()
    return Config(
        api_id=int(os.environ["API_ID"]),
        api_hash=os.environ["API_HASH"].strip(),
        bot_token=os.environ["BOT_TOKEN"].strip(),
        owner_id=int(owner_raw) if owner_raw.isdigit() or (owner_raw.startswith("-") and owner_raw[1:].isdigit()) else None,
        port=_int_env("PORT", 8080),
        base_url=os.environ.get("BASE_URL", "").strip(),
        max_input_mb=_int_env("MAX_INPUT_MB", 500),
        preview_timeout_sec=_int_env("PREVIEW_TIMEOUT_SEC", 900),
        sub_wait_sec=_int_env("SUB_WAIT_SEC", 300),
        encode_timeout_sec=_int_env("ENCODE_TIMEOUT_SEC", 7200),
        ffmpeg_threads=max(1, _int_env("FFMPEG_THREADS", 1)),
        work_dir=REPO_ROOT / "work",
    )

"""Environment configuration. Botkeep: set these in the app's env variables."""
import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent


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
    missing = [n for n in ("API_ID", "API_HASH", "BOT_TOKEN") if not os.environ.get(n, "").strip()]
    if missing:
        raise SystemExit(
            "Missing required environment variables: " + ", ".join(missing) +
            "\nCopy .env.example values into Botkeep's env settings (API_ID/API_HASH from my.telegram.org, "
            "BOT_TOKEN from @BotFather)."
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

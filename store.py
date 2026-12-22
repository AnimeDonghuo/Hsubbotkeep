"""Per-user settings, persisted to data/settings.json so they survive restarts."""
from __future__ import annotations

import json
import threading
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
SETTINGS_FILE = DATA_DIR / "settings.json"

DEFAULTS = {
    "quality": "auto",        # auto | high | fast
    "preset": "veryfast",     # ultrafast | superfast | faster | veryfast
    "font_pct": 5.0,          # default subtitle size, % of video height
    "margin_pct": 6.0,        # default distance from bottom, % of video height
    "font": "Liberation Sans",  # used for SRT/VTT (ASS keeps its own font; bundled in fonts/)
    "out_name": "output",     # output filename WITHOUT extension (.mp4 added automatically)
}

_KNOWN_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv", ".mpg", ".mpeg")


def sanitize_out_name(raw: str) -> tuple[str, bool]:
    """Clean a user-supplied output filename.

    Returns (name_without_extension, had_extension). The extension is never
    needed from the user — we always append `.mp4` ourselves — so if they
    typed one, we strip it and report that so the bot can tell them.
    """
    import re as _re
    name = (raw or "").strip().strip("`\"'")
    had_ext = False
    low = name.lower()
    for ext in _KNOWN_EXTS:
        if low.endswith(ext):
            name = name[: -len(ext)]
            had_ext = True
            break
    for ch in '< >:"/\\|?*'.replace(" ", ""):
        name = name.replace(ch, "_")
    name = _re.sub(r"[\x00-\x1f]", "_", name)
    name = _re.sub(r"\s+", "_", name).strip("._- ")
    name = name[:60].strip("._- ") or "output"
    return name, had_ext

_lock = threading.Lock()
_cache: dict[int, dict] | None = None


def _load() -> dict[int, dict]:
    global _cache
    if _cache is not None:
        return _cache
    _cache = {}
    try:
        if SETTINGS_FILE.exists():
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            for uid, vals in raw.items():
                _cache[int(uid)] = {**DEFAULTS, **vals}
    except Exception:
        _cache = {}
    return _cache


def get_settings(user_id: int) -> dict:
    with _lock:
        data = _load()
        if user_id not in data:
            data[user_id] = dict(DEFAULTS)
        return dict(data[user_id])


def set_setting(user_id: int, key: str, value) -> dict:
    with _lock:
        data = _load()
        cur = data.get(user_id, dict(DEFAULTS))
        cur[key] = value
        data[user_id] = cur
        _save(data)
        return dict(cur)


def _save(data: dict[int, dict]) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_FILE)
    except Exception:
        pass

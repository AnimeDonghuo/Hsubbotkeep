"""Media engine: ffmpeg resolution, probing, auto-quality decisions,
ASS style patching and the hardsub (burn-in) encode.

No Docker / no system ffmpeg required: the ffmpeg binary is resolved in
this order
  1. $FFMPEG_PATH
  2. system `ffmpeg` on PATH (only if it has the libass `subtitles` filter)
  3. imageio-ffmpeg (binary bundled in the PyPI wheel - works anywhere pip works)
  4. static-ffmpeg (downloads a static build at runtime)
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
FONTS_DIR = REPO_ROOT / "fonts"

COPY_AUDIO_CODECS = {"aac", "mp3", "opus", "flac", "vorbis", "ac3", "eac3", "pcm_s16le", "pcm_s24le"}

# Font families we actually bundle in fonts/ (libass scans that dir). When an
# ASS names a common proprietary font, map it to the bundled metric look-alike
# instead of letting fontconfig fall back to an arbitrary default (which is
# why outputs previously came out in "the bot's own font").
FONT_ALIASES = {
    "arial": "Liberation Sans",
    "helvetica": "Liberation Sans",
    "arial unicode ms": "Liberation Sans",
    "times new roman": "Liberation Serif",
    "times": "Liberation Serif",
    "courier new": "Liberation Mono",
    "courier": "Liberation Mono",
    "calibri": "Liberation Sans",
    "cambria": "Liberation Serif",
    "verdana": "DejaVu Sans",
    "tahoma": "DejaVu Sans",
    "trebuchet ms": "DejaVu Sans",
    "comic sans ms": "DejaVu Sans",
    "georgia": "DejaVu Serif",
    "garamond": "DejaVu Serif",
}


# ---------------------------------------------------------------- ffmpeg resolve
_cached_ffmpeg: str | None = None


def _has_libass(exe: str) -> bool:
    try:
        out = subprocess.run([exe, "-hide_banner", "-filters"],
                             capture_output=True, text=True, timeout=30)
        return " subtitles" in out.stdout and "libass" in (out.stdout + out.stderr)
    except Exception:
        return False


def resolve_ffmpeg() -> str:
    """Return path to an ffmpeg binary that has libass (subtitles/ass filters)."""
    global _cached_ffmpeg
    if _cached_ffmpeg:
        return _cached_ffmpeg

    candidates: list[str] = []
    env = os.environ.get("FFMPEG_PATH", "").strip()
    if env:
        candidates.append(env)
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        candidates.append(sys_ff)
    try:
        import imageio_ffmpeg  # bundled binary, ships libass + libx264
        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass

    for cand in candidates:
        if cand and Path(cand).exists() and _has_libass(cand):
            _cached_ffmpeg = cand
            return cand

    # Last resort: static-ffmpeg downloads a build at runtime (needs internet to github).
    try:
        from static_ffmpeg.run import get_or_fetch_platform_executables_else_raise
        ff, _fp = get_or_fetch_platform_executables_else_raise()
        if _has_libass(ff):
            _cached_ffmpeg = ff
            return ff
    except Exception:
        pass

    raise RuntimeError(
        "No ffmpeg with libass found. Install requirements (pip install -r requirements.txt) "
        "so imageio-ffmpeg provides one, or set FFMPEG_PATH to an ffmpeg built with --enable-libass."
    )


def resolve_ffprobe() -> str | None:
    env = os.environ.get("FFPROBE_PATH", "").strip()
    if env and Path(env).exists():
        return env
    return shutil.which("ffprobe")


# ---------------------------------------------------------------- probing
@dataclass
class VideoInfo:
    width: int
    height: int
    fps: float
    duration: float          # seconds
    video_codec: str
    audio_codec: str | None   # None = no audio stream
    video_bitrate_kbps: int
    size_bytes: int

    @property
    def size_mb(self) -> float:
        return self.size_bytes / (1024 * 1024)

    @property
    def resolution_str(self) -> str:
        return f"{self.width}x{self.height}"


def _parse_ffmpeg_stderr(err: str, size_bytes: int) -> VideoInfo:
    dur = 0.0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))

    vcodec, acodec = "", None
    width = height = 0
    fps = 25.0
    vbitrate = 0
    for line in err.splitlines():
        if " Video: " in line:
            after = line.split(" Video: ", 1)[1]
            vcodec = after.split(",")[0].strip().split("(")[0].strip()
            dm = re.search(r"(\d{2,5})x(\d{2,5})", after)
            if dm:
                width, height = int(dm.group(1)), int(dm.group(2))
            fm = re.search(r"([\d.]+)\s*fps", after) or re.search(r"([\d.]+)\s*tbr", after)
            if fm:
                try:
                    fps = float(fm.group(1))
                except ValueError:
                    pass
            bm = re.search(r"(\d+)\s*kb/s", after)
            if bm:
                vbitrate = int(bm.group(1))
        elif " Audio: " in line and acodec is None:
            after = line.split(" Audio: ", 1)[1]
            acodec = after.split(",")[0].strip().split("(")[0].strip()
    if width == 0 or height == 0:
        raise RuntimeError("Could not parse video resolution from ffmpeg output.")
    if vbitrate == 0 and dur > 0 and size_bytes > 0:
        vbitrate = int(size_bytes * 8 / dur / 1000)
    return VideoInfo(width, height, fps, dur, vcodec, acodec, vbitrate, size_bytes)


def probe(path: str | Path) -> VideoInfo:
    """Probe a video file. Uses ffprobe if available, else parses `ffmpeg -i`."""
    p = Path(path)
    size = p.stat().st_size
    ffprobe = resolve_ffprobe()
    if ffprobe:
        try:
            import json
            out = subprocess.run(
                [ffprobe, "-v", "quiet", "-print_format", "json",
                 "-show_format", "-show_streams", str(p)],
                capture_output=True, text=True, timeout=60)
            data = json.loads(out.stdout or "{}")
            v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
            a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
            if v:
                fps_raw = v.get("avg_frame_rate") or v.get("r_frame_rate") or "25/1"
                num, _, den = fps_raw.partition("/")
                fps = float(num) / float(den) if den and float(den) else float(num or 25)
                dur = float(data.get("format", {}).get("duration") or v.get("duration") or 0)
                vbr = int(v.get("bit_rate") or 0) // 1000
                if vbr == 0 and dur > 0:
                    vbr = int(size * 8 / dur / 1000)
                return VideoInfo(int(v["width"]), int(v["height"]), fps, dur,
                                 v.get("codec_name", ""), a.get("codec_name") if a else None,
                                 vbr, size)
        except Exception:
            pass  # fall back to ffmpeg -i parsing

    exe = resolve_ffmpeg()
    out = subprocess.run([exe, "-i", str(p)], capture_output=True, text=True, timeout=60)
    return _parse_ffmpeg_stderr(out.stderr or "", size)


# ---------------------------------------------------------------- auto quality
@dataclass
class EncodePlan:
    width: int
    height: int
    crf: int
    preset: str
    scale: bool
    note: str


def decide(info: VideoInfo, mode: str = "auto", preset: str = "veryfast") -> EncodePlan:
    """Pick the output size/quality that stays sharp without bloating or
    spending forever encoding on a small CPU. Never upscales."""
    w, h = info.width, info.height
    px = max(1, w * h * max(info.fps, 1.0))
    bpp = (info.video_bitrate_kbps * 1000) / px if info.video_bitrate_kbps else 0.1

    # CRF from source quality: clean sources get a low CRF (near-transparent),
    # already-compressed sources get a higher CRF so output doesn't balloon.
    if bpp >= 0.12:
        crf = 19
    elif bpp >= 0.07:
        crf = 21
    elif bpp >= 0.04:
        crf = 23
    else:
        crf = 25

    if mode == "high":
        target_h = h
        crf = max(17, crf - 2)
        note = "High · native resolution"
    elif mode == "fast":
        target_h = min(h, 480)
        crf = max(crf, 23)
        note = "Fast · capped at 480p"
    else:  # auto
        if h > 1000:  # 1080p+ -> 720p keeps it crisp, ~2.5x faster, much smaller
            target_h = 720 if info.video_bitrate_kbps >= 1800 else 480
            note = f"Auto · {h}p to {target_h}p (keeps quality, saves size/time)"
        elif h > 720:
            target_h = 720
            note = "Auto · capped at 720p"
        else:
            target_h = h
            note = "Auto · native resolution"

    scale = target_h < h
    out_h = max(2, target_h - (target_h % 2))
    out_w = int(round(w * out_h / h / 2) * 2) if scale else (w - (w % 2))
    out_w = max(2, out_w)
    return EncodePlan(out_w, out_h, crf, preset, scale, note)


# ---------------------------------------------------------------- ASS handling
def _convert_to_ass(src: Path, dst: Path) -> None:
    exe = resolve_ffmpeg()
    r = subprocess.run([exe, "-y", "-v", "error", "-i", str(src), str(dst)],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not dst.exists():
        raise RuntimeError(f"Subtitle conversion failed: {r.stderr.strip()[:200]}")


def convert_to_vtt(src: Path, dst: Path) -> None:
    """Convert any subtitle to WebVTT for the web preview player."""
    exe = resolve_ffmpeg()
    r = subprocess.run([exe, "-y", "-v", "error", "-i", str(src), str(dst)],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not dst.exists():
        raise RuntimeError(f"Preview subtitle conversion failed: {r.stderr.strip()[:200]}")


def patch_ass(text: str, out_w: int, out_h: int, font_px: int, margin_px: int,
              default_font: str, force_font: bool) -> str:
    """Rewrite PlayRes + every Style's Fontsize/MarginV/Alignment.

    Font name, colours, bold/italic, outline etc. stay exactly as authored
    (ASS keeps its own font/style); only size + vertical position are
    overridden by the user's preview sliders. PlayRes is set to the output
    resolution so font/margin pixels map 1:1 to real output pixels.
    """
    lines = text.splitlines()
    out: list[str] = []
    in_styles = False
    field_idx: dict[str, int] = {}
    has_playres_x = has_playres_y = False
    script_info_end = None  # index in `out` just after [Script Info] header

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            if stripped.lower().startswith("[v4+ styles]") or stripped.lower().startswith("[v4 styles]"):
                in_styles = True
            elif in_styles:
                in_styles = False
            if stripped.lower() == "[script info]":
                script_info_end = len(out)  # appended after this header line below

        if stripped.startswith("PlayResX:"):
            out.append(f"PlayResX: {out_w}")
            has_playres_x = True
            continue
        if stripped.startswith("PlayResY:"):
            out.append(f"PlayResY: {out_h}")
            has_playres_y = True
            continue

        if in_styles and stripped.lower().startswith("format:"):
            names = [n.strip() for n in stripped.split(":", 1)[1].split(",")]
            field_idx = {n.lower(): i for i, n in enumerate(names)}
            out.append(line)
            continue

        if in_styles and stripped.startswith("Style:") and field_idx:
            fields = stripped.split(":", 1)[1].split(",")
            # pad any short trailing fields
            need = max(field_idx.values()) + 1
            while len(fields) < need:
                fields.append("")
            def setf(key: str, val: str):
                i = field_idx.get(key)
                if i is not None and i < len(fields):
                    fields[i] = val
            fontname = fields[field_idx["fontname"]] if "fontname" in field_idx else ""
            if force_font or not fontname.strip() or fontname.strip().lower() == "default":
                setf("fontname", default_font)
            elif fontname.strip().lower() in FONT_ALIASES:
                setf("fontname", FONT_ALIASES[fontname.strip().lower()])
            setf("fontsize", str(font_px))
            setf("alignment", "2")          # bottom-center; MarginV = distance from bottom
            setf("marginv", str(margin_px))
            out.append("Style: " + ",".join(f.strip() for f in fields))
            continue

        out.append(line)

    if not (has_playres_x and has_playres_y) and script_info_end is not None:
        insert = []
        if not has_playres_x:
            insert.append(f"PlayResX: {out_w}")
        if not has_playres_y:
            insert.append(f"PlayResY: {out_h}")
        for j, extra in enumerate(insert):
            out.insert(script_info_end + 1 + j, extra)

    return "\n".join(out) + "\n"


def ass_style_defaults(text: str) -> tuple[float, float] | None:
    """(font_pct, margin_pct) authored in an ASS file's main style, as % of
    PlayResY. Used to initialise the preview sliders for ASS inputs so the
    preview starts from the file's own look (e.g. Arial 54 @1080 = 5.0%,
    MarginV 120 @1080 = 11.1%) instead of generic /settings defaults."""
    playres_y = 288.0  # libass default when PlayResY is absent
    styles: list[dict[str, str]] = []
    in_styles = False
    field_idx: dict[str, int] = {}
    for line in text.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith("["):
            in_styles = low.startswith("[v4+ styles]") or low.startswith("[v4 styles]")
            continue
        if low.startswith("playresy:"):
            try:
                playres_y = float(stripped.split(":", 1)[1].strip()) or playres_y
            except ValueError:
                pass
            continue
        if not in_styles:
            continue
        if low.startswith("format:"):
            names = [n.strip().lower() for n in stripped.split(":", 1)[1].split(",")]
            field_idx = {n: i for i, n in enumerate(names)}
            continue
        if stripped.startswith("Style:") and field_idx:
            fields = stripped.split(":", 1)[1].split(",")
            styles.append({k: (fields[i].strip() if i < len(fields) else "")
                           for k, i in field_idx.items()})
    if not styles or playres_y <= 0:
        return None
    style = next((st for st in styles if st.get("name", "").lower() == "default"), styles[0])
    try:
        font_pct = float(style.get("fontsize", "") or 0) / playres_y * 100.0
        margin_pct = float(style.get("marginv", "") or 0) / playres_y * 100.0
    except ValueError:
        return None
    if font_pct <= 0:
        return None
    return (min(12.0, max(2.0, font_pct)), min(45.0, max(0.0, margin_pct)))


def prepare_ass(sub_path: Path, workdir: Path, plan: EncodePlan,
                font_pct: float, margin_pct: float, default_font: str) -> Path:
    """Return path to a styled .ass ready to burn, applying the user's
    preview font-size / position (as % of output height)."""
    is_ass = sub_path.suffix.lower() in (".ass", ".ssa")
    styled = workdir / "styled.ass"
    if is_ass:
        text = sub_path.read_text(encoding="utf-8", errors="ignore")
    else:
        tmp = workdir / "_converted.ass"
        _convert_to_ass(sub_path, tmp)
        text = tmp.read_text(encoding="utf-8", errors="ignore")
    font_px = max(8, round(font_pct / 100.0 * plan.height))
    margin_px = max(0, round(margin_pct / 100.0 * plan.height))
    patched = patch_ass(text, plan.width, plan.height, font_px, margin_px,
                        default_font, force_font=not is_ass)
    styled.write_text(patched, encoding="utf-8")
    return styled


# ---------------------------------------------------------------- preview copy
_BROWSER_AUDIO = {"", "aac", "mp3", "opus", "vorbis"}


def needs_preview_copy(src: Path, info: VideoInfo) -> bool:
    """True if the browser <video> can't reliably play this file (MKV,
    HEVC, AC3 audio, AVI...) and a browser-ready copy must be prepared."""
    ext = Path(src).suffix.lower()
    v = (info.video_codec or "").lower()
    a = (info.audio_codec or "").lower()
    if a not in _BROWSER_AUDIO:
        return True
    if v == "h264" and ext in (".mp4", ".mov", ".m4v"):
        return False
    if v in ("vp8", "vp9") and ext == ".webm":
        return False
    if v == "av1" and ext in (".mp4", ".webm"):
        return False
    return True


def preview_needs_work(src: Path, info: VideoInfo, start: float = 0.0,
                       duration: float = 10.0) -> bool:
    """True if a trimmed/prepared preview file must be generated."""
    if start > 0.01:
        return True
    if info.duration and info.duration > duration + 0.5:
        return True
    return needs_preview_copy(src, info)


_VTT_TS_RE = r"\d{1,2}:\d{2}(?::\d{2})?\.\d{3}"


def _vtt_ts(s: str) -> float:
    """Parse WebVTT timestamp: HH:MM:SS.mmm or MM:SS.mmm (ffmpeg emits both)."""
    try:
        parts = s.strip().split(":")
        if len(parts) == 3:
            h, m, sec = parts
            return int(h) * 3600 + int(m) * 60 + float(sec)
        if len(parts) == 2:
            m, sec = parts
            return int(m) * 60 + float(sec)
    except Exception:
        pass
    return 0.0


def _fmt_vtt(t: float) -> str:
    t = max(0.0, t)
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    sec, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{sec:02d}.{ms:03d}"


def first_cue_start(vtt_path: Path) -> float | None:
    try:
        for line in Path(vtt_path).read_text(encoding="utf-8", errors="ignore").splitlines():
            if "-->" in line:
                times = re.findall(_VTT_TS_RE, line)
                if times:
                    return _vtt_ts(times[0])
    except Exception:
        pass
    return None


def shift_vtt(src: Path, dst: Path, offset: float) -> Path:
    """Rewrite VTT timestamps shifted by -offset (for a preview clip that
    starts mid-video), dropping cues that end before the clip."""
    text = Path(src).read_text(encoding="utf-8", errors="ignore")
    out = []
    for block in text.strip().split("\n\n"):
        lines = block.splitlines()
        ai = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ai is None:
            out.append(block)
            continue
        times = re.findall(_VTT_TS_RE, lines[ai])
        if len(times) < 2:
            out.append(block)
            continue
        start_t, end_t = _vtt_ts(times[0]), _vtt_ts(times[1])
        if end_t <= offset:
            continue
        settings = lines[ai].split(times[1], 1)[1] if times[1] in lines[ai] else ""
        lines[ai] = f"{_fmt_vtt(start_t - offset)} --> {_fmt_vtt(end_t - offset)}{settings}"
        out.append("\n".join(lines))
    Path(dst).write_text("\n\n".join(out) + "\n", encoding="utf-8")
    return Path(dst)


def make_preview_copy(src: Path, info: VideoInfo, workdir: Path, threads: int = 1,
                      start: float = 0.0, duration: float = 10.0) -> Path:
    """Return a short browser-playable preview clip (default: first 10s).

    Browsers often fail on long/full files (MKV/HEVC/AC3, huge bitrate
    through the host proxy), so the preview always uses a tiny clip:
      * window = [start, start+duration], default start=0, duration=10s
      * H.264 sources are remuxed (no re-encode, near-instant)
      * anything else gets a quick ultrafast transcode of just the window
    Returns the original file only when it is already short + browser-ready
    and the clip would start at 0 anyway.
    """
    src = Path(src)
    if not preview_needs_work(src, info, start, duration):
        return src
    exe = resolve_ffmpeg()
    dest = Path(workdir) / "preview.mp4"
    v = (info.video_codec or "").lower()
    a = (info.audio_codec or "").lower()
    if info.duration and start + duration > info.duration:
        duration = max(0.5, info.duration - start)

    def _run(cmd) -> bool:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
            return r.returncode == 0 and dest.exists() and dest.stat().st_size > 0
        except Exception:
            return False

    seek = ["-ss", f"{start:.3f}"] if start > 0.01 else []

    # Fast remux of just the window: keep H.264 video as-is.
    if v == "h264":
        cmd = [exe, "-y", "-v", "error"] + seek + ["-i", str(src), "-t", f"{duration:.3f}"]
        if a in ("aac", "mp3"):
            cmd += ["-c", "copy"]
        elif not a:
            cmd += ["-c:v", "copy", "-an"]
        else:
            cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "128k"]
        cmd += ["-movflags", "+faststart", str(dest)]
        if _run(cmd):
            return dest
        dest.unlink(missing_ok=True)

    # Transcode just the window (HEVC etc.): ultrafast, capped 720p.
    th = min(720, info.height)
    tw = max(2, int(round(info.width * th / max(1, info.height) / 2) * 2)) if th < info.height else info.width - (info.width % 2)
    cmd = [exe, "-y", "-v", "error"] + seek + ["-i", str(src), "-t", f"{duration:.3f}",
           "-vf", f"scale={tw}:{th}:flags=lanczos",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
           "-pix_fmt", "yuv420p", "-threads", str(max(1, threads))]
    cmd += ["-an"] if not a else ["-c:a", "aac", "-b:a", "96k"]
    cmd += ["-movflags", "+faststart", str(dest)]
    if _run(cmd):
        return dest
    raise RuntimeError("Could not prepare a browser preview copy of this video.")


def make_thumbnail(video: Path, workdir: Path) -> Path | None:
    """Extract a JPEG thumbnail (frame near the start) for send_video."""
    try:
        info = probe(video)
        at = info.duration * 0.1 if info.duration > 2 else max(0.0, info.duration / 2)
        dest = Path(workdir) / "thumb.jpg"
        exe = resolve_ffmpeg()
        r = subprocess.run([exe, "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(video),
                            "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "3", str(dest)],
                           capture_output=True, text=True, timeout=120)
        if r.returncode == 0 and dest.exists() and dest.stat().st_size > 0:
            return dest
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- burn-in
def _parse_time(s: str) -> float:
    try:
        h, m, sec = s.split(":")
        return int(h) * 3600 + int(m) * 60 + float(sec)
    except Exception:
        return 0.0


async def burn(video_path: Path, ass_path: Path, out_path: Path,
               plan: EncodePlan, info: VideoInfo,
               on_progress=None, threads: int = 1, timeout_sec: int = 7200,
               title: str | None = None) -> Path:
    """Hardsub: scale (if planned) + burn ASS + libx264 encode.

    Progress comes from ffmpeg's `-progress pipe:1` key=value blocks on
    stdout (newline-terminated, reliable). The old stderr `time=` parsing
    deadlocked on \r-terminated status lines — status sat at 0% for a
    whole encode. stderr is drained separately and kept for error reports.
    Runs with cwd=workdir and relative filenames so filter escaping is trivial.
    """
    import collections
    exe = resolve_ffmpeg()
    workdir = video_path.resolve().parent
    vin = video_path.resolve().name
    ain = ass_path.resolve().name
    oout = out_path.resolve().name

    filters = []
    if plan.scale:
        filters.append(f"scale={plan.width}:{plan.height}:flags=lanczos")
    fontsdir = str(FONTS_DIR).replace("\\", "/").replace(":", "\\:")
    filters.append(f"subtitles={ain}:fontsdir={fontsdir}")
    vf = ",".join(filters)

    cmd = [exe, "-y", "-v", "error", "-progress", "pipe:1", "-i", vin,
           "-vf", vf,
           "-c:v", "libx264", "-preset", plan.preset, "-crf", str(plan.crf),
           "-pix_fmt", "yuv420p", "-threads", str(max(1, threads))]
    if info.audio_codec is None:
        cmd += ["-an"]
    elif info.audio_codec.lower() in COPY_AUDIO_CODECS:
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "160k"]
    # Clean metadata: drop whatever came with the source, set a correct title.
    cmd += ["-map_metadata", "-1"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    cmd += ["-movflags", "+faststart", oout]

    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(workdir),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    err_tail: collections.deque = collections.deque(maxlen=40)

    async def drain_stderr() -> None:
        assert proc.stderr is not None
        async for raw in proc.stderr:
            err_tail.append(raw.decode(errors="ignore").strip())

    drainer = asyncio.create_task(drain_stderr())
    try:
        assert proc.stdout is not None
        while True:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_sec)
            if not line:
                break
            text = line.decode(errors="ignore").strip()
            if text.startswith("out_time_ms=") and on_progress and info.duration > 0:
                try:
                    sec = int(text.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                pct = min(100.0, sec / info.duration * 100.0)
                try:
                    res = on_progress(pct)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass
            elif text == "progress=end" and on_progress:
                try:
                    res = on_progress(100.0)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass
        await asyncio.wait_for(proc.wait(), timeout=60)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("Encoding timed out.")
    except asyncio.CancelledError:
        proc.kill()
        raise
    finally:
        drainer.cancel()

    out_full = workdir / oout
    if proc.returncode != 0 or not out_full.exists() or out_full.stat().st_size == 0:
        detail = " ".join(err_tail)[-300:] if err_tail else "no ffmpeg output"
        raise RuntimeError(f"ffmpeg encode failed (exit {proc.returncode}): {detail}")
    return out_full

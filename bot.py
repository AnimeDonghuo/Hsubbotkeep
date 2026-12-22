"""Hardsub Telegram bot (cbgram/MTProto) for Botkeep free hosting.

Run:  python bot.py        (startup command on Botkeep)

Flow: send video -> send .srt/.ass -> bot replies with a temporary web
preview link (real video + position/size sliders) -> press OK on the page
-> link expires -> bot burns subtitles with live progress bars
(download / hardsub / upload) and sends the result back.

Exactly ONE job runs at a time (global lock). Everyone else is queued, so
the 1.5 vCore / 2 GB RAM plan never gets overloaded.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import media
import store
from config import load_config
from webpreview import PreviewManager, start_server

SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv", ".mpg", ".mpeg"}
PRESETS = ["ultrafast", "superfast", "faster", "veryfast"]
QUALITIES = ["auto", "high", "fast"]
FONTS = ["Liberation Sans", "Montserrat", "Poppins", "Roboto", "DejaVu Sans", "sans-serif"]

cfg = None          # set in main()
app: Client = None  # set in main()
preview = PreviewManager(timeout_sec=900)

job_lock = asyncio.Lock()
queue: list[int] = []                       # waiting user ids, in order
sessions: dict[int, "Job"] = {}             # user_id -> active Job


# ------------------------------------------------------------------ helpers
def bar(pct: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100 * width))
    return "█" * filled + "░" * (width - filled) + f" {pct:.0f}%"


def fmt_size(n: float) -> str:
    mb = n / (1024 * 1024)
    return f"{mb:.1f} MB" if mb < 1024 else f"{mb / 1024:.2f} GB"


def fmt_dur(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    return f"{sec // 60}m {sec % 60:02d}s"


class Progress:
    """Throttled Telegram message editor used for download/encode/upload bars."""

    def __init__(self, chat_id: int, msg_id: int, label: str, interval: float = 2.5):
        self.chat_id, self.msg_id, self.label = chat_id, msg_id, label
        self.interval = interval
        self._last = 0.0
        self._text = ""

    async def show(self, text: str, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < self.interval:
            return
        self._last = now
        if text == self._text:
            return
        self._text = text
        try:
            await app.edit_message_text(self.chat_id, self.msg_id, text)
        except Exception:
            pass

    async def pct(self, p: float) -> None:
        await self.show(f"{self.label}\n{bar(p)}")

    # pyrogram transfer callback signature: (current, total, *progress_args)
    async def transfer(self, current: int, total: int, *_args) -> None:
        if total > 0:
            await self.pct(current / total * 100)


async def elapsed_ticker(prog: "Progress", label: str, interval: float = 10.0) -> None:
    """Keep the status message alive (with elapsed time) during long
    synchronous steps like preview preparation."""
    start = time.monotonic()
    try:
        while True:
            await asyncio.sleep(interval)
            await prog.show(f"{label} ({fmt_dur(time.monotonic() - start)} elapsed)", force=True)
    except asyncio.CancelledError:
        pass


async def notify_turn() -> None:
    """Tell the next queued user their turn is near."""
    if queue and job_lock.locked():
        return
    if queue:
        uid = queue[0]
        try:
            await app.send_message(uid, "🟢 You're up next — send your video now (then the subtitle file).")
        except Exception:
            pass


def settings_keyboard(s: dict) -> InlineKeyboardMarkup:
    def row(title: str, options, cur, prefix):
        btns = []
        for o in options:
            mark = " ✅" if o == cur else ""
            btns.append(InlineKeyboardButton(f"{o}{mark}", callback_data=f"{prefix}={o.lower()}"))
        return [InlineKeyboardButton(title, callback_data="noop")] + btns

    return InlineKeyboardMarkup([
        row("🎞 Quality", QUALITIES, s["quality"], "set_q"),
        row("⚡ Speed preset", PRESETS, s["preset"], "set_p"),
        [InlineKeyboardButton("🔠 Font size −", callback_data="set_font:-"),
         InlineKeyboardButton(f"{s['font_pct']:.2f}%", callback_data="noop"),
         InlineKeyboardButton("Font size +", callback_data="set_font:+")],
        [InlineKeyboardButton("⬆⬇ Position −", callback_data="set_m:-"),
         InlineKeyboardButton(f"{s['margin_pct']:.1f}%", callback_data="noop"),
         InlineKeyboardButton("Position +", callback_data="set_m:+")],
        row("🔤 Font (SRT/VTT)", FONTS, s["font"], "set_f"),
        [InlineKeyboardButton(f"📁 Output name: {s.get('out_name', 'output')}.mp4", callback_data="outname_info")],
    ])


def settings_text(s: dict) -> str:
    return ("⚙️ <b>Your settings</b>\n\n"
            f"🎞 Output quality: <b>{s['quality']}</b> — auto picks the best size "
            "(1080p→720p, native otherwise, CRF matched to source quality so nothing is damaged)\n"
            f"⚡ Encoder preset: <b>{s['preset']}</b> (faster = bigger file)\n"
            f"🔠 Default font size: <b>{s['font_pct']:.2f}%</b> of video height\n"
            f"⬆⬇ Default position: <b>{s['margin_pct']:.1f}%</b> from bottom\n"
            f"🔤 Font for SRT/VTT: <b>{s['font']}</b> (ASS files always keep their own font)\n"
            f"📁 Output filename: <b>{s.get('out_name', 'output')}.mp4</b> — change it with "
            "<code>/name My Video</code> (extension is not needed, <code>.mp4</code> is added automatically).\n\n"
            "You can fine-tune size/position again on the preview page for every video.")


HELP = ("🎬 <b>Hardsub Bot</b>\n\n"
        "1️⃣ Send me a <b>video</b> (max {maxmb} MB)\n"
        "2️⃣ Send the <b>.srt / .ass</b> subtitle file\n"
        "3️⃣ Open the preview link — drag the position &amp; font-size sliders until it looks right\n"
        "4️⃣ Press <b>✅ OK</b> — link expires, encoding starts here with live progress bars\n\n"
        "Commands:\n"
        "/settings — quality, speed, default font size/position, output filename\n"
        "/name &lt;name&gt; — set output filename (extension not needed, .mp4 added auto) · /name default resets\n"
        "/status — queue position\n"
        "/cancel — cancel your current job\n"
        "/ping — is the bot alive?\n\n"
        "One job runs at a time so the server never dies — if it's busy you'll be queued.")


@dataclass
class Job:
    user_id: int
    chat_id: int
    workdir: Path
    video_msg: object = None
    sub_msg: object = None
    sub_event: asyncio.Event = field(default_factory=asyncio.Event)
    video_path: Path | None = None
    sub_path: Path | None = None
    info: media.VideoInfo | None = None
    plan: media.EncodePlan | None = None
    status_msg_id: int | None = None
    task: asyncio.Task | None = None


def cleanup_job(job: Job) -> None:
    sessions.pop(job.user_id, None)
    shutil.rmtree(job.workdir, ignore_errors=True)


async def release(job: Job) -> None:
    cleanup_job(job)
    if job_lock.locked():
        job_lock.release()
    await notify_turn()


# ------------------------------------------------------------------ job flow
async def job_flow(job: Job) -> None:
    uid, chat = job.user_id, job.chat_id
    started = time.monotonic()
    st = await app.send_message(chat, "📥 Downloading your video…")
    job.status_msg_id = st.id
    prog = Progress(chat, st.id, "📥 Downloading video")

    # ---- 1. download video
    vmsg = job.video_msg
    job.video_path = job.workdir / "input_video"
    path = await app.download_media(vmsg, file_name=str(job.video_path),
                                    progress=prog.transfer, progress_args=())
    job.video_path = Path(path)
    if job.video_path.suffix == "":
        job.video_path = job.video_path.with_suffix(".mp4")
        Path(path).replace(job.video_path)

    # ---- 2. probe + auto quality
    job.info = await asyncio.to_thread(media.probe, job.video_path)
    user_settings = store.get_settings(uid)
    job.plan = media.decide(job.info, user_settings["quality"], user_settings["preset"])
    await prog.show(
        f"🎬 <b>{job.info.resolution_str}</b> · {fmt_size(job.info.size_bytes)} · "
        f"{fmt_dur(job.info.duration)} · {job.info.video_codec}\n"
        f"✨ Output: <b>{job.plan.width}x{job.plan.height}</b> · CRF {job.plan.crf} · {job.plan.preset}\n"
        f"<i>{job.plan.note}</i>\n\n"
        "⏳ Now send the <b>.srt / .ass</b> subtitle file.", force=True)

    # ---- 3. wait for subtitle
    try:
        await asyncio.wait_for(job.sub_event.wait(), timeout=cfg.sub_wait_sec)
    except asyncio.TimeoutError:
        await app.send_message(chat, "⌛ No subtitle received in time — job cancelled. Send a video to start again.")
        return

    sub_name = Path(job.sub_msg.document.file_name or "subs.srt").name
    job.sub_path = job.workdir / sub_name
    await prog.show("📥 Downloading subtitle…", force=True)
    spath = await app.download_media(job.sub_msg, file_name=str(job.sub_path))
    job.sub_path = Path(spath)

    # ---- 4. preview page (10-second clip only, so it always loads fast)
    vtt_path = job.workdir / "preview.vtt"
    await asyncio.to_thread(media.convert_to_vtt, job.sub_path, vtt_path)
    first_cue = await asyncio.to_thread(media.first_cue_start, vtt_path)
    clip_start = 0.0
    if first_cue is not None and first_cue > 10.0 and job.info.duration > first_cue + 5:
        clip_start = first_cue   # clip around the first subtitle so you can actually see it
    preview_video = job.video_path
    if media.preview_needs_work(job.video_path, job.info, clip_start):
        await prog.show("⏳ Preparing a 10-second preview clip…", force=True)
        ticker = asyncio.create_task(elapsed_ticker(prog, "⏳ Preparing preview clip"))
        try:
            preview_video = await asyncio.to_thread(
                media.make_preview_copy, job.video_path, job.info, job.workdir,
                cfg.ffmpeg_threads, clip_start, 10.0)
        finally:
            ticker.cancel()
        if clip_start > 0:
            shifted = job.workdir / "preview_shifted.vtt"
            vtt_path = await asyncio.to_thread(media.shift_vtt, vtt_path, shifted, clip_start)
    # For ASS inputs, start the sliders at the file's own style values
    # (SRT has no reliable authored size, so /settings defaults apply there).
    prev_font, prev_margin = user_settings["font_pct"], user_settings["margin_pct"]
    if job.sub_path.suffix.lower() in (".ass", ".ssa"):
        try:
            ass_text = job.sub_path.read_text(encoding="utf-8", errors="ignore")
            authored = media.ass_style_defaults(ass_text)
            if authored:
                prev_font, prev_margin = authored
        except Exception:
            pass
    clip_note = (f"preview clip from {fmt_dur(clip_start)} (10s)" if clip_start > 0
                 else "preview: first 10s")
    info_text = (f"{job.info.resolution_str} · {fmt_size(job.info.size_bytes)} · {fmt_dur(job.info.duration)}\n"
                 f"→ output {job.plan.width}x{job.plan.height} · CRF {job.plan.crf} · {job.plan.note}\n"
                 f"🎞 {clip_note} — subtitle position/size below apply to the full video")
    token, sess = preview.register(uid, preview_video, vtt_path, info_text,
                                   prev_font, prev_margin,
                                   user_settings.get("out_name", "output"))
    link = f"{cfg.preview_base}/preview/{token}"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🎬 Open preview — adjust subtitle", url=link)]])
    await app.send_message(
        chat,
        f"🔗 <b>Preview:</b> {link}\n\n"
        "Play the video, use the <b>position</b> and <b>font-size</b> sliders so the subtitle "
        "doesn't cover anything important, set the <b>output filename</b> if you want, "
        "then press <b>✅ OK</b>. "
        "The link expires the moment you press OK (or after "
        f"{cfg.preview_timeout_sec // 60} min).",
        reply_markup=kb)
    await prog.show("👀 Waiting for you to finish adjusting in the preview page…", force=True)

    try:
        await asyncio.wait_for(sess.event.wait(), timeout=cfg.preview_timeout_sec + 30)
    except asyncio.TimeoutError:
        preview.finish(token, {"cancelled": True, "reason": "timeout"})
    if not sess.result or sess.result.get("cancelled"):
        await prog.show("✖ Preview cancelled/expired — job cancelled. Send a video to start again.", force=True)
        return
    font_pct = float(sess.result.get("font_pct", user_settings["font_pct"]))
    margin_pct = float(sess.result.get("margin_pct", user_settings["margin_pct"]))
    preview_out_name = (sess.result.get("out_name") or "").strip()

    # ---- 5. hardsub
    await prog.show("🔥 Hardsubbing — this is the slow part, one job at a time…\n" + bar(0), force=True)
    ass_path = await asyncio.to_thread(
        media.prepare_ass, job.sub_path, job.workdir, job.plan,
        font_pct, margin_pct, user_settings["font"])
    if preview_out_name:
        out_name = store.sanitize_out_name(preview_out_name)[0]
        store.set_setting(uid, "out_name", out_name)   # remember as new default
    else:
        out_name = store.sanitize_out_name(user_settings.get("out_name", "output"))[0]
    out_path = job.workdir / f"{out_name}.mp4"
    enc_prog = Progress(chat, st.id, "🔥 Hardsubbing")

    async def on_enc(pct: float) -> None:
        await enc_prog.pct(pct)

    await media.burn(job.video_path, ass_path, out_path, job.plan, job.info,
                     on_progress=on_enc, threads=cfg.ffmpeg_threads,
                     timeout_sec=cfg.encode_timeout_sec, title=out_name)
    out_size = out_path.stat().st_size

    # ---- 6. metadata (duration / size / thumbnail) + upload
    try:
        out_info = await asyncio.to_thread(media.probe, out_path)
    except Exception:
        out_info = None
    out_duration = int(round(out_info.duration)) if out_info and out_info.duration else int(round(job.info.duration))
    out_w = out_info.width if out_info else job.plan.width
    out_h = out_info.height if out_info else job.plan.height
    thumb = await asyncio.to_thread(media.make_thumbnail, out_path, job.workdir)

    await prog.show("📤 Uploading result…\n" + bar(0), force=True)
    up_prog = Progress(chat, st.id, "📤 Uploading")
    caption = (f"✅ Done! <b>{out_name}.mp4</b> — hardsubbed with your preview settings "
               f"(size {font_pct:.2f}%, position {margin_pct:.1f}% from bottom).\n"
               f"🎞 {out_w}x{out_h} · CRF {job.plan.crf} · {fmt_size(out_size)} · ⏱ {fmt_dur(out_duration)}\n"
               f"⏱ Took {fmt_dur(time.monotonic() - started)}")
    send_kwargs = dict(caption=caption, width=out_w, height=out_h, duration=out_duration,
                       file_name=f"{out_name}.mp4", supports_streaming=True)
    if thumb:
        send_kwargs["thumb"] = str(thumb)
    try:
        await app.send_video(chat, video=str(out_path),
                             progress=up_prog.transfer, progress_args=(), **send_kwargs)
    except Exception:
        await app.send_document(chat, document=str(out_path), caption=caption,
                                progress=up_prog.transfer, progress_args=())
    try:
        await app.delete_messages(chat, st.id)
    except Exception:
        pass


async def run_job(job: Job) -> None:
    try:
        await job_flow(job)
    except asyncio.CancelledError:
        try:
            await app.send_message(job.chat_id, "✖ Job cancelled.")
        except Exception:
            pass
    except Exception as e:
        try:
            await app.send_message(job.chat_id, f"⚠️ Something went wrong:\n<code>{e}</code>\n\nTry again, or /cancel to reset.")
        except Exception:
            pass
    finally:
        if sessions.get(job.user_id) is job:
            await release(job)


# ------------------------------------------------------------------ handlers
async def on_start(_client, msg):
    s = store.get_settings(msg.from_user.id)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚙️ Settings", callback_data="open_settings")],
    ])
    await msg.reply(HELP.format(maxmb=cfg.max_input_mb) +
                    f"\n\nYour preset: <b>{s['quality']}</b> quality · <b>{s['preset']}</b>",
                    reply_markup=kb)


async def on_ping(_client, msg):
    busy = "🔥 encoding/preview in progress" if job_lock.locked() else "🟢 idle"
    await msg.reply(f"🏓 pong! ffmpeg: <code>{Path(media.resolve_ffmpeg()).name}</code>\nStatus: {busy} · queue: {len(queue)}")


async def on_settings(_client, msg):
    s = store.get_settings(msg.from_user.id)
    await msg.reply(settings_text(s), reply_markup=settings_keyboard(s))


async def on_name(_client, msg):
    uid = msg.from_user.id
    parts = (msg.text or "").strip().split(None, 1)
    raw = parts[1] if len(parts) > 1 else ""
    if not raw:
        cur = store.get_settings(uid).get("out_name", "output")
        await msg.reply(f"📁 Current output filename: <b>{cur}.mp4</b>\n"
                        "Change it: <code>/name My Video</code> — extension is not needed, "
                        "I'll add <code>.mp4</code> automatically.\n"
                        "<code>/name default</code> resets to <code>output.mp4</code>.")
        return
    if raw.strip().lower() in ("default", "reset"):
        store.set_setting(uid, "out_name", "output")
        await msg.reply("✅ Output filename reset to <b>output.mp4</b>.")
        return
    name, had_ext = store.sanitize_out_name(raw)
    store.set_setting(uid, "out_name", name)
    if had_ext:
        await msg.reply(f"✂️ Extension isn't needed — I removed it and will add <code>.mp4</code> myself.\n"
                        f"✅ Saved! Output files will be named <b>{name}.mp4</b>.")
    else:
        await msg.reply(f"✅ Saved! Output files will be named <b>{name}.mp4</b> "
                        "(extension added automatically).")


async def on_status(_client, msg):
    uid = msg.from_user.id
    if uid in sessions:
        await msg.reply("🔥 Your job is running now. Watch the status message above.")
    elif uid in queue:
        await msg.reply(f"⏳ You're #{queue.index(uid) + 1} in the queue. You'll be told when it's your turn.")
    elif job_lock.locked():
        await msg.reply("⏳ Bot is busy with someone else's job. Send a video to join the queue.")
    else:
        await msg.reply("🟢 Idle — send a video to start.")


async def on_cancel(_client, msg):
    uid = msg.from_user.id
    if uid in queue:
        queue.remove(uid)
        await msg.reply("✖ Removed from the queue.")
        return
    job = sessions.get(uid)
    if job and job.task and not job.task.done():
        preview.cancel_by_user(uid)
        job.sub_event.set()          # unblock subtitle wait if stuck there
        job.task.cancel()
        await msg.reply("✖ Cancelling your job…")
    else:
        await msg.reply("Nothing to cancel.")


async def on_restart(_client, msg):
    if cfg.owner_id is None:
        await msg.reply("⚠️ /restart is disabled: set the OWNER_ID env variable (your Telegram user id) on the host.")
        return
    if msg.from_user.id != cfg.owner_id:
        await msg.reply("⛔ Only the owner can restart the bot.")
        return
    await msg.reply("♻️ Restarting bot now…")
    await asyncio.sleep(0.5)
    os.execv(sys.executable, [sys.executable, "-u", str(Path(__file__).resolve()), *sys.argv[1:]], os.environ)


async def on_media(_client, msg):
    uid = msg.from_user.id
    chat = msg.chat.id

    # classify: video vs subtitle
    video_obj = getattr(msg, "video", None)
    doc = getattr(msg, "document", None)
    is_video = video_obj is not None or (doc is not None and (doc.mime_type or "").startswith("video/"))
    sub_name = (doc.file_name if doc else "") or ""
    is_sub = doc is not None and Path(sub_name).suffix.lower() in SUB_EXTS

    media_obj = video_obj or doc
    fsize = getattr(media_obj, "file_size", 0) or 0

    if is_sub and not is_video:
        job = sessions.get(uid)
        if not job:
            await msg.reply("Send the <b>video first</b>, then the subtitle file. 🎬")
            return
        if job.sub_msg is not None:
            await msg.reply("✅ Subtitle already received for this job. /cancel to start over.")
            return
        if fsize > 10 * 1024 * 1024:
            await msg.reply("⚠️ Subtitle file too large (max 10 MB).")
            return
        job.sub_msg = msg
        job.sub_event.set()
        return

    if not is_video:
        return

    # ---- video received
    if fsize and fsize > cfg.max_input_bytes:
        await msg.reply(f"⚠️ File is {fmt_size(fsize)} — max input is {cfg.max_input_mb} MB. "
                        "Compress or split it and try again.")
        return

    active = sessions.get(uid)
    if active:
        await msg.reply("🔥 You already have a job running. /cancel it first if you want to start over.")
        return

    # single-job queue (never overload the tiny server)
    if job_lock.locked() or (queue and queue[0] != uid):
        if uid not in queue:
            queue.append(uid)
        pos = queue.index(uid) + 1
        await msg.reply(f"⏳ Bot is busy (1 job at a time). You're <b>#{pos} in the queue</b> — "
                        "don't send the file yet, you'll be told when it's your turn.")
        return

    # disk guard: need room for input + output + margin on the 2 GB disk
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    try:
        free = shutil.disk_usage(cfg.work_dir).free
        need = int(fsize * 2.4) + 300 * 1024 * 1024
        if fsize and free < need:
            await msg.reply(f"⚠️ Not enough free disk ({fmt_size(free)} free, need ~{fmt_size(need)}). "
                            "Try a smaller file.")
            return
    except Exception:
        pass

    if queue and queue[0] == uid:
        queue.pop(0)
    await job_lock.acquire()   # state mutated synchronously above -> no race

    workdir = cfg.work_dir / f"{uid}_{int(time.time())}"
    workdir.mkdir(parents=True, exist_ok=True)
    job = Job(user_id=uid, chat_id=chat, workdir=workdir, video_msg=msg)
    sessions[uid] = job
    job.task = asyncio.create_task(run_job(job))


async def on_settings_cb(_client, cb):
    uid = cb.from_user.id
    data = cb.data or ""
    s = store.get_settings(uid)
    if data == "outname_info":
        cur = s.get("out_name", "output")
        try:
            await cb.answer(f"Current: {cur}.mp4\nType /name <new name> to change it — "
                            "extension isn't needed, .mp4 is added automatically.", show_alert=True)
        except Exception:
            pass
        return
    try:
        if data == "open_settings" or data.startswith("set_"):
            if data == "set_font:-":
                s = store.set_setting(uid, "font_pct", max(2.0, round(s["font_pct"] - 0.5, 2)))
            elif data == "set_font:+":
                s = store.set_setting(uid, "font_pct", min(12.0, round(s["font_pct"] + 0.5, 2)))
            elif data == "set_m:-":
                s = store.set_setting(uid, "margin_pct", max(0.0, round(s["margin_pct"] - 1.0, 1)))
            elif data == "set_m:+":
                s = store.set_setting(uid, "margin_pct", min(45.0, round(s["margin_pct"] + 1.0, 1)))
            elif data.startswith("set_q="):
                s = store.set_setting(uid, "quality", data.split("=", 1)[1])
            elif data.startswith("set_p="):
                s = store.set_setting(uid, "preset", data.split("=", 1)[1])
            elif data.startswith("set_f="):
                wanted = data.split("=", 1)[1]
                match = next((f for f in FONTS if f.lower() == wanted), FONTS[0])
                s = store.set_setting(uid, "font", match)
            try:
                await cb.edit_message_text(settings_text(s), reply_markup=settings_keyboard(s))
            except Exception:
                pass
        try:
            await cb.answer("Saved ✅" if data.startswith("set_") else "")
        except Exception:
            pass
    except Exception:
        try:
            await cb.answer("Error saving", show_alert=True)
        except Exception:
            pass


# ------------------------------------------------------------------ main
async def main() -> None:
    global cfg, app
    cfg = load_config()
    preview.timeout_sec = cfg.preview_timeout_sec

    ffmpeg = media.resolve_ffmpeg()
    print(f"ffmpeg: {ffmpeg}", flush=True)

    runner = await start_server(preview, "0.0.0.0", cfg.port)
    print(f"preview server on 0.0.0.0:{cfg.port}  base_url={cfg.preview_base}", flush=True)
    if not cfg.base_url:
        print("WARNING: BASE_URL is not set — preview links will use localhost and won't open "
              "from your phone. Set BASE_URL to this app's public URL on the host.", flush=True)

    app = Client(
        "hsubbot",
        api_id=cfg.api_id,
        api_hash=cfg.api_hash,
        bot_token=cfg.bot_token,
        in_memory=True,               # no session file needed; bot-token login is stateless
        workers=2,
        max_concurrent_transmissions=2,   # overload guard on the small plan
        workdir=str(cfg.work_dir.parent),
    )
    priv = filters.private
    app.add_handler(MessageHandler(on_start, priv & filters.command("start")))
    app.add_handler(MessageHandler(on_ping, priv & filters.command("ping")))
    app.add_handler(MessageHandler(on_settings, priv & filters.command(["settings", "setting"])))
    app.add_handler(MessageHandler(on_name, priv & filters.command(["name", "setname", "filename"])))
    app.add_handler(MessageHandler(on_status, priv & filters.command(["status", "queue"])))
    app.add_handler(MessageHandler(on_cancel, priv & filters.command("cancel")))
    app.add_handler(MessageHandler(on_restart, priv & filters.command("restart")))
    app.add_handler(MessageHandler(on_media, priv & (filters.video | filters.document)))
    app.add_handler(CallbackQueryHandler(on_settings_cb))

    await app.start()
    me = await app.get_me()
    print(f"Bot started: @{me.username} ({me.id}) — one job at a time, max input {cfg.max_input_mb} MB", flush=True)

    # keep running until killed (Ctrl-C / SIGTERM from the host)
    try:
        await asyncio.Event().wait()
    finally:
        await app.stop()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

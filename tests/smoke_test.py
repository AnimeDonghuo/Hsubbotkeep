"""End-to-end smoke test (no Telegram needed): probe, auto-quality,
preview server (page/stream-range/OK-expiry), ASS patching, real burn.
Run:  python tests/smoke_test.py
"""
import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import media
from webpreview import PreviewManager, start_server

SRT = """1
00:00:00,200 --> 00:00:02,000
Hello subtitle world

2
00:00:02,200 --> 00:00:02,900
Second line here
"""

ASS = """[Script Info]
Title: Test
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,48,&H00FFFFFF,&H0000FFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,2,0,8,10,10,20,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.20,0:00:02.00,Default,,0,0,0,,Hello from ASS
"""


async def main():
    exe = media.resolve_ffmpeg()
    print("ffmpeg:", exe)
    assert media._has_libass(exe)

    tmp = Path(tempfile.mkdtemp(prefix="hsubtest_"))
    print("workdir:", tmp)

    # make a 1280x720 test video (3s) with audio
    vid = tmp / "in.mp4"
    subprocess.run([exe, "-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(vid)], check=True, capture_output=True)

    info = media.probe(vid)
    print("probe:", info)
    assert (info.width, info.height) == (1280, 720), info
    assert info.audio_codec == "aac"
    assert info.duration > 2.5

    # auto-quality decisions
    info1080 = media.VideoInfo(1920, 1080, 24, 1400, "h264", "aac", 8000, 500_000_000)
    plan1080 = media.decide(info1080, "auto")
    print("1080p auto ->", plan1080)
    assert plan1080.height == 720 and plan1080.scale and plan1080.width == 1280

    info480 = media.VideoInfo(854, 480, 24, 1400, "h264", "aac", 900, 150_000_000)
    plan480 = media.decide(info480, "auto")
    print("480p auto ->", plan480)
    assert plan480.height == 480 and not plan480.scale

    plan_high = media.decide(info1080, "high")
    assert plan_high.height == 1080 and plan_high.crf <= plan1080.crf
    plan_fast = media.decide(info1080, "fast")
    assert plan_fast.height == 480

    plan = media.decide(info, "auto")

    # ---- preview server: register, page, range stream, sub, OK expiry
    srt = tmp / "subs.srt"
    srt.write_text(SRT)
    vtt = tmp / "preview.vtt"
    media.convert_to_vtt(srt, vtt)
    assert "Hello subtitle world" in vtt.read_text()

    mgr = PreviewManager(timeout_sec=60)
    token, sess = mgr.register(42, vid, vtt, "720p test", 5.0, 6.0)
    runner = await start_server(mgr, "127.0.0.1", 18099)
    try:
        from aiohttp import ClientSession
        async with ClientSession() as cs:
            async with cs.get(f"http://127.0.0.1:18099/preview/{token}") as r:
                body = await r.text()
                assert r.status == 200 and f"/stream/{token}" in body and "font" in body
            async with cs.get(f"http://127.0.0.1:18099/stream/{token}",
                              headers={"Range": "bytes=0-99"}) as r:
                data = await r.read()
                assert r.status == 206 and len(data) == 100, (r.status, len(data))
            async with cs.get(f"http://127.0.0.1:18099/sub/{token}") as r:
                assert "Hello subtitle world" in await r.text()
            async with cs.post(f"http://127.0.0.1:18099/ok/{token}",
                               json={"font_pct": 7.5, "margin_pct": 20.0}) as r:
                assert r.status == 200
            assert sess.event.is_set() and sess.result["font_pct"] == 7.5
            # link must be expired right after OK
            async with cs.get(f"http://127.0.0.1:18099/preview/{token}") as r:
                assert r.status == 410, r.status
    finally:
        await runner.cleanup()
    print("preview server OK")

    # ---- ASS patching (font kept, size/margin overridden, alignment -> 2)
    font_pct, margin_pct = sess.result["font_pct"], sess.result["margin_pct"]
    ass_path = tmp / "subs.ass"
    ass_path.write_text(ASS)
    styled = media.prepare_ass(ass_path, tmp, plan, font_pct, margin_pct, "DejaVu Sans")
    text = styled.read_text()
    print("patched style line:", [l for l in text.splitlines() if l.startswith("Style:")])
    assert "Arial" in text                       # ASS font preserved
    assert f"PlayResX: {plan.width}" in text and f"PlayResY: {plan.height}" in text
    style_line = [l for l in text.splitlines() if l.startswith("Style:")][0]
    fields = style_line.split(": ", 1)[1].split(",")
    assert fields[2] == str(round(font_pct / 100 * plan.height)), fields[2]   # Fontsize overridden
    assert fields[18] == "2", fields[18]                                       # Alignment bottom-center
    assert fields[21] == str(round(margin_pct / 100 * plan.height)), fields[21]

    # ---- real burn with SRT (converted) + progress
    styled_srt = media.prepare_ass(srt, tmp, plan, 6.0, 8.0, "DejaVu Sans")
    seen = []
    async def onp(p):
        seen.append(p)
    out = await media.burn(vid, styled_srt, tmp / "out.mp4", plan, info, on_progress=onp, threads=1)
    assert out.exists() and out.stat().st_size > 10_000
    out_info = media.probe(out)
    print("burned output:", out_info, "| progress events:", len(seen))
    assert (out_info.width, out_info.height) == (plan.width, plan.height)

    # pixels must actually differ where the subtitle was burned (frame 1s)
    f1 = tmp / "f_orig.png"; f2 = tmp / "f_burned.png"
    subprocess.run([exe, "-y", "-v", "error", "-ss", "1", "-i", str(vid), "-frames:v", "1", str(f1)], check=True)
    subprocess.run([exe, "-y", "-v", "error", "-ss", "1", "-i", str(out), "-frames:v", "1", str(f2)], check=True)
    assert f1.stat().st_size != f2.stat().st_size
    print("ALL SMOKE TESTS PASSED ✔")


if __name__ == "__main__":
    asyncio.run(main())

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
    token, sess = mgr.register(42, vid, vtt, "720p test", 5.0, 6.0, out_name="My Video")
    runner = await start_server(mgr, "127.0.0.1", 18099)
    try:
        from aiohttp import ClientSession
        async with ClientSession() as cs:
            async with cs.get(f"http://127.0.0.1:18099/preview/{token}") as r:
                body = await r.text()
                assert r.status == 200 and f"/stream/{token}" in body and "font" in body
                assert 'id="outname"' in body and 'value="My Video"' in body, "filename field missing on site"
            async with cs.get(f"http://127.0.0.1:18099/stream/{token}",
                              headers={"Range": "bytes=0-99"}) as r:
                data = await r.read()
                assert r.status == 206 and len(data) == 100, (r.status, len(data))
            async with cs.get(f"http://127.0.0.1:18099/sub/{token}") as r:
                assert "Hello subtitle world" in await r.text()
            async with cs.post(f"http://127.0.0.1:18099/ok/{token}",
                               json={"font_pct": 7.5, "margin_pct": 20.0, "out_name": "Cool Show.mp4"}) as r:
                assert r.status == 200
            assert sess.event.is_set() and sess.result["font_pct"] == 7.5
            assert sess.result["out_name"] == "Cool_Show", sess.result  # extension stripped on server too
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
    assert "Liberation Sans" in text          # Arial -> bundled metric-compatible Liberation Sans
    mont_line = [l for l in media.patch_ass(ASS.replace(",Arial,", ",Montserrat,"),
                 plan.width, plan.height, 20, 20, "DejaVu Sans", False).splitlines()
                 if l.startswith("Style:")][0]
    assert "Montserrat" in mont_line, mont_line  # bundled family kept as-is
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
    assert len(seen) >= 3, f"progress barely updated: {seen}"   # -progress pipe regression test
    assert seen[-1] >= 99, seen
    assert (out_info.width, out_info.height) == (plan.width, plan.height)

    # pixels must actually differ where the subtitle was burned (frame 1s)
    f1 = tmp / "f_orig.png"; f2 = tmp / "f_burned.png"
    subprocess.run([exe, "-y", "-v", "error", "-ss", "1", "-i", str(vid), "-frames:v", "1", str(f1)], check=True)
    subprocess.run([exe, "-y", "-v", "error", "-ss", "1", "-i", str(out), "-frames:v", "1", str(f2)], check=True)
    assert f1.stat().st_size != f2.stat().st_size

    # ---- output filename sanitizer (extension never needed from user)
    import store as store_mod
    assert store_mod.sanitize_out_name("My Movie.mp4") == ("My_Movie", True)
    assert store_mod.sanitize_out_name("My Movie") == ("My_Movie", False)
    assert store_mod.sanitize_out_name("") == ("output", False)
    assert store_mod.sanitize_out_name(" .mp4 ") == ("output", True)
    bad, _ = store_mod.sanitize_out_name("a/b:c*.mkv")
    assert "/" not in bad and ":" not in bad and "*" not in bad, bad
    print("filename sanitizer OK")

    # ---- ASS authored defaults -> preview slider initials (user's Sigma header)
    authored = media.ass_style_defaults(ASS.replace("Arial", "Arial"))
    assert authored is not None
    # ASS test style: fontsize 48 @ PlayResY 720 (patched ASS has PlayRes from plan;
    # raw ASS here has no PlayResY -> libass default 288) -> clamped to slider range
    assert authored[0] == 12.0, authored
    sigma = ASS.replace("Style: Default,Arial,48,", "Style: Sigma,Arial,54,").replace(
        "[Script Info]", "[Script Info]\nPlayResX: 1920\nPlayResY: 1080")
    got = media.ass_style_defaults(sigma)
    assert got is not None and abs(got[0] - 5.0) < 0.01 and abs(got[1] - 20/1080*100) < 0.01, got
    print("ass authored defaults OK")

    # ---- preview copy: MKV (browser-unfriendly) gets remuxed to MP4 fast
    mkv = tmp / "in.mkv"
    subprocess.run([exe, "-y", "-v", "error", "-i", str(vid), "-c", "copy", str(mkv)], check=True)
    mkv_info = media.probe(mkv)
    assert media.needs_preview_copy(mkv, mkv_info) is True
    assert media.needs_preview_copy(vid, info) is False   # mp4 h264+aac: stream original
    prev = media.make_preview_copy(mkv, mkv_info, tmp)
    assert prev.suffix == ".mp4" and prev.exists()
    prev_info = media.probe(prev)
    assert prev_info.video_codec == "h264" and prev_info.height == 720
    print("preview remux OK")

    # ---- 10s preview window + VTT shifting + HEVC transcode window
    assert media.first_cue_start(vtt) is not None and abs(media.first_cue_start(vtt) - 0.2) < 0.01
    shifted = media.shift_vtt(vtt, tmp / "shifted.vtt", 1.0)
    stext = shifted.read_text()
    assert stext.count("-->") == 2 and "00:00:01.200" in stext and "00:00:00.000" in stext, stext
    win = media.make_preview_copy(vid, info, tmp, threads=1, start=0.0, duration=2.0)
    assert win != vid and win.exists()
    assert media.probe(win).duration <= 2.6, media.probe(win)
    hevc = tmp / "in_hevc.mkv"
    subprocess.run([exe, "-y", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=black:size=320x180:rate=10:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    "-c:v", "libx265", "-preset", "ultrafast", "-crf", "28", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(hevc)], check=True)
    hinfo = media.probe(hevc)
    assert hinfo.video_codec in ("hevc", "h265"), hinfo
    hprev = media.make_preview_copy(hevc, hinfo, tmp, threads=1)
    assert hprev.suffix == ".mp4" and media.probe(hprev).video_codec == "h264"
    print("preview window + shift + HEVC transcode OK")

    # ---- thumbnail + title metadata
    thumb = media.make_thumbnail(out, tmp)
    assert thumb is not None and thumb.exists() and thumb.stat().st_size > 0
    r = subprocess.run([exe, "-i", str(out)], capture_output=True, text=True)
    print("thumbnail OK")

    # ---- size & position sliders really move/resize the burned text
    async def _px_case(label, font_pct, margin_pct):
        d = tmp / f"px_{label}"
        d.mkdir()
        vin = d / "in.mp4"
        subprocess.run([exe, "-y", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=black:size=640x360:rate=25:duration=2",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", str(vin)], check=True)
        s = d / "s.srt"
        s.write_text("1\n00:00:00,200 --> 00:00:01,800\nHello subtitle world\n")
        i2 = media.probe(vin)
        p2 = media.decide(i2, "auto")
        styled2 = media.prepare_ass(s, d, p2, font_pct, margin_pct, "DejaVu Sans")
        o2 = await media.burn(vin, styled2, d / "out.mp4", p2, i2, threads=1, title="My Movie")
        fr = subprocess.run([exe, "-v", "error", "-ss", "1", "-i", str(o2),
                             "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                            capture_output=True, check=True).stdout
        W, H = p2.width, p2.height
        bright = 0
        weighted = 0.0
        for y in range(H):
            row = fr[y * W:(y + 1) * W]
            c = sum(1 for b in row if b > 180)
            bright += c
            weighted += c * y
        centroid = weighted / bright if bright else -1
        return bright, centroid, o2

    low_pos = await _px_case("low", 6.0, 6.0)     # near bottom
    high_pos = await _px_case("high", 6.0, 40.0) # much higher up
    big_font = await _px_case("big", 11.0, 6.0)  # same spot, bigger text
    print(f"pixels: low(bright={low_pos[0]}, y={low_pos[1]:.0f}) high(bright={high_pos[0]}, y={high_pos[1]:.0f}) big(bright={big_font[0]}, y={big_font[1]:.0f})")
    assert low_pos[0] > 50 and high_pos[0] > 50, "subtitle not burned?"
    assert high_pos[1] < low_pos[1] - 40, "position slider did NOT move text up"
    assert big_font[0] > low_pos[0] * 1.8, "size slider did NOT enlarge text"
    r = subprocess.run([exe, "-i", str(high_pos[2])], capture_output=True, text=True)
    assert "title" in r.stderr.lower() and "my movie" in r.stderr.lower(), r.stderr[-500:]
    print("size/position pixel test OK (title metadata OK)")

    print("ALL SMOKE TESTS PASSED ✔")


if __name__ == "__main__":
    asyncio.run(main())

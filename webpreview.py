"""Temporary web preview page.

Flow: user sends video + subtitle -> bot downloads both -> this server
registers a single-use token -> user opens /preview/<token>, sees the real
video with a live subtitle overlay, drags the position slider and the
font-size slider, presses ✅ OK -> token expires instantly and the bot
starts the burn with exactly those values.

The preview itself is pure CSS/JS over the original video (no re-encode),
so it is instant and shows exactly the frame the user sent.
"""
from __future__ import annotations

import asyncio
import html
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web


@dataclass
class PreviewSession:
    token: str
    user_id: int
    video_path: Path
    vtt_path: Path
    info_text: str
    font_pct: float
    margin_pct: float
    out_name: str = "output"
    created: float = field(default_factory=time.time)
    event: asyncio.Event = field(default_factory=asyncio.Event)
    result: dict | None = None      # {"font_pct":..,"margin_pct":..} or {"cancelled":True}


class PreviewManager:
    def __init__(self, timeout_sec: int = 600):
        self.timeout_sec = timeout_sec
        self.sessions: dict[str, PreviewSession] = {}

    def register(self, user_id: int, video_path: Path, vtt_path: Path,
                 info_text: str, font_pct: float, margin_pct: float,
                 out_name: str = "output") -> tuple[str, PreviewSession]:
        token = secrets.token_urlsafe(24)
        s = PreviewSession(token, user_id, Path(video_path), Path(vtt_path),
                           info_text, font_pct, margin_pct, out_name)
        self.sessions[token] = s
        asyncio.create_task(self._expire(token))
        return token, s

    async def _expire(self, token: str) -> None:
        try:
            await asyncio.sleep(self.timeout_sec)
        except asyncio.CancelledError:
            return
        s = self.sessions.pop(token, None)
        if s and not s.event.is_set():
            s.result = {"cancelled": True, "reason": "expired"}
            s.event.set()

    def get(self, token: str) -> PreviewSession | None:
        return self.sessions.get(token)

    def finish(self, token: str, result: dict) -> bool:
        s = self.sessions.pop(token, None)   # link expires immediately
        if not s:
            return False
        s.result = result
        s.event.set()
        return True

    def cancel_by_user(self, user_id: int) -> bool:
        for token, s in list(self.sessions.items()):
            if s.user_id == user_id:
                return self.finish(token, {"cancelled": True, "reason": "user"})
        return False


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hardsub Preview</title>
<style>
  *{box-sizing:border-box} body{margin:0;font-family:system-ui,Arial,sans-serif;background:#111;color:#eee}
  .wrap{max-width:960px;margin:0 auto;padding:12px}
  h2{text-align:center;margin:8px 0 2px;font-size:20px}
  .info{text-align:center;color:#9db4c8;font-size:13px;margin-bottom:10px;white-space:pre-line}
  .stage{position:relative;background:#000;border-radius:10px;overflow:hidden}
  video{display:block;width:100%;max-height:62vh;background:#000}
  #sub{position:absolute;left:5%;width:90%;text-align:center;color:#fff;pointer-events:none;
       text-shadow:0 0 4px #000,1px 1px 2px #000,-1px -1px 2px #000;white-space:pre-line;line-height:1.25}
  .ctrl{background:#1d1d1d;border:1px solid #333;border-radius:10px;padding:12px 14px;margin-top:12px}
  .row{display:flex;align-items:center;gap:10px;margin:10px 0}
  .row label{min-width:150px;font-size:14px}
  .row input[type=range]{flex:1}
  .val{min-width:52px;text-align:right;font-variant-numeric:tabular-nums;color:#8fd0ff}
  .btns{display:flex;gap:10px;margin-top:14px}
  button{flex:1;padding:13px;font-size:16px;border:0;border-radius:10px;cursor:pointer}
  #ok{background:#22a35a;color:#fff;font-weight:700}
  #cancel{background:#3a3a3a;color:#ddd}
  button:disabled{opacity:.5;cursor:default}
  .hint{color:#888;font-size:12px;text-align:center;margin-top:8px}
  .row input[type=text]{flex:1;background:#111;color:#eee;border:1px solid #444;border-radius:8px;
        padding:9px 10px;font-size:15px;min-width:0}
  #outPreview{color:#8fd0ff;font-size:13px;white-space:nowrap}
  #verr{display:none;background:#3a2408;color:#ffd9a0;border:1px solid #7a5410;border-radius:8px;
        padding:10px;margin-top:10px;font-size:13px;text-align:center}
  .dl{display:block;text-align:center;margin-top:10px;color:#8fd0ff;font-size:13px}
</style></head><body>
<div class="wrap">
  <h2>🎬 Subtitle Preview</h2>
  <div class="info">__INFO__</div>
  <div class="stage" id="stage">
    <video id="vid" controls playsinline preload="auto" src="/stream/__TOKEN__"></video>
    <div id="sub"></div>
  </div>
  <div id="verr">⚠️ Your browser couldn't play this video format inline.
    Use the download link below to view it, or press OK anyway — the burn uses your original file and is not affected.</div>
  <a class="dl" href="/stream/__TOKEN__" download>⬇ Download preview video</a>
  <div class="ctrl">
    <div class="row"><label>⬆⬇ Position (from bottom)</label>
      <input type="range" id="margin" min="0" max="45" step="0.5" value="__MARGIN__">
      <span class="val" id="marginVal"></span></div>
    <div class="row"><label>🔠 Font size</label>
      <input type="range" id="font" min="2" max="12" step="0.25" value="__FONT__">
      <span class="val" id="fontVal"></span></div>
    <div class="row"><label>📁 Output filename</label>
      <input type="text" id="outname" value="__OUTNAME__" maxlength="80" autocomplete="off">
      <span id="outPreview"></span></div>
    <div class="hint" style="text-align:left;margin-top:-4px">Extension isn't needed — <b>.mp4</b> is added automatically.</div>
    <div class="btns">
      <button id="cancel">✖ Cancel</button>
      <button id="ok">✅ OK — Burn subtitles</button>
    </div>
    <div class="hint">Play the video, drag the sliders until the subtitle sits where you want.
      Pressing OK expires this link and starts encoding in Telegram. The size you set here
      overrides the size stored in the subtitle file (ASS font &amp; style are kept).</div>
  </div>
</div>
<script>
const TOKEN = "__TOKEN__";
const vid = document.getElementById('vid');
const stage = document.getElementById('stage');
const sub = document.getElementById('sub');
const marginEl = document.getElementById('margin');
const fontEl = document.getElementById('font');
let cues = [];
function ptime(s){ const p = s.trim().split(':'); return (+p[0])*3600 + (+p[1])*60 + parseFloat(p[2]); }
fetch('/sub/' + TOKEN).then(r=>r.text()).then(t=>{
  t.split(/\n\n+/).forEach(block=>{
    const lines = block.split('\n').filter(x=>x.trim()!=='');
    const ti = lines.findIndex(x=>x.includes('-->'));
    if(ti<0) return;
    const times = lines[ti].split('-->');
    cues.push({start:ptime(times[0]), end:ptime(times[1]), text:lines.slice(ti+1).join('\n').replace(/<[^>]*>/g,'')});
  });
});
function apply(){
  const mp = parseFloat(marginEl.value), fp = parseFloat(fontEl.value);
  sub.style.bottom = mp + '%';
  sub.style.fontSize = Math.max(10, fp/100 * stage.clientHeight) + 'px';
  document.getElementById('marginVal').textContent = mp.toFixed(1)+'%';
  document.getElementById('fontVal').textContent = fp.toFixed(2).replace(/0$/,'')+'%';
}
function render(){
  const t = vid.currentTime;
  const c = cues.find(c=>t>=c.start && t<=c.end);
  const txt = c ? c.text : '';
  if(sub.textContent !== txt) sub.textContent = txt;
}
vid.addEventListener('error', ()=>{ document.getElementById('verr').style.display='block'; });
vid.addEventListener('timeupdate', render);
vid.addEventListener('loadedmetadata', ()=>{ apply(); render(); });
window.addEventListener('resize', apply);
marginEl.addEventListener('input', apply);
fontEl.addEventListener('input', apply);
apply();
async function done(path, payload){
  document.getElementById('ok').disabled = true;
  document.getElementById('cancel').disabled = true;
  try{ await fetch('/'+path+'/'+TOKEN, {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify(payload||{})}); }catch(e){}
  document.body.innerHTML = '<div style="text-align:center;padding:60px 20px;font-family:system-ui;color:#eee;background:#111;min-height:100vh">'
    + '<h2>✅ Done — link expired</h2><p>Go back to Telegram, the bot is on it now.</p></div>';
}
const outEl = document.getElementById('outname');
function cleanName(v){
  let n = (v||'').trim().replace(/\.(mp4|mkv|mov|webm|avi|m4v|ts|flv|mpg|mpeg)$/i,'');
  n = n.replace(/[<>:"/\\|?*\u0000-\u001f]/g,'_').replace(/\s+/g,'_').replace(/^[._\- ]+|[._\- ]+$/g,'');
  return (n.slice(0,60) || 'output');
}
function updOut(){ document.getElementById('outPreview').textContent = '→ ' + cleanName(outEl.value) + '.mp4'; }
outEl.addEventListener('input', updOut); updOut();
document.getElementById('ok').onclick = ()=>done('ok', {
  font_pct: parseFloat(fontEl.value), margin_pct: parseFloat(marginEl.value),
  out_name: outEl.value});
document.getElementById('cancel').onclick = ()=>done('cancel', {});
</script></body></html>"""

EXPIRED = ("<!DOCTYPE html><html><body style='background:#111;color:#eee;font-family:system-ui;"
           "text-align:center;padding:60px 20px'><h2>⌛ This preview link has expired</h2>"
           "<p>Come back to Telegram and send the video + subtitle again.</p></body></html>")


def create_app(manager: PreviewManager) -> web.Application:
    app = web.Application()

    async def preview(req: web.Request) -> web.Response:
        s = manager.get(req.match_info["token"])
        if not s:
            return web.Response(text=EXPIRED, content_type="text/html", status=410)
        page = (PAGE.replace("__TOKEN__", s.token)
                    .replace("__INFO__", html.escape(s.info_text))
                    .replace("__FONT__", str(s.font_pct))
                    .replace("__MARGIN__", str(s.margin_pct))
                    .replace("__OUTNAME__", html.escape(s.out_name, quote=True)))
        return web.Response(text=page, content_type="text/html")

    async def stream(req: web.Request) -> web.StreamResponse:
        s = manager.get(req.match_info["token"])
        if not s or not s.video_path.exists():
            raise web.HTTPNotFound(text="expired")
        # FileResponse handles Range requests -> video seeking works
        return web.FileResponse(s.video_path)

    async def sub(req: web.Request) -> web.Response:
        s = manager.get(req.match_info["token"])
        if not s or not s.vtt_path.exists():
            raise web.HTTPNotFound(text="expired")
        return web.FileResponse(s.vtt_path)

    async def ok(req: web.Request) -> web.Response:
        token = req.match_info["token"]
        out_name = ""
        try:
            data = await req.json()
            font_pct = float(data.get("font_pct", 5.0))
            margin_pct = float(data.get("margin_pct", 6.0))
            out_name = str(data.get("out_name", "") or "")
        except Exception:
            font_pct, margin_pct = 5.0, 6.0
        font_pct = min(12.0, max(2.0, font_pct))
        margin_pct = min(45.0, max(0.0, margin_pct))
        from store import sanitize_out_name
        out_name = sanitize_out_name(out_name)[0] if out_name.strip() else ""
        if not manager.finish(token, {"font_pct": font_pct, "margin_pct": margin_pct,
                                       "out_name": out_name}):
            return web.json_response({"ok": False, "error": "expired"}, status=410)
        return web.json_response({"ok": True})

    async def cancel(req: web.Request) -> web.Response:
        token = req.match_info["token"]
        manager.finish(token, {"cancelled": True, "reason": "link"})
        return web.json_response({"ok": True})

    async def index(req: web.Request) -> web.Response:
        return web.Response(text="Hardsub bot preview server is running. "
                                 "Open the link the bot sent you in Telegram.",
                            content_type="text/plain")

    app.router.add_get("/", index)
    app.router.add_get("/preview/{token}", preview)
    app.router.add_get("/stream/{token}", stream)  # aiohttp auto-handles HEAD for GET
    app.router.add_get("/sub/{token}", sub)
    app.router.add_post("/ok/{token}", ok)
    app.router.add_post("/cancel/{token}", cancel)
    return app


async def start_server(manager: PreviewManager, host: str, port: int) -> web.AppRunner:
    # NOTE: do NOT pass reuse_address to AppRunner — newer aiohttp rejects it
    # and logs "Failed to create request handler with custom kwargs" per request.
    runner = web.AppRunner(create_app(manager))
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    return runner

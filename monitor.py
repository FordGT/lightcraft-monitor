#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""LightCraft monitor: serves the active photo's current render to a browser on another device.

Talks to a running LightCraft on its control port (start it with `--control 7980`).

SDR: drafts at ~1/2 size while the settings change, a lossless PNG at the
     device's own pixel size once they settle. ~0.3 s/draft, ~0.6 s/final.
HDR: 10-bit PQ JPEG XL (the default) rendered in the background: a ~1/2-size
     draft while dragging, a full-size frame on settle.

    python monitor.py
    python monitor.py --hdr-format avif --hdr-quality 90
    python monitor.py --allow 192.168.1.50

Then open http://<this-pc-ip>:8099/ in a browser on the viewing device.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from PIL import Image  # optional: compresses the SDR drafts to JPEG 4:4:4
except Exception:  # standard library alone still works, drafts are PNG then
    Image = None

__version__ = "1.0.0"

HERE = os.path.dirname(os.path.abspath(__file__))


# --------------------------------------------------------------------------- control


class Control:
    """One request/response per connection, newline-delimited JSON as LightCraft expects."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port

    def call(self, method: str, params: dict | None = None, timeout: float = 300.0) -> dict:
        with socket.create_connection((self.host, self.port), timeout=timeout) as s:
            f = s.makefile("rwb")
            f.write((json.dumps({"method": method, "params": params or {}}) + "\n").encode())
            f.flush()
            line = f.readline()
        if not line:
            raise RuntimeError("control channel closed without a reply")
        return json.loads(line)


def _write_temp(dirname: str, name: str, data: bytes) -> None:
    with open(os.path.join(dirname, name), "wb") as fh:
        fh.write(data)


# --------------------------------------------------------------------------- frames


class Frames:
    def __init__(self, control: Control, out_dir: str, size: int, hdr_format: str, hdr_quality: int) -> None:
        self.control = control
        self.out_dir = out_dir
        self.final_size = size if size > 0 else 2400
        self.draft_size = max(700, min(int(self.final_size / 2.8), 1200))
        self.mode = "sdr"            # "sdr" | "hdr"
        self.hdr_format = hdr_format  # "jpeg" (gain map) | "avif" (PQ)
        self.hdr_quality = hdr_quality
        self.settle = 0.28
        self.lock = threading.Lock()

        self.version = 0
        self.data: bytes = b""
        self.mime = "image/png"
        self.fmt = "png"
        self.draft = False
        self.pending = False
        self.width = 0
        self.height = 0
        self.updated = 0.0
        self.error = ""
        self._hash = None
        self._changed_at = 0.0
        self._rendered_for = None
        self._drafted_for = None
        self._draft_due = 0.0
        self._photo = None

    # -- sizing ------------------------------------------------------------

    def set_client_size(self, css_w: float, css_h: float, dpr: float) -> None:
        edge = int(max(css_w, css_h) * max(dpr, 1.0))
        edge = max(900, min(edge, 2800))
        with self.lock:
            self.final_size = edge
            self.draft_size = max(700, min(int(edge / 2.8), 1200))

    # -- rendering ---------------------------------------------------------

    def _render_sdr(self, size: int, draft: bool) -> None:
        path = os.path.join(self.out_dir, f"sdr-{os.getpid()}-{self.version + 1}.png")
        r = self.control.call("ui.render", {"size": size, "path": path})
        if not r.get("ok"):
            raise RuntimeError((r.get("error") or "render failed").strip())
        res = r.get("result") or {}
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

        if draft and Image is not None:
            # JPEG 4:4:4 for speed and bandwidth; the final frame is lossless PNG.
            img = Image.open(io.BytesIO(raw)).convert("RGB")
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=90, subsampling=0, optimize=True)
            data, mime, fmt = buf.getvalue(), "image/jpeg", "jpeg"
            w, h = img.size
        else:
            data, mime, fmt = raw, "image/png", "png"
            w = int(res.get("width") or 0)
            h = int(res.get("height") or 0)

        with self.lock:
            self.version += 1
            self.data, self.mime, self.fmt = data, mime, fmt
            self.draft = draft
            self.width, self.height = w, h
            self.updated = time.time()
            self.error = ""

    def _render_hdr(self, size: int, draft: bool) -> None:
        if self.hdr_format == "avif":
            path = os.path.join(self.out_dir, f"hdr-{os.getpid()}-{self.version + 1}.avif")
            params = {"path": path, "format": "avif", "hdr": True, "hdrTransfer": "pq",
                      "colorSpace": "rec2020", "longEdge": size, "quality": self.hdr_quality}
            mime, fmt = "image/avif", "avif"
        elif self.hdr_format == "jxl":
            path = os.path.join(self.out_dir, f"hdr-{os.getpid()}-{self.version + 1}.jxl")
            params = {"path": path, "format": "jxl", "hdr": True, "hdrTransfer": "pq",
                      "colorSpace": "rec2020", "longEdge": size, "quality": self.hdr_quality,
                      "jxlEffort": "fast"}
            mime, fmt = "image/jxl", "jxl"
        else:
            path = os.path.join(self.out_dir, f"hdr-{os.getpid()}-{self.version + 1}.jpg")
            params = {"path": path, "format": "jpeg", "hdr": True,
                      "colorSpace": "rec2020", "longEdge": size, "quality": self.hdr_quality}
            mime, fmt = "image/jpeg", "jpeg"

        # Background export: LightCraft renders it on a worker thread, so its UI
        # stays responsive instead of freezing for the length of the export.
        try:
            os.remove(path)  # a leftover would make the exporter pick a "-2" name
        except OSError:
            pass
        started = time.time()
        r = self.control.call("engine.execute",
                              {"command": "app.export", "params": {**params, "background": True}})
        if not r.get("ok"):
            raise RuntimeError((r.get("error") or "export failed").strip())

        want = os.path.normcase(os.path.normpath(path))
        data = b""
        seen = -1
        deadline = started + 180.0
        while time.time() < deadline:
            try:
                st = os.stat(path)
                if st.st_size > 0:
                    if st.st_size == seen:
                        with open(path, "rb") as fh:
                            data = fh.read()
                        break
                    seen = st.st_size
            except OSError:
                seen = -1
            # a failed job leaves nothing running and writes no file
            if seen < 0 and time.time() - started > 2.0:
                ins = self.control.call("ui.inspect", timeout=15)
                exp = (ins.get("result") or {}).get("export") or {}
                if not exp.get("running"):
                    raise RuntimeError("background export wrote no file")
            time.sleep(0.1)
        if not data:
            raise RuntimeError("export timed out")

        w = h = 0
        try:
            ins = self.control.call("ui.inspect", timeout=15)
            for f in (((ins.get("result") or {}).get("export") or {}).get("last") or {}).get("files", []):
                if os.path.normcase(os.path.normpath(f.get("path") or "")) == want:
                    w, h = int(f.get("width") or 0), int(f.get("height") or 0)
                    break
        except Exception:
            pass
        try:
            os.remove(path)
        except OSError:
            pass

        with self.lock:
            self.version += 1
            self.data, self.mime, self.fmt = data, mime, fmt
            self.draft = draft
            self.width, self.height = w, h
            self.updated = time.time()
            self.error = ""

    # -- loop --------------------------------------------------------------

    def pump(self) -> None:
        while True:
            try:
                r = self.control.call("engine.execute", {"command": "develop.get", "params": {}})
                if not r.get("ok"):
                    raise RuntimeError((r.get("error") or "develop.get failed").strip())
                key = json.dumps(r.get("result"), sort_keys=True)
                now = time.time()

                if key != self._hash:
                    gap = now - self._changed_at
                    self._hash = key
                    self._changed_at = now
                    # A different photo means a grid double-click may be in flight: a
                    # synchronous render now would block the app and swallow its second
                    # click, leaving the photo merely selected. Let the gesture finish.
                    # Only check the photo at the start of an interaction: `ui.inspect`
                    # is a large reply, and asking every drag tick makes the app stutter.
                    switched = False
                    if gap > 0.5:
                        photo = self._photo
                        try:
                            ins = self.control.call("ui.inspect", timeout=10)
                            photo = (ins.get("result") or {}).get("active", photo)
                        except Exception:
                            pass
                        switched = photo is not None and self._photo is not None and photo != self._photo
                        self._photo = photo
                    self._draft_due = now + (0.45 if switched else 0.0)
                    self._drafted_for = None
                    continue

                if self._hash is not None and self._drafted_for != self._hash and now >= self._draft_due:
                    self._drafted_for = self._hash
                    if self.mode == "hdr":
                        self._render_hdr(self.draft_size, draft=True)
                    else:
                        self._render_sdr(self.draft_size, draft=True)
                    continue

                if self._hash is not None and self._rendered_for != self._hash and now - self._changed_at >= self.settle:
                    with self.lock:
                        self.pending = True
                    try:
                        if self.mode == "hdr":
                            self._render_hdr(self.final_size, draft=False)
                        else:
                            self._render_sdr(self.final_size, draft=False)
                        self._rendered_for = self._hash
                    finally:
                        with self.lock:
                            self.pending = False
                time.sleep(0.08)
            except Exception as exc:  # keep serving the last frame
                with self.lock:
                    self.error = str(exc)
                    self.pending = False
                time.sleep(0.5)

    def set_mode(self, mode: str) -> None:
        with self.lock:
            self.mode = mode
            self._rendered_for = None
        self._hash = None  # force a fresh render

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "version": self.version,
                "width": self.width,
                "height": self.height,
                "format": self.fmt,
                "mode": self.mode,
                "draft": self.draft,
                "pending": self.pending,
                "finalSize": self.final_size,
                "updated": self.updated,
                "error": self.error,
            }


# --------------------------------------------------------------------------- page


PAGE = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,user-scalable=no,viewport-fit=cover">
<title>LightCraft monitor</title>
<style>
  html, body { margin: 0; height: 100%; background: #000; overflow: hidden; }
  #wrap {
    position: fixed; top: 0; left: 0; right: 0; bottom: 0;
    height: 100vh; height: 100dvh;
    width: 100vw; width: 100dvw;
    padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);
    box-sizing: border-box;
    display: flex; align-items: center; justify-content: center;
  }
  #img { max-width: 100%; max-height: 100%; width: auto; height: auto; object-fit: contain; display: block; }
  #hud { position: fixed; left: 10px; top: 8px; color: #888; font: 12px/1.4 ui-monospace, monospace;
         background: rgba(0,0,0,.55); padding: 3px 7px; border-radius: 4px; }
  #bar { position: fixed; left: 10px; bottom: 10px; display: flex; gap: 8px; }
  #bar button { font: 13px ui-monospace, monospace; color: #bbb; background: #1a1a1a;
                border: 1px solid #333; border-radius: 6px; padding: 8px 14px; }
  #bar button.on { color: #fff; background: #2b4a63; border-color: #4d7ea8; }
  #err { position: fixed; right: 10px; bottom: 10px; color: #e08080; font: 12px/1.4 ui-monospace, monospace;
         background: rgba(0,0,0,.55); padding: 3px 7px; border-radius: 4px; display: none; }
</style>
<div id="wrap"><img id="img" alt=""></div>
<div id="hud">connecting…</div>
<div id="bar"><button id="bsdr" class="on">SDR</button><button id="bhdr">HDR</button></div>
<div id="err"></div>
<script>
const img = document.getElementById('img');
const hud = document.getElementById('hud');
const err = document.getElementById('err');
const bsdr = document.getElementById('bsdr');
const bhdr = document.getElementById('bhdr');
let shown = -1, mode = 'sdr', undisplayable = -1;

function reportSize() {
  const v = window.visualViewport;
  const w = v ? v.width : innerWidth;
  const h = v ? v.height : innerHeight;
  fetch(`/size?w=${w}&h=${h}&dpr=${devicePixelRatio || 1}`).catch(() => {});
}
addEventListener('resize', reportSize);
addEventListener('orientationchange', reportSize);
if (window.visualViewport) visualViewport.addEventListener('resize', reportSize);

function setMode(m) {
  mode = m;
  fetch('/mode?m=' + m).catch(() => {});
  bsdr.className = m === 'sdr' ? 'on' : '';
  bhdr.className = m === 'hdr' ? 'on' : '';
  shown = -1;
}
bsdr.onclick = () => setMode('sdr');
bhdr.onclick = () => setMode('hdr');

async function tick() {
  let m;
  try {
    m = await (await fetch('/meta', {cache: 'no-store'})).json();
  } catch (e) {
    hud.textContent = 'disconnected';
    setTimeout(tick, 500);
    return;
  }
  try {
    mode = m.mode;
    bsdr.className = mode === 'sdr' ? 'on' : '';
    bhdr.className = mode === 'hdr' ? 'on' : '';
    if (m.error) { err.textContent = m.error; err.style.display = 'block'; }
    else { err.style.display = 'none'; }
    const age = m.updated ? ((Date.now() / 1000 - m.updated)).toFixed(1) : '—';
    const state = m.pending ? 'rendering…' : (m.draft ? 'draft' : 'final');
    const kind = mode === 'hdr' ? 'HDR' : 'SDR';
    if (m.version !== shown && m.version > 0 && m.version !== undisplayable) {
      const url = '/frame?v=' + m.version;
      const next = new Image();
      const ok = await new Promise((res) => {
        next.onload = () => res(true);
        next.onerror = () => res(false);
        next.src = url;
      });
      if (ok) { img.src = url; shown = m.version; }
      else { undisplayable = m.version; }
    }
    if (undisplayable === m.version) {
      hud.textContent = `cannot display ${m.format} in this browser — try --hdr-format avif`;
    } else {
      hud.textContent = `${kind} ${m.width}×${m.height} · ${m.format} · ${state} · ${age}s`;
    }
  } catch (e) {
    hud.textContent = 'error: ' + e;
  }
  setTimeout(tick, 200);
}
reportSize();
tick();
</script>
"""


class Handler(BaseHTTPRequestHandler):
    frames: Frames
    allow: set[str] | None = None

    def log_message(self, *args: object) -> None:  # quiet
        pass

    def _client(self) -> str:
        ip = self.client_address[0]
        return ip[7:] if ip.startswith("::ffff:") else ip

    def _send(self, body: bytes, ctype: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.allow is not None and self._client() not in self.allow:
            self._send(b"not allowed", "text/plain", 403)
            return
        path, _, query = self.path.partition("?")
        q = {}
        for part in query.split("&"):
            if "=" in part:
                k, v = part.split("=", 1)
                q[k] = v

        if path in ("/", "/index.html"):
            self._send(PAGE.encode(), "text/html; charset=utf-8")
        elif path == "/meta":
            self._send(json.dumps(self.frames.snapshot()).encode(), "application/json")
        elif path == "/frame":
            with self.frames.lock:
                body, mime = self.frames.data, self.frames.mime
            if body:
                self._send(body, mime)
            else:
                self._send(b"no frame yet", "text/plain", 404)
        elif path == "/mode":
            m = q.get("m", "sdr")
            if m in ("sdr", "hdr"):
                self.frames.set_mode(m)
            self._send(b"ok", "text/plain")
        elif path == "/size":
            try:
                self.frames.set_client_size(float(q.get("w", 0)), float(q.get("h", 0)), float(q.get("dpr", 1)))
            except ValueError:
                pass
            self._send(b"ok", "text/plain")
        else:
            self._send(b"not found", "text/plain", 404)


def main() -> int:
    ap = argparse.ArgumentParser(description="Serve LightCraft's active photo to a browser on another device.")
    ap.add_argument("--control", type=int, default=7980, help="LightCraft control port (--control)")
    ap.add_argument("--port", type=int, default=8099, help="HTTP port for the viewing device")
    ap.add_argument("--size", type=int, default=0, help="final frame's long edge; 0 = from the browser")
    ap.add_argument("--host", default="0.0.0.0", help="HTTP bind address")
    ap.add_argument("--allow", default="",
                    help="comma-separated client IPs allowed to connect (default: any on the LAN)")
    ap.add_argument("--hdr-format", choices=("jxl", "avif", "jpeg"), default="jxl",
                    help="HDR encoding: PQ JXL (default, fastest), PQ AVIF, or gain-map JPEG (compatibility)")
    ap.add_argument("--hdr-quality", type=int, default=90, help="HDR encoder quality (default 90)")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args()

    out_dir = os.path.join(tempfile.gettempdir(), "lightcraft-monitor")
    os.makedirs(out_dir, exist_ok=True)

    control = Control("127.0.0.1", args.control)
    frames = Frames(control, out_dir, args.size, args.hdr_format, args.hdr_quality)
    Handler.frames = frames
    allowed = {ip.strip() for ip in args.allow.split(",") if ip.strip()}
    Handler.allow = allowed or None

    try:
        control.call("ui.inspect")
    except Exception as exc:
        print(f"cannot reach LightCraft on 127.0.0.1:{args.control}: {exc}", file=sys.stderr)
        print("start it with: lightcraft.exe --control " + str(args.control), file=sys.stderr)
        return 1

    threading.Thread(target=frames.pump, daemon=True).start()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"LightCraft monitor {__version__} on http://{args.host}:{args.port}/  "
          f"(SDR live; HDR {args.hdr_format} q{args.hdr_quality})")
    if Handler.allow:
        print("only these clients may connect:", ", ".join(sorted(Handler.allow)))
    print("drafts:", "JPEG 4:4:4 (Pillow)" if Image is not None else "PNG (Pillow not installed)")
    print("open http://<this-pc-ip>:%d/ on the viewing device" % args.port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)

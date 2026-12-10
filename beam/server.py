"""Beam web server: control panel + API for the panel/extension + media for the TV."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import mimetypes
import time
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from .caster import Caster
from .config import Config
from .kodi import Kodi
from .localmedia import LocalMedia, browse, find_external_subs, is_allowed, probe
from .torrent_api import TorrentAPI
from .torrents import TorrentManager
from .webmedia import WebMedia, b64d, content_type_for, kind_of, srt_to_vtt

log = logging.getLogger("beam")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Range, Content-Type, Origin, Accept",
    "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
}
mimetypes.add_type("application/x-mpegurl", ".m3u8")
mimetypes.add_type("video/iso.segment", ".m4s")
mimetypes.add_type("text/vtt", ".vtt")


class Beam:
    def __init__(self) -> None:
        self.config = Config()
        self.caster = Caster(self.config)
        self.local = LocalMedia(self.config)
        self.web = WebMedia(self.config)
        self.torrents = TorrentManager(self.config)
        self.tapi = TorrentAPI(self)
        self.kodi = Kodi(self.config, awake_cb=self.caster._set_awake)
        self.originals: dict[str, str] = {}  # token -> local file path (for Kodi)
        # what is playing (so the panel can show progress/resume, and to remember positions)
        self.source: dict | None = None
        self.caster.on_status = self._on_status

    # ------------------------------------------------------------------ helpers
    @property
    def use_kodi(self) -> bool:
        return self.config.data.get("output") == "kodi" and self.kodi.configured

    @property
    def player(self):
        """Where playback goes: the TV's Cast receiver, or Kodi on the TV."""
        return self.kodi if self.use_kodi else self.caster

    def local_ip(self) -> str:
        if self.use_kodi:
            import socket
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect((self.kodi.settings["host"], 8080))
                return s.getsockname()[0]
            except OSError:
                pass
            finally:
                s.close()
        return self.caster.local_ip_for_device()

    def base_url(self) -> str:
        return f"http://{self.local_ip()}:{self.config['port']}"

    def original_url(self, path: str) -> str:
        """A URL for a local file as-is (Kodi plays everything directly)."""
        import hashlib
        from urllib.parse import quote
        tok = hashlib.sha256((self.config["token"] + path).encode()).hexdigest()[:24]
        self.originals[tok] = path
        return f"{self.base_url()}/o/{tok}/{quote(Path(path).name)}"

    def _on_status(self, st) -> None:
        src = self.source
        if src and src.get("kind") == "local" and st.content_id and src.get("content_id") == st.content_id:
            t = st.adjusted_current_time
            if t is not None and st.player_state in ("PLAYING", "PAUSED"):
                now = time.time()
                if now - src.get("saved_at", 0) > 10:
                    src["saved_at"] = now
                    self.config.set_position(src["path"], t, src.get("duration"))

    # ------------------------------------------------------------------ auth
    def trusted(self, request: web.Request) -> bool:
        origin = request.headers.get("Origin", "")
        host = request.host
        same_origin = origin in ("", f"http://{host}") or origin.startswith("chrome-extension://")
        if not same_origin:
            return False  # blocks other websites from driving Beam
        remote = request.remote or ""
        try:
            if ipaddress.ip_address(remote).is_loopback:
                return True
        except ValueError:
            pass
        token = self.config["token"]
        return request.cookies.get("beam_token") == token or request.query.get("t") == token

    @web.middleware
    async def auth_mw(self, request: web.Request, handler):
        path = request.path
        public = path.startswith(("/m/", "/f/", "/p/", "/s/", "/t/", "/lv/", "/ts/", "/o/")) or path in ("/favicon.ico", "/login")
        if not public and not self.trusted(request):
            if path.startswith("/api/"):
                return web.json_response({"error": "Not authorised. Open the link shown on your Mac."}, status=401)
            return web.Response(text=LOGIN_PAGE, content_type="text/html", status=401)
        try:
            resp = await handler(request)
        except web.HTTPException:
            raise
        except (PermissionError, ValueError, RuntimeError, FileNotFoundError) as e:
            return web.json_response({"error": str(e)}, status=400)
        except Exception as e:  # noqa: BLE001
            log.exception("request failed")
            return web.json_response({"error": f"Unexpected error: {e}"}, status=500)
        if request.query.get("t") == self.config["token"] and not path.startswith("/api/"):
            resp.set_cookie("beam_token", self.config["token"], max_age=10 * 365 * 86400,
                            samesite="Strict", httponly=True)
        return resp

    # ------------------------------------------------------------------ panel / state
    async def index(self, request):
        return web.FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store"})

    async def state(self, request):
        status = await asyncio.to_thread(self.player.snapshot)
        src = self.source
        job = None
        if src and src.get("job"):
            j = self.local.jobs.get(src["job"])
            job = j.public() if j else None
        if src and not status.get("duration") and src.get("duration"):
            status["duration"] = src["duration"]
        torrent_extra = self.tapi.adjust_state(status, src)
        if src and src.get("mode") == "kodi" and src.get("kind") == "local" and status.get("time"):
            now = time.time()
            if now - src.get("saved_at", 0) > 10:
                src["saved_at"] = now
                self.config.set_position(src["path"], status["time"], status.get("duration"))
        devices = self.caster.devices()
        if self.kodi.configured:
            for d in devices:
                d["name"] += " (Cast)"
            devices.append({"uuid": "kodi", "name": f"{self.kodi.settings.get('name') or 'TV'} (Kodi)"})
        selected = "kodi" if self.use_kodi else (str(self.caster.selected) if self.caster.selected else None)
        return web.json_response({
            "devices": devices,
            "selected": selected,
            "output": "kodi" if self.use_kodi else "cast",
            "status": status,
            "source": ({**{k: v for k, v in src.items() if k in ("kind", "title", "path", "page_url", "tid")},
                        **(torrent_extra or {})} if src else None),
            "torrents": self.torrents.status() if self.torrents.ses else None,
            "job": job,
            "pages": self.web.list_pages(),
            "phone_url": f"{self.base_url()}/?t={self.config['token']}",
            "settings": {**{k: self.config[k] for k in ("media_folders", "cache_limit_gb", "web_mode", "keep_mac_awake")},
                         "torrent_upload_kbps": self.config.data.get("torrent_upload_kbps", 100),
                         "headphones_mode": bool(self.config.data.get("headphones_mode")),
                         "torrent_stop_when_done": self.config.data.get("torrent_stop_when_done", True),
                         "known_hosts": self.config.data.get("known_hosts") or [],
                         "kodi": {k: v for k, v in (self.config.data.get("kodi") or {}).items() if k != "password"}},
        })

    async def select_device(self, request):
        data = await request.json()
        if data["uuid"] == "kodi":
            self.config.set("output", "kodi")
        else:
            self.config.set("output", "cast")
            await asyncio.to_thread(self.caster.select, data["uuid"])
        return web.json_response({"ok": True})

    async def api_kodi(self, request):
        """Save + test Kodi connection details (or remove them)."""
        data = await request.json()
        if data.get("remove"):
            self.config.set("kodi", None)
            self.config.set("output", "cast")
            return web.json_response({"ok": True})
        old = self.config.data.get("kodi") or {}
        host = str(data.get("host") or "").strip()
        if not host:
            raise ValueError("Enter the TV's IP address.")
        # name it after the Cast TV at the same address, if any
        name = next((d["name"] for d in self.caster.devices() if d["host"] == host), None) or "TV"
        k = {"host": host, "port": int(data.get("port") or 8080), "user": str(data.get("user") or "kodi"),
             "password": data["password"] if data.get("password") else old.get("password", ""), "name": name}
        prev = self.config.data.get("kodi")
        self.config.set("kodi", k)
        try:
            version = await asyncio.to_thread(self.kodi.test)
        except Exception:
            self.config.set("kodi", prev)
            raise
        self.config.set("output", "kodi")
        return web.json_response({"ok": True, "version": version})

    async def control(self, request):
        data = await request.json()
        src = self.source
        if src and src.get("mode") == "live" and data["action"] in ("seek", "rel"):
            await self.tapi.live_seek(data["action"], data.get("value"))
            return web.json_response({"ok": True})
        await asyncio.to_thread(self.player.control, data["action"], data.get("value"))
        if data["action"] == "stop":
            self.source = None
        return web.json_response({"ok": True})

    async def settings(self, request):
        data = await request.json()
        if "media_folders" in data:
            folders = [str(p).strip() for p in data["media_folders"] if str(p).strip()]
            self.config.set("media_folders", folders)
        for key in ("cache_limit_gb", "web_mode", "keep_mac_awake", "torrent_upload_kbps", "torrent_stop_when_done"):
            if key in data:
                self.config.set(key, data[key])
        self.torrents.apply_limits()
        if data.get("tv_ip"):
            self.caster.add_host(str(data["tv_ip"]))
        if data.get("clear_cache"):
            self.local.clear_cache()
        return web.json_response({"ok": True})

    # ------------------------------------------------------------------ local files
    async def api_browse(self, request):
        return web.json_response(browse(request.query.get("path"), self.config.media_folders))

    async def api_probe(self, request):
        data = await request.json()
        path = data["path"]
        if not is_allowed(Path(path), self.config.media_folders):
            raise PermissionError("That file isn't inside your media folders.")
        info = await probe(path, stereo=bool(self.config.data.get("headphones_mode")))
        info["resume"] = self.config.get_position(path)
        return web.json_response(info)

    async def api_headphones(self, request):
        """Headphones mode: send stereo AAC so Google TV can route Cast audio to Bluetooth headphones.
        Restarts what's playing (at the same spot) so the change applies right away."""
        data = await request.json()
        on = bool(data.get("on"))
        self.config.set("headphones_mode", on)
        src = self.source
        restarted = False
        if src and src.get("kind") in ("local", "torrent"):
            snap = await asyncio.to_thread(self.player.snapshot)
            pos = (snap.get("time") or 0) + ((src.get("offset") or 0) if src.get("mode") == "live" else 0)
            if src["kind"] == "local":
                await self._play_local(src["path"], pos, tid=src.get("tid"))
            else:
                t = self.torrents.get(src["tid"])
                self.source = {**{k: src[k] for k in ("kind", "tid", "index", "title")}, "status": "Restarting…"}
                asyncio.create_task(self.tapi._start(t, src["index"], pos))
            restarted = True
        return web.json_response({"ok": True, "restarted": restarted,
                                  "web": bool(src and src.get("kind") == "web")})

    async def api_play_local(self, request):
        data = await request.json()
        job = await self._play_local(data["path"], float(data.get("start") or 0))
        return web.json_response({"ok": True, "job": job.public() if job else None, "kodi": job is None})

    async def _play_local(self, path: str, start: float, tid: str | None = None):
        if self.use_kodi:
            # Kodi plays the original file directly: no preparing, every track and subtitle available
            if tid is None and not is_allowed(Path(path), self.config.media_folders):
                raise PermissionError("That file isn't inside your media folders.")
            self.local.cancel_others(None)
            self.source = {"kind": "local", "path": path, "title": Path(path).stem, "mode": "kodi", "tid": tid}
            subs = [self.original_url(str(p)) for p in find_external_subs(Path(path))]
            await asyncio.to_thread(self.kodi.load, self.original_url(path), title=Path(path).stem,
                                    start=start, subs=subs)
            return None
        job = await self.local.prepare(path, allow_any=tid is not None)
        self.local.cancel_others(job.id)
        self.source = {"kind": "local", "path": path, "title": Path(path).stem, "job": job.id,
                       "duration": job.info.get("duration"), "start": start}
        if tid:
            self.source["tid"] = tid
        asyncio.create_task(self._cast_when_ready(job.id, start))
        return job

    async def _cast_when_ready(self, job_id: str, start: float) -> None:
        job = self.local.jobs[job_id]
        while job.state == "preparing":
            await asyncio.sleep(0.5)
            if not self.source or self.source.get("job") != job_id:
                return  # user picked something else
        if job.state != "ready":
            return
        base = self.base_url()
        tracks = [{
            "trackId": 100 + i, "type": "TEXT", "subtype": "SUBTITLES",
            "trackContentId": f"{base}/m/{job.id}/{s['file']}", "trackContentType": "text/vtt",
            "name": s["name"], "language": s["lang"] if s["lang"] != "und" else "en",
        } for i, s in enumerate(job.sub_tracks)]
        info = job.info
        if info["mode"] == "direct":
            ext = Path(job.path).suffix.lower()
            url = f"{base}/f/{job.id}/video{ext}"
            ctype = "video/webm" if ext == ".webm" else "video/mp4"
            extra = {}
        else:
            url = f"{base}/m/{job.id}/master.m3u8"
            ctype = "application/x-mpegurl"
            extra = {"hlsSegmentFormat": "fmp4", "hlsVideoSegmentFormat": "fmp4"}
        self.source["content_id"] = url
        try:
            await asyncio.to_thread(self.player.load, url, ctype, title=Path(job.path).stem,
                                    duration=info.get("duration"), tracks=tracks, extra=extra, start=start)
        except Exception as e:  # noqa: BLE001
            self.player.last_error = str(e)

    # ------------------------------------------------------------------ web videos
    async def api_capture(self, request):
        data = await request.json()
        self.web.add_captures(data.get("page_url", ""), data.get("page_title", ""), data.get("items", []),
                              moved_from=data.get("moved_from"))
        return web.json_response({"ok": True})

    async def api_web_clear(self, request):
        data = await request.json()
        self.web.clear(data.get("page_url"))
        return web.json_response({"ok": True})

    async def api_play_web(self, request):
        data = await request.json()
        page = None
        if data.get("id"):
            found = self.web.find_item(data["id"])
            if not found:
                raise ValueError("That video is no longer in the list; reload the page and try again.")
            page, item = found
        elif data.get("url"):
            item = {"url": data["url"], "kind": data.get("kind") or kind_of(data["url"], data.get("contentType", "")),
                    "contentType": data.get("contentType", ""), "headers": data.get("headers") or {},
                    "subs": data.get("subs") or []}
            if data.get("page_url"):
                self.web.add_captures(data["page_url"], data.get("page_title", ""),
                                      [item] + [{**s, "kind": "sub"} for s in data.get("subs") or []])
                page = self.web.pages.get(data["page_url"])
        else:
            raise ValueError("No video given")
        title = data.get("title") or (page or {}).get("title") or urlsplit(item["url"]).path.rsplit("/", 1)[-1]
        if data.get("only_these_subs"):
            page = {**(page or {}), "subs": []}  # the extension sent exactly this page's subtitles
        await self._cast_web(item, page, title, data.get("mode") or self.config["web_mode"],
                             data.get("duration"), data.get("thumb"))
        return web.json_response({"ok": True})

    async def api_resolve(self, request):
        data = await request.json()
        res = await self.web.resolve_with_ytdlp(data["url"])
        if data.get("play", True):
            await self._cast_web(res["item"], res["page"], res["page"]["title"], self.config["web_mode"],
                                 res.get("duration"), res.get("thumb"))
        return web.json_response({"ok": True, "title": res["page"]["title"]})

    async def _cast_web(self, item, page, title, mode, duration=None, thumb=None) -> None:
        base = self.base_url()
        subs = list(item.get("subs") or []) + list((page or {}).get("subs") or [])
        sess = self.web.new_session(item.get("headers") or {}, subs)
        kind = item["kind"]
        ctype = content_type_for(kind, item["url"], item.get("contentType", ""))
        extra = {}
        if kind == "hls":
            extra = await self.web.hls_formats(item["url"], sess.headers)
        url = item["url"] if mode == "direct" else self.web.relay_url(base, sess.id, item["url"])
        tracks = [{
            "trackId": 100 + i, "type": "TEXT", "subtype": "SUBTITLES",
            "trackContentId": f"{base}/s/{sess.id}/{i}.vtt", "trackContentType": "text/vtt",
            "name": s.get("label") or s.get("lang") or f"Subtitle {i + 1}", "language": s.get("lang") or "en",
        } for i, s in enumerate(subs[:20])]
        self.source = {"kind": "web", "title": title, "page_url": (page or {}).get("url"), "duration": duration}
        await asyncio.to_thread(self.player.load, url, ctype, title=title, duration=duration,
                                tracks=tracks, extra=extra, thumb=thumb)

    # ------------------------------------------------------------------ media served to the TV
    async def options(self, request):
        return web.Response(status=204, headers=CORS)

    async def serve_job_file(self, request):
        job_id, rel = request.match_info["job"], request.match_info["rel"]
        root = (self.config.cache_dir / job_id).resolve()
        f = (root / rel).resolve()
        if root not in f.parents or not f.is_file():
            raise web.HTTPNotFound(headers=CORS)
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        headers = {**CORS, "Content-Type": ctype, "Cache-Control": "no-cache"}
        if f.suffix == ".vtt":
            headers["Content-Type"] = "text/vtt; charset=utf-8"
        return web.FileResponse(f, headers=headers)

    async def serve_original(self, request):
        job = self.local.jobs.get(request.match_info["job"])
        if not job:
            raise web.HTTPNotFound(headers=CORS)
        ext = Path(job.path).suffix.lower()
        ctype = "video/webm" if ext == ".webm" else "video/mp4"
        return web.FileResponse(job.path, headers={**CORS, "Content-Type": ctype})

    async def serve_original_file(self, request):
        path = self.originals.get(request.match_info["tok"])
        if not path:
            raise web.HTTPNotFound(headers=CORS)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return web.FileResponse(path, headers={**CORS, "Content-Type": ctype})

    async def serve_sub(self, request):
        sess = self.web.sessions.get(request.match_info["sid"])
        n = int(request.match_info["n"])
        if not sess or n >= len(sess.subs):
            raise web.HTTPNotFound(headers=CORS)
        s = sess.subs[n]
        text, _ = await self.web.fetch_text(s["url"], {**sess.headers, **(s.get("headers") or {})})
        return web.Response(text=srt_to_vtt(text), content_type="text/vtt", charset="utf-8", headers=CORS)

    async def relay(self, request: web.Request):
        sess = self.web.sessions.get(request.match_info["sid"])
        if not sess:
            raise web.HTTPNotFound(headers=CORS)
        raw = request.raw_path  # keep the exact (still-encoded) path + query
        prefix = f"/p/{sess.id}/{request.match_info['host']}/"
        upstream = b64d(request.match_info["host"]) + "/" + raw[len(prefix):]
        headers = {**sess.headers, "Accept-Encoding": "identity"}
        if "Range" in request.headers:
            headers["Range"] = request.headers["Range"]
        base = self.base_url()
        try:
            up_ctx = self.web.http.get(upstream, headers=headers, allow_redirects=True)
            up = await up_ctx.__aenter__()
        except Exception as e:  # noqa: BLE001
            return web.Response(status=502, headers=CORS, text=f"Couldn't reach the video server: {e}")
        async with up:
            ctype = up.headers.get("Content-Type", "")
            final = str(up.url)
            kind = kind_of(final, ctype)
            if up.status >= 400:
                return web.Response(status=up.status, headers=CORS, text=f"Upstream error {up.status}")
            first = b""
            if kind == "file" and "video/" not in ctype and "audio/" not in ctype:
                # may still be a playlist served with a generic type
                first = await up.content.read(64 * 1024) if (up.content_length or 0) < 4_000_000 else b""
                if first.lstrip().startswith(b"#EXTM3U"):
                    kind = "hls"
            if kind in ("hls", "dash") and (up.content_length or 0) < 20_000_000:
                body = first + await up.read()
                text = body.decode("utf-8", errors="replace")
                if kind == "hls" and text.lstrip().startswith("#EXTM3U"):
                    out = self.web.rewrite_m3u8(text, final, base, sess.id)
                    return web.Response(text=out, content_type="application/x-mpegurl", headers=CORS)
                if kind == "dash" and "<MPD" in text:
                    out = self.web.rewrite_mpd(text, final, base, sess.id)
                    return web.Response(text=out, content_type="application/dash+xml", headers=CORS)
                return web.Response(body=body, content_type=ctype.split(";")[0] or None, headers=CORS)
            resp = web.StreamResponse(status=up.status, headers=CORS)
            for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
                if h in up.headers:
                    resp.headers[h] = up.headers[h]
            await resp.prepare(request)
            if request.method == "HEAD":
                return resp
            try:
                if first:
                    await resp.write(first)
                async for chunk in up.content.iter_chunked(256 * 1024):
                    await resp.write(chunk)
            except (ConnectionError, asyncio.CancelledError):
                pass  # the TV closed the connection (seek / stop) - normal
            return resp

    # ------------------------------------------------------------------ app
    def make_app(self) -> web.Application:
        app = web.Application(middlewares=[self.auth_mw])
        r = app.router
        r.add_get("/", self.index)
        r.add_get("/api/state", self.state)
        r.add_post("/api/device", self.select_device)
        r.add_post("/api/control", self.control)
        r.add_post("/api/settings", self.settings)
        r.add_post("/api/headphones", self.api_headphones)
        r.add_post("/api/kodi", self.api_kodi)
        r.add_get("/o/{tok}/{name}", self.serve_original_file)
        r.add_get("/api/browse", self.api_browse)
        r.add_post("/api/local/probe", self.api_probe)
        r.add_post("/api/local/play", self.api_play_local)
        r.add_post("/api/web/capture", self.api_capture)
        r.add_post("/api/web/play", self.api_play_web)
        r.add_post("/api/web/clear", self.api_web_clear)
        r.add_post("/api/web/resolve", self.api_resolve)
        r.add_get("/m/{job}/{rel:.+}", self.serve_job_file)
        r.add_get("/f/{job}/{name}", self.serve_original)
        r.add_get("/s/{sid}/{n:\\d+}.vtt", self.serve_sub)
        r.add_get("/p/{sid}/{host}/{tail:.*}", self.relay)
        self.tapi.routes(r)
        r.add_route("OPTIONS", "/{any:.*}", self.options)
        app.on_startup.append(self._startup)
        app.on_cleanup.append(self._cleanup)
        return app

    async def _startup(self, app) -> None:
        await self.web.start()
        await self.torrents.start()
        await asyncio.to_thread(self.caster.start)

    async def _cleanup(self, app) -> None:
        await self.web.close()
        await self.torrents.stop()
        await asyncio.to_thread(self.caster.stop)


LOGIN_PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Beam</title><body style="font-family:-apple-system,system-ui,sans-serif;background:#111;color:#eee;
display:grid;place-items:center;height:100vh;margin:0;text-align:center"><div><h2>Beam</h2>
<p>Open the phone link shown in Beam on your Mac<br>(Settings → Phone remote), or scan its QR code.</p></div>"""

"""Torrent routes for the Beam server: add/pick/play/pause/remove, plus the media URLs
the TV (and ffmpeg) read from.

Playback modes for a torrent video:
  * complete file      -> the normal "My files" pipeline (all audio tracks + subtitles)
  * MP4/WebM, 1 audio  -> streamed as-is while downloading, TV can seek freely
  * MKV & others       -> "live" mode while downloading: ffmpeg repackages the video
                          (copied, never re-encoded) + one audio track into a fragmented
                          MP4 stream. Seeking / switching audio restarts it at the new
                          position (Beam keeps track of the real playback time).
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

from .localmedia import audio_copy_ok, channels_label, lang_info, probe

log = logging.getLogger("beam.torrent")
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges"}


def shift_vtt(text: str, offset: float) -> str:
    """Move subtitle cues earlier by `offset` seconds (live mode restarts the stream at 0)."""
    if offset <= 0:
        return text

    def t2s(t: str) -> float:
        parts = t.replace(",", ".").split(":")
        parts = [float(p) for p in parts]
        while len(parts) < 3:
            parts.insert(0, 0.0)
        return parts[0] * 3600 + parts[1] * 60 + parts[2]

    def s2t(s: float) -> str:
        s = max(0.0, s)
        h, rem = divmod(s, 3600)
        m, sec = divmod(rem, 60)
        return f"{int(h):02d}:{int(m):02d}:{sec:06.3f}"

    out = []
    for block in re.split(r"\n\s*\n", text.strip()):
        m = re.search(r"([\d:.,]+)\s*-->\s*([\d:.,]+)(.*)", block)
        if not m:
            out.append(block)  # header / notes
            continue
        a, b = t2s(m.group(1)) - offset, t2s(m.group(2)) - offset
        if b <= 0:
            continue
        out.append(block.replace(m.group(0), f"{s2t(a)} --> {s2t(b)}{m.group(3)}", 1))
    return "\n\n".join(out) + "\n"


class TorrentAPI:
    def __init__(self, beam) -> None:
        self.beam = beam
        self.tm = beam.torrents
        self.live: dict[str, dict] = {}
        self.sub_cache: dict[tuple, str] = {}

    # ------------------------------------------------------------------ helpers
    def local_url(self, t, idx: int) -> str:
        name = quote(Path(self.tm.file_path(t, idx)).name)
        return f"http://127.0.0.1:{self.beam.config['port']}/t/{t.id}/{idx}/{name}"

    def tv_url(self, t, idx: int) -> str:
        return self.local_url(t, idx).replace(f"http://127.0.0.1:{self.beam.config['port']}", self.beam.base_url())

    async def sub_tracks(self, t, offset: float = 0) -> list[dict]:
        """Subtitle files that came with the torrent, as sideloaded tracks."""
        tracks = []
        for n, i in enumerate(t.sub_files[:20]):
            for _ in range(100):  # tiny files with top priority: usually there within seconds
                if self.tm.file_complete(t, i):
                    break
                await asyncio.sleep(0.1)
            if not self.tm.file_complete(t, i):
                continue
            name = Path(self.tm.file_path(t, i)).name
            lang = None
            for part in reversed(Path(name).stem.lower().replace("_", ".").split(".")[1:]):
                if lang_info(part)[1] and len(part) in (2, 3):
                    lang = part
                    break
            bcp, lname = lang_info(lang)
            tracks.append({
                "trackId": 100 + n, "type": "TEXT", "subtype": "SUBTITLES",
                "trackContentId": f"{self.beam.base_url()}/ts/{t.id}/{i}.vtt?o={offset:.3f}",
                "trackContentType": "text/vtt", "name": lname or name, "language": bcp if bcp != "und" else "en",
            })
        return tracks

    # ------------------------------------------------------------------ API
    async def api_add(self, request):
        data = await request.json()
        src = (data.get("source") or "").strip()
        if src.startswith(("http://", "https://")):
            t = await self.tm.add_torrent_url(src, self.beam.web.http)
        else:
            t = self.tm.add(src)
        return web.json_response({"ok": True, "id": t.id})

    async def api_files(self, request):
        t = self.tm.get(request.match_info["tid"])
        return web.json_response({"files": self.tm.files(t), "selected": t.selected})

    async def api_action(self, request):
        data = await request.json()
        t = self.tm.get(data["id"])
        act = data["action"]
        if act == "pause":
            t.handle.pause()
        elif act == "resume":
            t.handle.resume()
        elif act == "remove":
            src = self.beam.source or {}
            if src.get("tid") == t.id:
                try:
                    await asyncio.to_thread(self.beam.player.control, "stop")
                except Exception:  # noqa: BLE001
                    pass
                self.beam.source = None
            self.tm.remove(t.id, delete_files=True)
        else:
            raise ValueError("Unknown action")
        return web.json_response({"ok": True})

    async def api_play(self, request):
        data = await request.json()
        t = self.tm.get(data["id"])
        idx = int(data["index"])
        if t.selected != idx:
            self.tm.select(t.id, idx)
        self.beam.local.cancel_others(None)
        self.beam.source = {"kind": "torrent", "tid": t.id, "index": idx,
                            "title": Path(self.tm.file_path(t, idx)).stem, "status": "Reading video info…"}
        asyncio.create_task(self._start(t, idx, float(data.get("start") or 0)))
        return web.json_response({"ok": True})

    async def _start(self, t, idx: int, start: float) -> None:
        beam = self.beam
        src = beam.source
        try:
            path = str(self.tm.file_path(t, idx))
            if beam.use_kodi:
                # Kodi reads the file over HTTP while it downloads; it handles any format itself
                subs = [self.tv_url(t, i) for i in t.sub_files[:10]]
                for i in t.sub_files[:10]:  # tiny files with top priority
                    for _ in range(50):
                        if self.tm.file_complete(t, i):
                            break
                        await asyncio.sleep(0.1)
                src.update(status=None, mode="kodi")
                await asyncio.to_thread(beam.kodi.load, self.tv_url(t, idx), title=src["title"], start=start, subs=subs)
                return
            if self.tm.file_complete(t, idx):
                # fully downloaded: same pipeline as your own files (all tracks, embedded subtitles)
                job = await beam.local.prepare(path, allow_any=True)
                beam.source = {"kind": "local", "path": path, "title": Path(path).stem, "job": job.id,
                               "duration": job.info.get("duration"), "tid": t.id}
                await beam._cast_when_ready(job.id, start)
                return
            stereo = bool(beam.config.data.get("headphones_mode"))
            info = await asyncio.wait_for(probe(self.local_url(t, idx), stereo=stereo), timeout=180)
            if beam.source is not src:
                return
            if not info["playable"]:
                raise RuntimeError("Can't play without re-encoding: " + "; ".join(info["problems"]))
            src["info"] = info
            src["duration"] = info.get("duration")
            if info["mode"] == "direct":
                subs = await self.sub_tracks(t)
                url = self.tv_url(t, idx)
                src.update(status=None, content_id=url, mode="direct")
                ext = Path(path).suffix.lower()
                await asyncio.to_thread(beam.player.load, url, "video/webm" if ext == ".webm" else "video/mp4",
                                        title=src["title"], duration=info.get("duration"), tracks=subs, start=start)
            else:
                default = next((i for i, a in enumerate(info["audios"]) if a["default"]), 0)
                src.update(mode="live", audio=default, status=None)
                await self.load_live(start, default)
        except Exception as e:  # noqa: BLE001
            log.exception("torrent play failed")
            if beam.source is src:
                src["status"] = None
            beam.player.last_error = f"Couldn't start the torrent video: {e}"

    async def load_live(self, start: float, audio: int) -> None:
        beam = self.beam
        src = beam.source
        t = self.tm.get(src["tid"])
        info = src["info"]
        dur = info.get("duration") or 0
        start = max(0.0, min(start, dur - 5 if dur else start))
        sid = secrets.token_urlsafe(10)
        self.live = {sid: {"tid": t.id, "index": src["index"], "start": start, "audio": audio, "info": info}}
        url = f"{beam.base_url()}/lv/{sid}.mp4"
        src.update(offset=start, audio=audio, content_id=url)
        subs = await self.sub_tracks(t, offset=start)
        await asyncio.to_thread(beam.player.load, url, "video/mp4", title=src["title"], tracks=subs, start=0)

    async def api_audio(self, request):
        """Switch audio track in live mode (restarts the stream at the current position)."""
        data = await request.json()
        src = self.beam.source
        if not src or src.get("mode") != "live":
            raise ValueError("Audio switching here is only for torrents that are still downloading.")
        snap = await asyncio.to_thread(self.beam.player.snapshot)
        pos = (src.get("offset") or 0) + (snap.get("time") or 0)
        await self.load_live(pos, int(data["audio"]))
        return web.json_response({"ok": True})

    async def live_seek(self, action: str, value) -> None:
        src = self.beam.source
        snap = await asyncio.to_thread(self.beam.player.snapshot)
        cur = (src.get("offset") or 0) + (snap.get("time") or 0)
        target = float(value) if action == "seek" else cur + float(value)
        await self.load_live(target, src.get("audio") or 0)

    def adjust_state(self, status: dict, src: dict | None) -> dict | None:
        """Real playback time/duration and audio choices for the panel."""
        if not src or src.get("kind") != "torrent":
            return None
        extra = {"status_text": src.get("status"), "mode": src.get("mode")}
        if src.get("duration"):
            status["duration"] = src["duration"]
        if src.get("mode") == "live":
            if status.get("time") is not None:
                status["time"] += src.get("offset") or 0
            status["can_seek"] = True
            info = src.get("info") or {}
            extra["audio_options"] = []
            for i, a in enumerate(info.get("audios", [])):
                _, lname = lang_info(a.get("lang"))
                label = (lname or f"Track {i + 1}") + " – " + (a.get("title") or
                                                               f"{a['codec'].upper()} {channels_label(a.get('channels'))}")
                extra["audio_options"].append({"index": i, "label": label, "active": i == src.get("audio")})
        t = self.tm.torrents.get(src.get("tid"))
        if t and t.selected is not None and t.handle.torrent_file():
            size = self.tm.file_size(t, t.selected)
            extra["downloaded"] = t.handle.file_progress()[t.selected] / size if size else 0
            extra["down_rate"] = t.handle.status().download_rate
        return extra

    # ------------------------------------------------------------------ media for the TV / ffmpeg
    async def serve_file(self, request):
        t = self.tm.torrents.get(request.match_info["tid"])
        if not t or not t.handle.torrent_file():
            raise web.HTTPNotFound(headers=CORS)
        idx = int(request.match_info["idx"])
        size = self.tm.file_size(t, idx)
        start, end = 0, size
        status = 200
        rng = request.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) + 1 if m.group(2) else size
            else:  # suffix range: last N bytes
                start = max(0, size - int(m.group(2)))
            end = min(end, size)
            if start >= size:
                return web.Response(status=416, headers={**CORS, "Content-Range": f"bytes */{size}"})
            status = 206
        ext = Path(self.tm.file_path(t, idx)).suffix.lower()
        ctype = {".webm": "video/webm", ".mkv": "video/x-matroska"}.get(ext, "video/mp4")
        headers = {**CORS, "Content-Type": ctype, "Accept-Ranges": "bytes", "Content-Length": str(end - start)}
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        resp = web.StreamResponse(status=status, headers=headers)
        await resp.prepare(request)
        if request.method == "HEAD":
            return resp
        try:
            async for chunk in self.tm.read_range(t, idx, start, end):
                await resp.write(chunk)
        except (ConnectionError, asyncio.CancelledError):
            pass
        except TimeoutError as e:
            log.warning("%s", e)
        return resp

    async def serve_live(self, request):
        sess = self.live.get(request.match_info["sid"])
        if not sess:
            raise web.HTTPNotFound(headers=CORS)
        t = self.tm.get(sess["tid"])
        info = sess["info"]
        v = info["video"]
        a_i = sess["audio"]
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error"]
        if sess["start"] > 0:
            cmd += ["-ss", f"{sess['start']:.3f}"]
        cmd += ["-i", self.local_url(t, sess["index"]), "-map", f"0:{v['index']}", "-c:v", "copy"]
        if v["codec"] == "hevc":
            cmd += ["-tag:v", "hvc1"]
        if info["audios"]:
            a = info["audios"][a_i]
            cmd += ["-map", f"0:{a['index']}"]
            stereo = bool(self.beam.config.data.get("headphones_mode"))
            if audio_copy_ok(a["codec"], a.get("channels"), stereo) and a["codec"] != "flac":
                cmd += ["-c:a", "copy"]
            elif stereo:
                cmd += ["-c:a", "aac", "-b:a", "224k", "-ac", "2"]
            elif (a.get("channels") or 2) > 2:
                cmd += ["-c:a", "eac3", "-b:a", "640k", "-ac", str(min(a.get("channels") or 6, 6))]
            else:
                cmd += ["-c:a", "aac", "-b:a", "256k"]
        cmd += ["-f", "mp4", "-movflags", "frag_keyframe+empty_moov+delay_moov+default_base_moof", "pipe:1"]
        log.info("live: %s", " ".join(cmd))
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        resp = web.StreamResponse(status=200, headers={**CORS, "Content-Type": "video/mp4", "Cache-Control": "no-store"})
        await resp.prepare(request)
        if request.method == "HEAD":
            proc.kill()
            return resp
        try:
            while True:
                chunk = await proc.stdout.read(256 * 1024)
                if not chunk:
                    break
                await resp.write(chunk)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            err = (await proc.stderr.read()).decode(errors="replace").strip()
            if err and proc.returncode not in (0, -9):
                log.warning("live remux: %s", err[-400:])
        return resp

    async def serve_sub(self, request):
        t = self.tm.torrents.get(request.match_info["tid"])
        if not t:
            raise web.HTTPNotFound(headers=CORS)
        idx = int(request.match_info["idx"])
        key = (t.id, idx)
        if key not in self.sub_cache:
            path = str(self.tm.file_path(t, idx))
            for enc in (None, "CP1252"):
                args = ["ffmpeg", "-v", "error", "-nostdin"] + (["-sub_charenc", enc] if enc else []) + \
                       ["-i", path, "-f", "webvtt", "pipe:1"]
                proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                            stderr=asyncio.subprocess.PIPE)
                out, _ = await proc.communicate()
                if proc.returncode == 0 and out:
                    self.sub_cache[key] = out.decode("utf-8", errors="replace")
                    break
            else:
                raise web.HTTPNotFound(headers=CORS)
        offset = float(request.query.get("o") or 0)
        return web.Response(text=shift_vtt(self.sub_cache[key], offset), content_type="text/vtt",
                            charset="utf-8", headers=CORS)

    def routes(self, r) -> None:
        r.add_post("/api/torrent/add", self.api_add)
        r.add_get("/api/torrent/{tid}/files", self.api_files)
        r.add_post("/api/torrent/action", self.api_action)
        r.add_post("/api/torrent/play", self.api_play)
        r.add_post("/api/source/audio", self.api_audio)
        r.add_get("/t/{tid}/{idx:\\d+}/{name}", self.serve_file)
        r.add_get("/lv/{sid}.mp4", self.serve_live)
        r.add_get("/ts/{tid}/{idx:\\d+}.vtt", self.serve_sub)

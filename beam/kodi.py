"""Kodi on the TV as a player for Beam (via Kodi's JSON-RPC web interface).

Why: the TV's built-in Cast player ignores Bluetooth headphones. Kodi is an ordinary
TV app, so its sound follows the TV's audio output (headphones included). Kodi also
plays MKV / DTS / TrueHD / image subtitles directly, so nothing needs preparing.

Kodi must be open on the TV, with
Settings → Services → Control → "Allow remote control via HTTP" turned on.
Exposes the same interface as Caster: load(), control(), snapshot(), last_error.
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("beam.kodi")


def _t(sec: float) -> dict:
    sec = max(0.0, float(sec))
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return {"hours": h, "minutes": m, "seconds": s, "milliseconds": int((sec - int(sec)) * 1000)}


def _secs(t: dict | None) -> float | None:
    if not t:
        return None
    return t.get("hours", 0) * 3600 + t.get("minutes", 0) * 60 + t.get("seconds", 0) + t.get("milliseconds", 0) / 1000


class KodiError(RuntimeError):
    pass


class Kodi:
    def __init__(self, config, awake_cb=None) -> None:
        self.config = config
        self.last_error: str | None = None
        self.awake_cb = awake_cb
        self._cache: tuple[float, dict] | None = None
        self._lock = threading.Lock()
        self.pending_subs: list[str] = []

    # ------------------------------------------------------------------ connection
    @property
    def settings(self) -> dict:
        return self.config.data.get("kodi") or {}

    @property
    def configured(self) -> bool:
        return bool(self.settings.get("host"))

    def rpc(self, method: str, params: dict | None = None, timeout: float = 4):
        k = self.settings
        if not k.get("host"):
            raise KodiError("Kodi isn't set up yet (Settings → Kodi on the TV).")
        url = f"http://{k['host']}:{k.get('port') or 8080}/jsonrpc"
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        if k.get("user") or k.get("password"):
            tok = base64.b64encode(f"{k.get('user', '')}:{k.get('password', '')}".encode()).decode()
            req.add_header("Authorization", "Basic " + tok)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise KodiError("Kodi rejected the username/password (Settings → Kodi on the TV).")
            raise KodiError(f"Kodi answered with an error ({e.code}).")
        except (urllib.error.URLError, OSError, TimeoutError):
            raise KodiError("Can't reach Kodi. Open Kodi on the TV (and check that "
                            "Settings → Services → Control → 'Allow remote control via HTTP' is on).")
        if "error" in data:
            raise KodiError(f"Kodi: {data['error'].get('message')} ({method})")
        return data.get("result")

    def test(self) -> str:
        self.rpc("JSONRPC.Ping")
        info = self.rpc("Application.GetProperties", {"properties": ["name", "version"]})
        v = info.get("version", {})
        return f"{info.get('name', 'Kodi')} {v.get('major', '')}.{v.get('minor', '')}"

    def _player(self) -> int | None:
        for p in self.rpc("Player.GetActivePlayers") or []:
            if p.get("type") == "video":
                return p["playerid"]
        return None

    # ------------------------------------------------------------------ playback
    def load(self, url: str, content_type: str = "", *, title: str = "", duration=None, tracks=None,
             extra=None, start: float = 0, thumb=None, subs: list[str] | None = None) -> None:
        """Play `url` on Kodi. `tracks` (Cast-style sideloaded subtitle tracks) are added as
        external subtitles once playback starts; `start` seeks after it opens."""
        self.last_error = None
        sub_urls = list(subs or []) + [t["trackContentId"] for t in (tracks or []) if t.get("type") == "TEXT"]
        self.rpc("Player.Open", {"item": {"file": url}}, timeout=10)
        if self.awake_cb:
            self.awake_cb(True)
        threading.Thread(target=self._after_open, args=(start, sub_urls), daemon=True).start()

    def _after_open(self, start: float, sub_urls: list[str]) -> None:
        """Wait for Kodi to start playing, then seek / add subtitles."""
        try:
            pid = None
            for _ in range(120):  # up to a minute (torrents may need a while for the first pieces)
                pid = self._player()
                if pid is not None:
                    props = self.rpc("Player.GetProperties", {"playerid": pid, "properties": ["totaltime"]})
                    if _secs(props.get("totaltime")):
                        break
                time.sleep(0.5)
            if pid is None:
                return
            if start and start > 1:
                self._seek(pid, start)
            for u in sub_urls[:10]:
                try:
                    self.rpc("Player.AddSubtitle", {"playerid": pid, "subtitle": u})
                except KodiError as e:
                    log.info("Kodi couldn't add subtitle %s: %s", u, e)
                    break  # older Kodi without Player.AddSubtitle
            if sub_urls:  # leave subtitles off until picked
                try:
                    self.rpc("Player.SetSubtitle", {"playerid": pid, "subtitle": "off"})
                except KodiError:
                    pass
        except KodiError as e:
            self.last_error = str(e)

    def _seek(self, pid: int, sec: float) -> None:
        try:
            self.rpc("Player.Seek", {"playerid": pid, "value": {"time": _t(sec)}})
        except KodiError:
            self.rpc("Player.Seek", {"playerid": pid, "value": _t(sec)})  # older Kodi

    def control(self, action: str, value=None) -> None:
        self._cache = None
        if action == "volume":
            self.rpc("Application.SetVolume", {"volume": int(round(float(value) * 100))})
            return
        if action == "mute":
            self.rpc("Application.SetMute", {"mute": bool(value)})
            return
        pid = self._player()
        if pid is None:
            if action == "stop":
                return
            raise KodiError("Nothing is playing on Kodi.")
        if action in ("play", "pause", "toggle"):
            self.rpc("Player.PlayPause", {"playerid": pid, "play": {"play": True, "pause": False}.get(action, "toggle")})
        elif action == "stop":
            self.rpc("Player.Stop", {"playerid": pid})
            if self.awake_cb:
                self.awake_cb(False)
        elif action == "seek":
            self._seek(pid, float(value))
        elif action == "rel":
            p = self.rpc("Player.GetProperties", {"playerid": pid, "properties": ["time"]})
            self._seek(pid, (_secs(p.get("time")) or 0) + float(value))
        elif action == "tracks":
            ids = [int(x) for x in (value or [])]
            audio = [i - 1000 for i in ids if 1000 <= i < 2000]
            text = [i - 2000 for i in ids if i >= 2000]
            if audio:
                self.rpc("Player.SetAudioStream", {"playerid": pid, "stream": audio[0]})
            if text:
                self.rpc("Player.SetSubtitle", {"playerid": pid, "subtitle": text[0], "enable": True})
            else:
                self.rpc("Player.SetSubtitle", {"playerid": pid, "subtitle": "off"})
        else:
            raise ValueError(f"Unknown action {action}")

    # ------------------------------------------------------------------ status
    def snapshot(self) -> dict:
        now = time.time()
        if self._cache and now - self._cache[0] < 0.6:
            return self._cache[1]
        name = self.settings.get("name") or "TV"
        try:
            app = self.rpc("Application.GetProperties", {"properties": ["volume", "muted"]}, timeout=2)
            pid = self._player()
            snap = {"connected": True, "device": f"{name} (Kodi)", "app": "Kodi",
                    "volume": (app.get("volume") or 0) / 100, "muted": app.get("muted"),
                    "state": "IDLE", "time": None, "duration": None, "title": None, "tracks": [],
                    "can_seek": False, "error": self.last_error}
            if pid is not None:
                p = self.rpc("Player.GetProperties", {"playerid": pid, "properties": [
                    "time", "totaltime", "speed", "audiostreams", "currentaudiostream",
                    "subtitles", "currentsubtitle", "subtitleenabled", "canseek"]}, timeout=2)
                item = self.rpc("Player.GetItem", {"playerid": pid, "properties": ["title", "file"]}, timeout=2)
                it = (item or {}).get("item", {})
                cur_a = (p.get("currentaudiostream") or {}).get("index")
                cur_s = (p.get("currentsubtitle") or {}).get("index") if p.get("subtitleenabled") else None
                tracks = []
                for a in p.get("audiostreams") or []:
                    label = a.get("name") or a.get("language") or f"Track {a['index'] + 1}"
                    if a.get("codec"):
                        label += f" ({a['codec'].upper()}{' ' + str(a['channels']) + 'ch' if a.get('channels') else ''})"
                    tracks.append({"id": 1000 + a["index"], "type": "AUDIO", "name": label,
                                   "language": a.get("language") or "", "active": a["index"] == cur_a})
                for s in p.get("subtitles") or []:
                    label = s.get("name") or s.get("language") or f"Subtitle {s['index'] + 1}"
                    if s.get("isforced"):
                        label += " (forced)"
                    tracks.append({"id": 2000 + s["index"], "type": "TEXT", "name": label,
                                   "language": s.get("language") or "", "active": s["index"] == cur_s})
                total = _secs(p.get("totaltime"))
                snap.update({
                    "state": "PLAYING" if p.get("speed") else "PAUSED",
                    "time": _secs(p.get("time")), "duration": total or None,
                    "title": it.get("title") or it.get("label"), "content_id": it.get("file"),
                    "tracks": tracks, "can_seek": p.get("canseek", True),
                })
                if not total:
                    snap["state"] = "BUFFERING"
            elif self.awake_cb:
                self.awake_cb(False)
        except KodiError as e:
            snap = {"connected": False, "device": f"{name} (Kodi)", "error": str(e)}
        self._cache = (now, snap)
        return snap

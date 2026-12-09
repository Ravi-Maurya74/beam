"""Finds Chromecast / Google TV devices and controls playback on them."""
from __future__ import annotations

import logging
import socket
import subprocess
import sys
import threading
import time
from uuid import UUID

import pychromecast
from pychromecast.error import NotConnected, PyChromecastError, RequestFailed
import zeroconf
from pychromecast.controllers.media import DefaultMediaReceiverController, MediaStatusListener
from pychromecast.discovery import CastBrowser, SimpleCastListener

log = logging.getLogger("beam.cast")

ERROR_CODES = {
    100: "The TV couldn't play this media (unknown error)",
    101: "Playback was aborted",
    102: "The TV couldn't decode this media",
    103: "Network error while the TV was loading the video",
    104: "The TV doesn't support this video format",
    110: "Source not supported by the TV",
    200: "The TV couldn't load this media",
    311: "Network error: the TV couldn't reach the video address",
    321: "The video server refused the TV (try 'Relay through Mac' mode)",
    411: "Couldn't load the stream manifest",
    905: "The TV couldn't load the media (load failed)",
}


class _Listener(MediaStatusListener):
    def __init__(self, caster: "Caster") -> None:
        self.caster = caster

    def new_media_status(self, status) -> None:
        self.caster._on_status(status)

    def load_media_failed(self, queue_item_id: int, error_code: int) -> None:
        msg = ERROR_CODES.get(error_code, f"The TV couldn't play this (error {error_code})")
        log.warning("Load failed: %s %s", error_code, msg)
        self.caster.last_error = msg


class Caster:
    def __init__(self, config) -> None:
        self.config = config
        self.zconf = zeroconf.Zeroconf()
        # Known TV addresses are polled directly too, so the TV is found even when
        # macOS / the router drops the mDNS discovery packets.
        known = list(config.data.get("known_hosts") or [])
        self.browser = CastBrowser(SimpleCastListener(self._added, self._removed, self._changed), self.zconf,
                                   known_hosts=known or None)
        self.lock = threading.RLock()
        self.cast: pychromecast.Chromecast | None = None
        self.dmr: DefaultMediaReceiverController | None = None
        self.selected: UUID | None = None
        self.last_error: str | None = None
        self.on_status = None  # optional callback(status)
        self._caffeinate: subprocess.Popen | None = None
        self.net_problem: str | None = None

    # ---------- discovery ----------
    def start(self) -> None:
        log.info("Looking for TVs on the network… (known TV addresses: %s)",
                 self.config.data.get("known_hosts") or "none yet")
        self.browser.start_discovery()
        threading.Thread(target=self._net_watch, daemon=True).start()

    def _net_watch(self) -> None:
        """If no TV shows up, find out why (macOS's Local Network privacy setting is the usual cause)."""
        import errno
        time.sleep(8)
        stuck = 0
        while True:
            if self.cast and not self._healthy():
                stuck += 1
                if stuck >= 2:
                    stuck = 0
                    try:
                        self.reconnect()
                    except Exception as e:  # noqa: BLE001
                        log.warning("Reconnect failed: %s", e)
            else:
                stuck = 0
            if self.cast or self.browser.devices:
                self.net_problem = None
            else:
                hosts = list(self.config.data.get("known_hosts") or [])
                problem = None
                for h in hosts:
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    s.settimeout(3)
                    try:
                        s.connect((h, 8009))
                        log.info("TV address %s answers on the Cast port, waiting for its details…", h)
                    except OSError as e:
                        log.warning("Can't reach TV address %s: %s", h, e)
                        if e.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EPERM, errno.EACCES):
                            problem = ("macOS is blocking Beam from your local network. Open System Settings → "
                                       "Privacy & Security → Local Network and turn on Python/Terminal, "
                                       "or start Beam from Terminal (see README).")
                        else:
                            problem = f"The TV at {h} isn't answering ({e.strerror or e}). Is it on and on this Wi-Fi?"
                    finally:
                        s.close()
                if not hosts:
                    log.info("Still no TV found by discovery.")
                self.net_problem = problem
            time.sleep(15)

    def add_host(self, ip: str) -> None:
        """Remember a TV's IP address and poll it directly."""
        ip = ip.strip()
        if not ip:
            return
        hosts = [h for h in (self.config.data.get("known_hosts") or []) if h != ip]
        hosts = ([ip] + hosts)[:5]
        self.config.set("known_hosts", hosts)
        self.browser.host_browser.update_hosts(hosts)
        log.info("Added TV address %s; polling it directly", ip)

    def _added(self, uuid, service) -> None:
        info = self.browser.devices.get(uuid)
        if info:
            log.info("Found TV: %s (%s)", info.friendly_name, info.host)
            if info.host and info.host not in (self.config.data.get("known_hosts") or []):
                hosts = ([info.host] + list(self.config.data.get("known_hosts") or []))[:5]
                self.config.set("known_hosts", hosts)
        self._changed(uuid, service)

    def stop(self) -> None:
        self._set_awake(False)
        try:
            self.browser.stop_discovery()
        except Exception:
            pass

    def _changed(self, uuid, _service) -> None:
        default = self.config["default_device"]
        if self.selected is None and (default is None or str(uuid) == default):
            threading.Thread(target=self._try_select, args=(str(uuid),), daemon=True).start()

    def _try_select(self, uuid: str) -> None:
        try:
            self.select(uuid)
        except Exception as e:  # noqa: BLE001
            log.exception("Couldn't connect to the TV")
            self.last_error = f"Couldn't connect to the TV: {e}"

    def _removed(self, uuid, _service, info) -> None:
        log.info("TV went away: %s", getattr(info, "friendly_name", uuid))

    def devices(self) -> list[dict]:
        out = []
        for uuid, info in list(self.browser.devices.items()):
            out.append({
                "uuid": str(uuid),
                "name": info.friendly_name or info.host,
                "model": info.model_name,
                "host": info.host,
                "is_group": info.cast_type == "group",
            })
        out.sort(key=lambda d: d["name"].lower())
        return out

    def select(self, uuid: str) -> None:
        with self.lock:
            if self.selected and str(self.selected) == uuid and self._healthy():
                return
            info = self.browser.devices.get(UUID(uuid))
            if not info:
                raise ValueError("Device not found")
            if self.cast:
                try:
                    self.cast.disconnect(timeout=2)
                except Exception:
                    pass
            cast = pychromecast.get_chromecast_from_cast_info(info, self.zconf)
            cast.wait(timeout=15)
            cast.media_controller.register_status_listener(_Listener(self))
            # loads always go to Google's Default Media Receiver (not e.g. a YouTube app that happens to be open)
            self.dmr = DefaultMediaReceiverController()
            cast.socket_client.register_handler(self.dmr)
            self.cast = cast
            self.selected = UUID(uuid)
            self.config.set("default_device", uuid)
            log.info("Connected to %s", info.friendly_name)

    def local_ip_for_device(self) -> str:
        """The Mac's address on the network the TV is on (the TV fetches media from it)."""
        host = None
        if self.cast:
            host = self.cast.cast_info.host
        target = host or "8.8.8.8"
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((target, 8009))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"
        finally:
            s.close()

    # ---------- playback ----------
    def _healthy(self) -> bool:
        try:
            return bool(self.cast) and self.cast.socket_client.is_connected
        except Exception:  # noqa: BLE001
            return False

    def reconnect(self) -> None:
        """Throw away a stuck connection (e.g. after the Mac slept or Wi-Fi changed) and connect afresh."""
        with self.lock:
            uuid = str(self.selected) if self.selected else self.config["default_device"]
            old, self.cast, self.selected = self.cast, None, None
            if old:
                threading.Thread(target=lambda: old.disconnect(timeout=2), daemon=True).start()
            log.info("Reconnecting to the TV…")
            if uuid and UUID(uuid) in self.browser.devices:
                self.select(uuid)

    def _require(self) -> pychromecast.Chromecast:
        if self.cast and not self._healthy():
            # give an in-progress reconnect a moment, then start over
            for _ in range(15):
                time.sleep(0.2)
                if self._healthy():
                    break
            else:
                try:
                    self.reconnect()
                except Exception as e:  # noqa: BLE001
                    log.warning("Reconnect failed: %s", e)
                    self.cast, self.selected = None, None
        if not self.cast:
            # not connected yet: connect to the remembered TV, or the only one found
            devs = self.devices()
            default = self.config["default_device"]
            pick = next((d["uuid"] for d in devs if d["uuid"] == default), None) or (devs[0]["uuid"] if devs else None)
            if not pick:
                raise RuntimeError("No TV found. Make sure the TV is on and on the same Wi-Fi.")
            try:
                self.select(pick)
            except PyChromecastError as e:
                raise RuntimeError(f"Couldn't connect to the TV ({e}). Is it on? Is a VPN running on the Mac?")
            self.last_error = None
        return self.cast

    def _retry(self, fn):
        """Run a TV command; if the connection turned out to be dead, reconnect once and retry."""
        try:
            return fn()
        except NotConnected:
            log.info("Connection to the TV was stale; reconnecting and retrying")
            self.reconnect()
            if not self._healthy():
                raise RuntimeError("Couldn't reconnect to the TV. Is it on? Is a VPN running on the Mac?")
            return fn()

    def load(self, url: str, content_type: str, *, title: str, duration: float | None = None,
             tracks: list[dict] | None = None, extra: dict | None = None,
             start: float = 0, thumb: str | None = None) -> None:
        self._require()
        self.last_error = None
        media_info: dict = dict(extra or {})
        if duration:
            media_info["duration"] = duration
        if tracks:
            media_info["tracks"] = tracks
            media_info["textTrackStyle"] = {
                "backgroundColor": "#00000000",
                "foregroundColor": "#FFFFFFFF",
                "edgeType": "OUTLINE",
                "edgeColor": "#000000FF",
                "fontScale": 1.0,
            }
        self._retry(lambda: self.dmr.play_media(url, content_type, title=title, thumb=thumb,
                      current_time=start or 0, autoplay=True,
                      stream_type="BUFFERED", media_info=media_info))
        self._set_awake(True)

    def control(self, action: str, value=None) -> None:
        self._require()
        try:
            self._retry(lambda: self._control(action, value))
        except RequestFailed:
            if action != "stop":  # "stop" with nothing playing is fine
                raise

    def _control(self, action: str, value=None) -> None:
        cast = self.cast
        mc = cast.media_controller
        st = mc.status
        if action == "play":
            mc.play()
        elif action == "pause":
            mc.pause()
        elif action == "toggle":
            mc.pause() if st.player_state == "PLAYING" else mc.play()
        elif action == "stop":
            mc.stop()
            self._set_awake(False)
        elif action == "seek":
            mc.seek(max(0.0, float(value)))
        elif action == "rel":
            cur = st.adjusted_current_time or 0
            mc.seek(max(0.0, cur + float(value)))
        elif action == "volume":
            cast.set_volume(max(0.0, min(1.0, float(value))))
        elif action == "mute":
            cast.set_volume_muted(bool(value))
        elif action == "tracks":
            ids = [int(x) for x in (value or [])]
            mc._send_command({"type": "EDIT_TRACKS_INFO", "activeTrackIds": ids}, None)
        else:
            raise ValueError(f"Unknown action {action}")

    # ---------- status ----------
    def _on_status(self, status) -> None:
        if status.player_state in ("PLAYING", "BUFFERING", "PAUSED"):
            self._set_awake(True)
        elif status.player_state == "IDLE":
            if status.idle_reason == "ERROR" and not self.last_error:
                self.last_error = "The TV stopped with an error while playing."
            self._set_awake(False)
        if self.on_status:
            try:
                self.on_status(status)
            except Exception:
                log.exception("status callback failed")

    def snapshot(self) -> dict:
        cast = self.cast
        if not cast:
            return {"connected": False, "error": self.net_problem or self.last_error}
        mc = cast.media_controller
        st = mc.status
        cs = cast.status
        tracks = []
        active = set(st.current_subtitle_tracks or [])
        for t in st.subtitle_tracks or []:
            if t.get("type") not in ("AUDIO", "TEXT"):
                continue
            tracks.append({
                "id": t.get("trackId"),
                "type": t.get("type"),
                "name": t.get("name") or "",
                "language": t.get("language") or "",
                "active": t.get("trackId") in active,
            })
        idle = st.player_state in (None, "UNKNOWN", "IDLE")
        return {
            "connected": True,
            "device": cast.cast_info.friendly_name,
            "app": cast.app_display_name,
            "state": st.player_state or "IDLE",
            "idle_reason": st.idle_reason,
            "time": None if idle else st.adjusted_current_time,
            "duration": st.duration,
            "title": (st.media_metadata or {}).get("title"),
            "content_id": st.content_id,
            "volume": cs.volume_level if cs else None,
            "muted": cs.volume_muted if cs else None,
            "tracks": tracks,
            "can_seek": st.supports_seek,
            "error": self.last_error,
        }

    # ---------- keep the Mac awake while the TV streams from it ----------
    def _set_awake(self, on: bool) -> None:
        if sys.platform != "darwin" or not self.config["keep_mac_awake"]:
            return
        if on and (self._caffeinate is None or self._caffeinate.poll() is not None):
            self._caffeinate = subprocess.Popen(["caffeinate", "-i", "-s"])
        elif not on and self._caffeinate is not None:
            self._caffeinate.terminate()
            self._caffeinate = None


def wait_for_devices(caster: Caster, seconds: float = 4) -> None:
    end = time.time() + seconds
    while time.time() < end and not caster.browser.devices:
        time.sleep(0.2)

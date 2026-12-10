"""Torrent streaming for Beam (libtorrent).

How it works:
  * A magnet link (or .torrent URL) is added with every file set to "don't download".
  * When you pick a video, only that file (plus small subtitle files next to it) is
    downloaded, in playback order, with the first and last pieces fetched first
    (players read the end of MP4/MKV files to find the index).
  * Beam serves the file over HTTP like any other file. A request for bytes that
    haven't arrived yet waits for them; those pieces are moved to the front of the
    queue ("piece deadlines"), so seeking jumps the download to the new position.
  * Uploading is limited (Settings) and stops once the download finishes, if you
    choose (default).
"""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("beam.torrent")

try:
    import libtorrent as lt
except ImportError:  # pragma: no cover
    lt = None

VIDEO_EXTS = {".mp4", ".m4v", ".mkv", ".mov", ".webm", ".avi", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg"}
SUB_EXTS = {".srt", ".vtt", ".ass", ".ssa"}
READAHEAD_BYTES = 40 * 1024 * 1024   # keep ~40 MB ahead of the player at top priority
WAIT_TIMEOUT = 180                   # give up on a request if a piece doesn't arrive in 3 min

STATES = {
    "checking_files": "Checking files", "downloading_metadata": "Finding torrent info",
    "downloading": "Downloading", "finished": "Downloaded", "seeding": "Downloaded",
    "checking_resume_data": "Checking files", "allocating": "Preparing",
}


def _meta(h) -> bool:
    return h.torrent_file() is not None


@dataclass
class Torrent:
    id: str                       # random id used in URLs (not the info-hash)
    source: str                   # magnet URI or "file:<path to .torrent>"
    handle: "lt.torrent_handle"
    save_path: Path
    added: float = field(default_factory=time.time)
    selected: int | None = None   # file index being watched
    sub_files: list[int] = field(default_factory=list)
    last_read: float = 0.0
    finished_at: float | None = None
    applied: bool = False         # selection applied (needs the file list first)


class TorrentManager:
    def __init__(self, config) -> None:
        self.config = config
        self.torrents: dict[str, Torrent] = {}
        self.ses = None
        self._task: asyncio.Task | None = None

    @property
    def available(self) -> bool:
        return lt is not None

    @property
    def root(self) -> Path:
        p = self.config.cache_dir.parent / (self.config.cache_dir.name + "-torrents")
        p.mkdir(parents=True, exist_ok=True)
        return p

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if not self.available:
            log.warning("libtorrent isn't installed; torrent streaming is off. Run ./setup.sh again.")
            return
        self.ses = lt.session({
            "user_agent": "Beam/1.0 libtorrent/" + lt.__version__,
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
            "enable_dht": True, "enable_lsd": True, "enable_upnp": True, "enable_natpmp": True,
            "alert_mask": lt.alert.category_t.error_notification | lt.alert.category_t.status_notification,
            "active_downloads": 4, "active_seeds": 2,
            "strict_end_game_mode": False,
            # keep seeders connected while you're still choosing a file
            "close_redundant_connections": False,
            "request_timeout": 10, "piece_timeout": 10,
        })
        self.apply_limits()
        # re-add torrents from the last run (files already on disk are re-checked, not re-downloaded)
        for entry in self.config.state.get("torrents", []):
            try:
                self.add(entry["source"], tid=entry["id"], selected=entry.get("selected"))
            except Exception as e:  # noqa: BLE001
                log.warning("Couldn't restore torrent: %s", e)
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        self.ses = None

    def apply_limits(self) -> None:
        if not self.ses:
            return
        up = int(self.config.data.get("torrent_upload_kbps", 100)) * 1024
        self.ses.apply_settings({"upload_rate_limit": up})

    def _save(self) -> None:
        self.config.state["torrents"] = [
            {"id": t.id, "source": t.source, "selected": t.selected} for t in self.torrents.values()]
        from .config import STATE_FILE, _write
        _write(STATE_FILE, self.config.state)

    # ------------------------------------------------------------------ adding
    def add(self, source: str, tid: str | None = None, selected: int | None = None, paused: bool = False) -> Torrent:
        if not self.ses:
            raise RuntimeError("Torrent support isn't installed. Run ./setup.sh again in the beam folder.")
        source = source.strip()
        if source.startswith("magnet:"):
            params = lt.parse_magnet_uri(source)
        elif source.startswith("file:"):
            params = lt.add_torrent_params()
            params.ti = lt.torrent_info(source[5:])
        else:
            raise ValueError("That isn't a magnet link.")
        # already added?
        ih = str(params.info_hashes.get_best() if hasattr(params, "info_hashes") else params.info_hash)
        for t in self.torrents.values():
            if str(t.handle.info_hashes().get_best()) == ih:
                return t
        tid = tid or secrets.token_urlsafe(9)
        save = self.root / tid
        save.mkdir(parents=True, exist_ok=True)
        params.save_path = str(save)
        flags = params.flags
        if hasattr(lt.torrent_flags, "default_dont_download"):
            flags |= lt.torrent_flags.default_dont_download
        flags &= ~lt.torrent_flags.auto_managed
        if paused:
            flags |= lt.torrent_flags.paused
        else:
            flags &= ~lt.torrent_flags.paused
        params.flags = flags
        h = self.ses.add_torrent(params)
        t = Torrent(id=tid, source=source, handle=h, save_path=save, selected=selected)
        self.torrents[tid] = t
        if selected is not None and _meta(h):
            self._select(t, selected)
        self._save()
        return t

    async def add_torrent_url(self, url: str, http) -> Torrent:
        async with http.get(url) as r:
            r.raise_for_status()
            data = await r.read()
        if not data.startswith(b"d"):
            raise ValueError("That link didn't return a .torrent file.")
        p = self.root / "_files"
        p.mkdir(exist_ok=True)
        f = p / (secrets.token_hex(6) + ".torrent")
        f.write_bytes(data)
        return self.add("file:" + str(f))

    def remove(self, tid: str, delete_files: bool = True) -> None:
        t = self.torrents.pop(tid, None)
        if not t:
            return
        self.ses.remove_torrent(t.handle, lt.session.delete_files if delete_files else 0)
        if delete_files:
            shutil.rmtree(t.save_path, ignore_errors=True)
        self._save()

    # ------------------------------------------------------------------ files
    def files(self, t: Torrent) -> list[dict]:
        ti = t.handle.torrent_file()
        if not ti:
            return []
        fs = ti.files()
        prog = t.handle.file_progress() if t.selected is not None else [0] * fs.num_files()
        out = []
        for i in range(fs.num_files()):
            if fs.file_flags(i) & fs.flag_pad_file:
                continue
            path = fs.file_path(i)
            ext = os.path.splitext(path)[1].lower()
            size = fs.file_size(i)
            out.append({"index": i, "path": path, "name": os.path.basename(path), "size": size,
                        "video": ext in VIDEO_EXTS, "sub": ext in SUB_EXTS,
                        "progress": (prog[i] / size) if size else 0})
        out.sort(key=lambda f: (not f["video"], f["path"].lower()))
        return out

    def _select(self, t: Torrent, index: int) -> None:
        """Download only this video (+ subtitle files in the torrent), in playback order."""
        ti = t.handle.torrent_file()
        fs = ti.files()
        prios = [0] * fs.num_files()
        prios[index] = 4
        t.sub_files = []
        stem = os.path.splitext(os.path.basename(fs.file_path(index)))[0].lower()
        for i in range(fs.num_files()):
            name = os.path.basename(fs.file_path(i)).lower()
            if os.path.splitext(name)[1] in SUB_EXTS and fs.file_size(i) < 5_000_000:
                # subtitle files: all of them if few, else only ones matching this episode
                t.sub_files.append(i)
        if len(t.sub_files) > 8:
            t.sub_files = [i for i in t.sub_files if os.path.basename(fs.file_path(i)).lower().startswith(stem[:12])]
        for i in t.sub_files:
            prios[i] = 7
        t.handle.prioritize_files(prios)
        t.handle.set_flags(lt.torrent_flags.sequential_download)
        t.selected = index
        t.applied = True
        t.finished_at = None
        # players read the start and the end of the file first
        first, last = self._piece_range(t, index, 0, fs.file_size(index))
        n = max(1, (2 * 1024 * 1024) // ti.piece_length())
        for k, p in enumerate(range(first, min(first + n, last + 1))):
            t.handle.set_piece_deadline(p, 50 * k)
        for k, p in enumerate(range(max(first, last - n + 1), last + 1)):
            t.handle.set_piece_deadline(p, 50 * k)
        t.handle.resume()
        try:  # look for more peers right away
            t.handle.force_reannounce(0, -1)
            t.handle.force_dht_announce()
        except Exception:  # noqa: BLE001
            pass
        self._save()

    def select(self, tid: str, index: int) -> Torrent:
        t = self.get(tid)
        if not _meta(t.handle):
            raise RuntimeError("Still finding the torrent's file list; try again in a moment.")
        self._select(t, index)
        return t

    def get(self, tid: str) -> Torrent:
        t = self.torrents.get(tid)
        if not t:
            raise ValueError("Torrent not found (it may have been removed).")
        return t

    def file_path(self, t: Torrent, index: int) -> Path:
        return t.save_path / t.handle.torrent_file().files().file_path(index)

    def file_size(self, t: Torrent, index: int) -> int:
        return t.handle.torrent_file().files().file_size(index)

    def file_complete(self, t: Torrent, index: int) -> bool:
        return t.handle.file_progress()[index] >= self.file_size(t, index)

    def _piece_range(self, t: Torrent, index: int, start: int, end: int) -> tuple[int, int]:
        """Pieces covering file bytes [start, end)."""
        ti = t.handle.torrent_file()
        off = ti.files().file_offset(index)
        pl = ti.piece_length()
        return (off + start) // pl, (off + max(start, end - 1)) // pl

    # ------------------------------------------------------------------ streaming reads
    async def read_range(self, t: Torrent, index: int, start: int, end: int):
        """Yield the file's bytes [start, end), waiting for pieces as needed."""
        ti = t.handle.torrent_file()
        pl = ti.piece_length()
        off = ti.files().file_offset(index)
        fsize = self.file_size(t, index)
        path = self.file_path(t, index)
        pos = start
        f = None
        try:
            while pos < end:
                piece = (off + pos) // pl
                piece_end_in_file = min(end, (piece + 1) * pl - off)
                if not t.handle.have_piece(piece):
                    self._prioritise(t, index, pos, fsize)
                    waited = 0.0
                    while not t.handle.have_piece(piece):
                        await asyncio.sleep(0.1)
                        waited += 0.1
                        if waited > WAIT_TIMEOUT:
                            raise TimeoutError("The torrent is too slow (no seeders?)")
                        if waited % 5 < 0.1:
                            self._prioritise(t, index, pos, fsize)
                elif pos == start or piece % 8 == 0:
                    self._prioritise(t, index, pos, fsize)
                t.last_read = time.time()
                if f is None:
                    for _ in range(50):  # the file appears on disk with the first piece
                        if path.exists():
                            break
                        await asyncio.sleep(0.1)
                    f = open(path, "rb")
                f.seek(pos)
                remaining = piece_end_in_file - pos
                while remaining > 0:
                    chunk = f.read(min(remaining, 256 * 1024))
                    if not chunk:
                        await asyncio.sleep(0.05)  # data flushed a moment later
                        f.seek(pos)
                        chunk = f.read(min(remaining, 256 * 1024))
                        if not chunk:
                            raise IOError("Couldn't read downloaded data")
                    pos += len(chunk)
                    remaining -= len(chunk)
                    yield chunk
        finally:
            if f:
                f.close()

    def _prioritise(self, t: Torrent, index: int, pos: int, fsize: int) -> None:
        """Put the pieces just ahead of the player at the front of the download queue."""
        first, last = self._piece_range(t, index, pos, min(fsize, pos + READAHEAD_BYTES))
        h = t.handle
        h.clear_piece_deadlines()
        for k, p in enumerate(range(first, last + 1)):
            if not h.have_piece(p):
                h.set_piece_deadline(p, 30 * k)
        if h.is_paused():
            h.resume()

    # ------------------------------------------------------------------ status
    def status(self) -> list[dict]:
        out = []
        for t in sorted(self.torrents.values(), key=lambda x: x.added, reverse=True):
            h = t.handle
            st = h.status()
            sel = None
            if t.selected is not None and _meta(h):
                size = self.file_size(t, t.selected)
                done = h.file_progress()[t.selected]
                sel = {"index": t.selected, "name": os.path.basename(h.torrent_file().files().file_path(t.selected)),
                       "size": size, "progress": done / size if size else 0, "complete": done >= size}
            state = str(st.state).split(".")[-1]
            label = STATES.get(state, state)
            if st.paused:
                label = "Paused" if not (sel and sel["complete"]) else "Downloaded"
            elif t.selected is None and _meta(h):
                label = "Pick a file"
            out.append({
                "id": t.id, "name": st.name or "Finding torrent info…", "state": label,
                "has_metadata": _meta(h), "paused": st.paused,
                "down": st.download_rate, "up": st.upload_rate, "peers": st.num_peers, "seeds": st.num_seeds,
                "selected": sel, "error": str(st.errc.message()) if st.errc.value() else None,
            })
        return out

    async def _loop(self) -> None:
        """Housekeeping: errors, stop sharing when done, keep within the disk limit."""
        while True:
            await asyncio.sleep(2)
            try:
                for a in self.ses.pop_alerts():
                    if isinstance(a, (lt.torrent_error_alert, lt.file_error_alert)):
                        log.warning("Torrent problem: %s", a.message())
                stop_when_done = self.config.data.get("torrent_stop_when_done", True)
                for t in list(self.torrents.values()):
                    h = t.handle
                    if t.selected is None or not _meta(h):
                        continue
                    if not t.applied:  # restored magnet: file list just arrived
                        self._select(t, t.selected)
                    if self.file_complete(t, t.selected):
                        if t.finished_at is None:
                            t.finished_at = time.time()
                            log.info("Finished downloading %s", h.status().name)
                        # stop uploading once finished (reading from disk keeps working)
                        if stop_when_done and not h.is_paused():
                            h.pause()
                    elif h.is_paused() and time.time() - t.last_read < 30:
                        h.resume()
                self._n = getattr(self, "_n", 0) + 1
                if self._n % 30 == 0:
                    self._trim()
            except Exception:  # noqa: BLE001
                log.exception("torrent housekeeping failed")

    def _trim(self) -> None:
        """Keep torrent downloads within the cache limit: delete the oldest, never the one in use."""
        limit = float(self.config["cache_limit_gb"]) * 1024 ** 3
        used = self.disk_usage()
        for t in sorted(self.torrents.values(), key=lambda x: max(x.added, x.last_read)):
            if used <= limit:
                break
            if time.time() - t.last_read < 600:
                continue
            size = sum(f.stat().st_size for f in t.save_path.rglob("*") if f.is_file())
            log.info("Disk limit reached: removing old torrent %s", t.handle.status().name)
            self.remove(t.id, delete_files=True)
            used -= size

    def disk_usage(self) -> int:
        return sum(f.stat().st_size for f in self.root.rglob("*") if f.is_file())

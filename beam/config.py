"""Settings and small persistent state for Beam (stored in ~/.beam)."""
from __future__ import annotations

import json
import os
import secrets
import threading
from pathlib import Path

HOME = Path.home()
BEAM_DIR = Path(os.environ.get("BEAM_HOME", HOME / ".beam"))
CONFIG_FILE = BEAM_DIR / "config.json"
STATE_FILE = BEAM_DIR / "state.json"

if os.uname().sysname == "Darwin":
    DEFAULT_CACHE = HOME / "Library" / "Caches" / "Beam"
else:
    DEFAULT_CACHE = HOME / ".cache" / "beam"

DEFAULTS = {
    "port": 8765,
    "token": None,
    "media_folders": [str(HOME / "Movies"), str(HOME / "Downloads"), str(HOME / "Desktop")],
    "cache_dir": str(DEFAULT_CACHE),
    "cache_limit_gb": 60,
    "default_device": None,
    "web_mode": "proxy",  # proxy = Mac relays bytes untouched (works on more sites); direct = TV fetches itself
    "keep_mac_awake": True,
}

_lock = threading.Lock()


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _write(path: Path, data: dict) -> None:
    BEAM_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


class Config:
    def __init__(self) -> None:
        data = {**DEFAULTS, **_read(CONFIG_FILE)}
        if not data.get("token"):
            data["token"] = secrets.token_urlsafe(16)
        self.data = data
        self.save()
        self.state = _read(STATE_FILE)  # e.g. resume positions
        self.state.setdefault("positions", {})

    def __getitem__(self, key):
        return self.data[key]

    def set(self, key, value) -> None:
        with _lock:
            self.data[key] = value
            self.save()

    def save(self) -> None:
        _write(CONFIG_FILE, self.data)

    # --- resume positions for local files ---
    def get_position(self, path: str) -> float:
        return float(self.state["positions"].get(path, {}).get("t", 0))

    def set_position(self, path: str, t: float, duration: float | None) -> None:
        with _lock:
            pos = self.state["positions"]
            # Forget the position when the movie is basically finished
            if duration and t > duration - 90:
                pos.pop(path, None)
            elif t > 30:
                pos[path] = {"t": round(t, 1)}
            if len(pos) > 300:
                for k in list(pos)[: len(pos) - 300]:
                    pos.pop(k, None)
            _write(STATE_FILE, self.state)

    @property
    def media_folders(self) -> list[Path]:
        return [Path(os.path.expanduser(p)).resolve() for p in self.data["media_folders"]]

    @property
    def cache_dir(self) -> Path:
        p = Path(os.path.expanduser(self.data["cache_dir"]))
        p.mkdir(parents=True, exist_ok=True)
        return p

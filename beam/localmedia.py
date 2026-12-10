"""Local video files: browsing, inspecting, and preparing them for the TV without
touching the picture quality.

How a local file reaches the TV:
  * "direct"  - the file already plays on the TV as-is (MP4/WebM with one compatible
                audio track). Beam serves the original bytes.
  * "hls"     - anything else (MKV, several audio tracks, DTS/TrueHD audio...).
                Beam repackages the file into HLS with ffmpeg using `-c:v copy`
                (the video stream is copied bit-for-bit, never re-encoded). Every
                audio track becomes a switchable track; only audio the TV can't
                decode (DTS, TrueHD, PCM...) is converted to Dolby Digital Plus.
Text subtitles are converted to WebVTT and sent as switchable subtitle tracks.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("beam.local")

VIDEO_EXTS = {".mp4", ".m4v", ".mkv", ".mov", ".webm", ".avi", ".ts", ".m2ts", ".mts",
              ".wmv", ".flv", ".mpg", ".mpeg", ".3gp", ".ogv"}
SUB_EXTS = {".srt", ".vtt", ".ass", ".ssa", ".sub"}
DIRECT_CONTAINERS = {".mp4", ".m4v", ".mov", ".webm"}

# What a Google TV's Chromecast receiver can decode natively.
VIDEO_OK = {"h264", "hevc", "vp9", "vp8", "av1"}
AUDIO_OK = {"aac", "mp3", "ac3", "eac3", "opus", "flac"}
TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
IMAGE_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}

LANGS = {
    "eng": ("en", "English"), "hin": ("hi", "Hindi"), "tam": ("ta", "Tamil"), "tel": ("te", "Telugu"),
    "mal": ("ml", "Malayalam"), "kan": ("kn", "Kannada"), "ben": ("bn", "Bengali"), "mar": ("mr", "Marathi"),
    "guj": ("gu", "Gujarati"), "pan": ("pa", "Punjabi"), "urd": ("ur", "Urdu"), "jpn": ("ja", "Japanese"),
    "kor": ("ko", "Korean"), "chi": ("zh", "Chinese"), "zho": ("zh", "Chinese"), "spa": ("es", "Spanish"),
    "fre": ("fr", "French"), "fra": ("fr", "French"), "ger": ("de", "German"), "deu": ("de", "German"),
    "ita": ("it", "Italian"), "por": ("pt", "Portuguese"), "rus": ("ru", "Russian"), "ara": ("ar", "Arabic"),
    "tha": ("th", "Thai"), "ind": ("id", "Indonesian"), "tur": ("tr", "Turkish"), "pol": ("pl", "Polish"),
    "dut": ("nl", "Dutch"), "nld": ("nl", "Dutch"), "swe": ("sv", "Swedish"), "nor": ("no", "Norwegian"),
    "dan": ("da", "Danish"), "fin": ("fi", "Finnish"), "vie": ("vi", "Vietnamese"), "heb": ("he", "Hebrew"),
}
LANGS_2 = {v[0]: v for v in LANGS.values()}

PIPELINE_VERSION = "1"
STEREO_OK = {"aac", "mp3", "opus"}  # what Bluetooth headphones on Google TV can take as-is


def audio_copy_ok(codec: str, channels: int | None, stereo: bool) -> bool:
    """Can this audio track go to the TV untouched? In headphones mode only plain stereo can:
    Google TV won't route surround/Dolby audio from Cast to Bluetooth headphones."""
    if stereo:
        return codec in STEREO_OK and (channels or 2) <= 2
    return codec in AUDIO_OK


def lang_info(code: str | None) -> tuple[str, str]:
    """-> (bcp47, display name)"""
    c = (code or "").lower()
    if c in LANGS:
        return LANGS[c]
    if c in LANGS_2:
        return LANGS_2[c]
    if not c or c == "und":
        return ("und", "")
    return (c, c.upper())


def channels_label(ch: int | None) -> str:
    return {1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}.get(ch or 0, f"{ch}ch" if ch else "")


# ------------------------------------------------------------------ browsing
def is_allowed(path: Path, roots: list[Path]) -> bool:
    try:
        rp = path.resolve()
    except OSError:
        return False
    return any(rp == r or r in rp.parents for r in roots)


def browse(path: str | None, roots: list[Path]) -> dict:
    if not path:
        return {"path": None, "parent": None, "dirs": [
            {"name": str(r).replace(str(Path.home()), "~"), "path": str(r)} for r in roots if r.exists()
        ], "files": []}
    p = Path(path).resolve()
    if not is_allowed(p, roots) or not p.is_dir():
        raise PermissionError("That folder isn't in your media folders.")
    dirs, files = [], []
    try:
        entries = sorted(p.iterdir(), key=lambda e: e.name.lower())
    except PermissionError:
        raise PermissionError("macOS blocked access to this folder (see README: Files and Folders permission).")
    for e in entries:
        if e.name.startswith("."):
            continue
        try:
            if e.is_dir():
                dirs.append({"name": e.name, "path": str(e)})
            elif e.suffix.lower() in VIDEO_EXTS:
                st = e.stat()
                files.append({"name": e.name, "path": str(e), "size": st.st_size, "mtime": st.st_mtime})
        except OSError:
            continue
    parent = str(p.parent) if any(r in p.parents for r in roots) else None
    return {"path": str(p), "parent": parent, "dirs": dirs, "files": files}


# ------------------------------------------------------------------ probing
async def run(*args: str) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    return proc.returncode, out, err


async def probe(path: str, stereo: bool = False) -> dict:
    code, out, err = await run("ffprobe", "-v", "error", "-show_format", "-show_streams",
                               "-of", "json", path)
    if code != 0:
        raise RuntimeError(f"Couldn't read this file: {err.decode(errors='replace')[-300:]}")
    data = json.loads(out)
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video = None
    audios, subs = [], []
    for s in streams:
        tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
        disp = s.get("disposition") or {}
        ctype = s.get("codec_type")
        codec = s.get("codec_name", "")
        if ctype == "video" and not disp.get("attached_pic") and video is None and codec not in ("mjpeg", "png"):
            video = {
                "index": s["index"], "codec": codec, "width": s.get("width"), "height": s.get("height"),
                "hdr": s.get("color_transfer") in ("smpte2084", "arib-std-b67"),
                "profile": s.get("profile"),
            }
        elif ctype == "audio":
            audios.append({
                "index": s["index"], "codec": codec, "channels": s.get("channels"),
                "lang": tags.get("language"), "title": tags.get("title"),
                "default": bool(disp.get("default")), "ok": audio_copy_ok(codec, s.get("channels"), stereo),
            })
        elif ctype == "subtitle":
            subs.append({
                "index": s["index"], "codec": codec, "lang": tags.get("language"),
                "title": tags.get("title"), "forced": bool(disp.get("forced")),
                "text": codec in TEXT_SUBS,
            })
    try:
        duration = float(fmt.get("duration") or 0) or None
    except ValueError:
        duration = None
    ext_subs = find_external_subs(Path(path))
    ext = Path(path).suffix.lower()
    mode = "direct"
    reasons = []
    if not video:
        raise RuntimeError("No video stream found in this file.")
    if video["codec"] not in VIDEO_OK:
        reasons.append(f"video codec {video['codec']} can't play on the TV without re-encoding")
    if ext not in DIRECT_CONTAINERS:
        mode = "hls"
    if len(audios) > 1 or any(not a["ok"] for a in audios):
        mode = "hls"
    return {
        "path": path, "name": Path(path).name, "duration": duration, "size": int(fmt.get("size") or 0),
        "container": ext.lstrip("."), "video": video, "audios": audios, "subs": subs,
        "external_subs": [{"path": str(p), "name": p.name, "lang": guess_lang_from_name(p)} for p in ext_subs],
        "mode": mode, "playable": not reasons, "problems": reasons,
    }


def find_external_subs(video: Path) -> list[Path]:
    stem = video.stem.lower()
    out = []
    try:
        for f in video.parent.iterdir():
            if f.suffix.lower() in SUB_EXTS and f.name.lower().startswith(stem):
                out.append(f)
        for sub_dir in ("Subs", "Subtitles", "subs", "subtitles"):
            d = video.parent / sub_dir
            if d.is_dir():
                out += [f for f in d.iterdir() if f.suffix.lower() in SUB_EXTS]
    except OSError:
        pass
    return sorted(set(out))[:20]


def guess_lang_from_name(p: Path) -> str | None:
    parts = p.stem.lower().replace("_", ".").split(".")
    for part in reversed(parts[1:]):
        if part in LANGS or part in LANGS_2:
            return part
        for code, (two, name) in LANGS.items():
            if part == name.lower():
                return code
    return None


# ------------------------------------------------------------------ jobs
@dataclass
class Job:
    id: str
    path: str
    dir: Path
    info: dict
    state: str = "pending"  # pending | preparing | ready | error
    progress: float = 0.0
    error: str | None = None
    audio_labels: list[str] = field(default_factory=list)
    sub_tracks: list[dict] = field(default_factory=list)  # {file, name, lang}
    proc: asyncio.subprocess.Process | None = None
    started: float = field(default_factory=time.time)

    def public(self) -> dict:
        return {"id": self.id, "state": self.state, "progress": round(self.progress, 3),
                "error": self.error, "mode": self.info.get("mode"), "name": self.info.get("name")}


class LocalMedia:
    def __init__(self, config) -> None:
        self.config = config
        self.jobs: dict[str, Job] = {}

    def job_id(self, path: str) -> str:
        st = os.stat(path)
        hp = "|stereo" if self.config.data.get("headphones_mode") else ""
        key = f"{path}|{st.st_size}|{st.st_mtime}|{PIPELINE_VERSION}{hp}".encode()
        return hmac.new(self.config["token"].encode(), key, hashlib.sha256).hexdigest()[:32]

    async def prepare(self, path: str, allow_any: bool = False) -> Job:
        if not allow_any and not is_allowed(Path(path), self.config.media_folders):
            raise PermissionError("That file isn't inside your media folders.")
        jid = self.job_id(path)
        job = self.jobs.get(jid)
        if job and job.state in ("preparing", "ready"):
            return job
        info = await probe(path, stereo=bool(self.config.data.get("headphones_mode")))
        if not info["playable"]:
            raise RuntimeError("Can't play without re-encoding: " + "; ".join(info["problems"]))
        jdir = self.config.cache_dir / jid
        job = Job(id=jid, path=path, dir=jdir, info=info)
        self.jobs[jid] = job
        done_file = jdir / "done.json"
        if done_file.exists():
            meta = json.loads(done_file.read_text())
            job.audio_labels = meta.get("audio_labels", [])
            job.sub_tracks = meta.get("sub_tracks", [])
            job.state, job.progress = "ready", 1.0
            os.utime(jdir)
            return job
        shutil.rmtree(jdir, ignore_errors=True)
        jdir.mkdir(parents=True)
        job.state = "preparing"
        asyncio.create_task(self._run_job(job))
        return job

    def cancel_others(self, keep: str | None) -> None:
        for j in self.jobs.values():
            if j.id != keep and j.state == "preparing" and j.proc and j.proc.returncode is None:
                j.proc.kill()
                j.state, j.error = "error", "Cancelled"

    async def _run_job(self, job: Job) -> None:
        try:
            await self._convert_external_subs(job)
            cmd = self._build_cmd(job)
            log.info("ffmpeg: %s", " ".join(cmd))
            job.proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            duration = job.info.get("duration") or 0
            err_tail = bytearray()

            async def read_err():
                async for chunk in job.proc.stderr:
                    err_tail.extend(chunk)
                    del err_tail[:-4000]

            err_task = asyncio.create_task(read_err())
            async for raw in job.proc.stdout:
                line = raw.decode(errors="ignore").strip()
                if line.startswith("out_time_us=") and duration:
                    try:
                        job.progress = min(0.99, int(line.split("=")[1]) / 1e6 / duration)
                    except ValueError:
                        pass
            await job.proc.wait()
            await err_task
            if job.proc.returncode != 0:
                if job.state == "error":
                    return
                raise RuntimeError(err_tail.decode(errors="replace").strip()[-500:] or "ffmpeg failed")
            if job.info["mode"] == "hls":
                self._rewrite_master(job)
            # drop empty subtitle files
            job.sub_tracks = [s for s in job.sub_tracks
                              if (job.dir / s["file"]).exists() and (job.dir / s["file"]).stat().st_size > 10]
            (job.dir / "done.json").write_text(json.dumps({
                "audio_labels": job.audio_labels, "sub_tracks": job.sub_tracks, "path": job.path}))
            job.state, job.progress = "ready", 1.0
            self.evict_cache(keep=job.id)
        except Exception as e:  # noqa: BLE001
            log.exception("prepare failed")
            job.state, job.error = "error", str(e)

    async def _convert_external_subs(self, job: Job) -> None:
        (job.dir / "subs").mkdir(exist_ok=True)
        for i, s in enumerate(job.info.get("external_subs", [])):
            out = job.dir / "subs" / f"x{i}.vtt"
            code, _, _ = await run("ffmpeg", "-v", "error", "-y", "-i", s["path"], "-c:s", "webvtt", str(out))
            if code != 0:  # maybe not UTF-8 (common for older .srt files)
                code, _, _ = await run("ffmpeg", "-v", "error", "-y", "-sub_charenc", "CP1252", "-i", s["path"],
                                       "-c:s", "webvtt", str(out))
            if code == 0:
                bcp, lname = lang_info(s.get("lang"))
                job.sub_tracks.append({"file": f"subs/x{i}.vtt", "name": f"{lname or 'External'} ({s['name']})",
                                       "lang": bcp})

    def _build_cmd(self, job: Job) -> list[str]:
        info = job.info
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", job.path]
        out_dir = job.dir
        # --- text subtitles -> WebVTT (one pass over the file together with the video)
        sub_outputs: list[str] = []
        n = 0
        for s in info["subs"]:
            if not s["text"]:
                continue
            fname = f"subs/s{n}.vtt"
            sub_outputs += ["-map", f"0:{s['index']}", "-c:s", "webvtt", str(out_dir / fname)]
            bcp, lname = lang_info(s["lang"])
            label = lname or f"Subtitle {n + 1}"
            if s.get("title"):
                label += f" – {s['title']}"
            if s.get("forced"):
                label += " (forced)"
            job.sub_tracks.append({"file": fname, "name": label, "lang": bcp})
            n += 1

        if info["mode"] == "direct":
            if not sub_outputs:
                # nothing to do: a trivially fast no-op keeps the code path uniform
                return ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc", "-t", "0.01",
                        "-f", "null", "-"]
            return cmd + ["-progress", "pipe:1", "-nostats"] + sub_outputs

        # --- HLS: copy video, keep every audio track
        v = info["video"]
        cmd += ["-map", f"0:{v['index']}", "-c:v", "copy"]
        if v["codec"] == "hevc":
            cmd += ["-tag:v", "hvc1"]
        var_map = ["v:0,agroup:aud,name:video" if info["audios"] else "v:0,name:video"]
        labels = []
        for i, a in enumerate(info["audios"]):
            cmd += ["-map", f"0:{a['index']}"]
            ch = a.get("channels") or 2
            conv = ""
            if a["ok"]:
                cmd += [f"-c:a:{i}", "copy"]
            elif self.config.data.get("headphones_mode"):
                cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", "224k", f"-ac:a:{i}", "2"]
                conv = " → AAC stereo (headphones)"
            elif ch > 2:
                cmd += [f"-c:a:{i}", "eac3", f"-b:a:{i}", "640k", f"-ac:a:{i}", str(min(ch, 6))]
                conv = " → DD+ 5.1" if ch >= 6 else " → DD+"
            else:
                cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", "256k"]
                conv = " → AAC"
            var_map.append(f"a:{i},agroup:aud,name:a{i}")
            bcp, lname = lang_info(a["lang"])
            label = lname or f"Track {i + 1}"
            extra = a.get("title") or f"{a['codec'].upper()} {channels_label(a.get('channels'))}".strip()
            labels.append(f"{label} – {extra}{conv}")
        job.audio_labels = labels
        cmd += [
            "-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod",
            "-hls_segment_type", "fmp4", "-hls_flags", "independent_segments",
            "-master_pl_name", "master.m3u8", "-hls_fmp4_init_filename", "init.mp4",
            "-hls_segment_filename", str(out_dir / "%v" / "seg%05d.m4s"),
            "-var_stream_map", " ".join(var_map),
            "-progress", "pipe:1", "-nostats",
            str(out_dir / "%v" / "index.m3u8"),
        ]
        return cmd + sub_outputs

    def _rewrite_master(self, job: Job) -> None:
        """Give the audio tracks friendly names/languages and mark the file's default track."""
        master = job.dir / "master.m3u8"
        lines = master.read_text().splitlines()
        audios = job.info["audios"]
        default_i = next((i for i, a in enumerate(audios) if a["default"]), 0)
        # true bitrate of the copied video (ffmpeg's guess is meaningless with -c copy)
        vbytes = sum(f.stat().st_size for f in (job.dir / "video").glob("*"))
        dur = job.info.get("duration") or 1
        bw = int(vbytes * 8 / dur * 1.15) + 640_000
        # ffmpeg also lists every audio rendition as its own audio-only variant; a player
        # could pick one of those and show no picture, so keep only the video variant.
        cleaned = []
        skip_next = False
        for n, line in enumerate(lines):
            if skip_next:
                skip_next = False
                continue
            if line.startswith("#EXT-X-STREAM-INF"):
                uri = next((x for x in lines[n + 1:] if x.strip() and not x.startswith("#")), "")
                if not uri.startswith("video/"):
                    skip_next = True
                    continue
                line = re.sub(r"BANDWIDTH=\d+", f"BANDWIDTH={bw}", line)
            cleaned.append(line)
        lines = cleaned
        i = 0
        out = []
        for line in lines:
            if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line and i < len(audios):
                bcp, _ = lang_info(audios[i]["lang"])
                name = job.audio_labels[i].replace('"', "'")
                line = re.sub(r'NAME="[^"]*"', f'NAME="{name}"', line)
                line = re.sub(r'DEFAULT=(YES|NO)', "DEFAULT=" + ("YES" if i == default_i else "NO"), line)
                if "AUTOSELECT" not in line:
                    line = line.replace("TYPE=AUDIO,", "TYPE=AUDIO,AUTOSELECT=YES,")
                if 'LANGUAGE="' in line:
                    line = re.sub(r'LANGUAGE="[^"]*"', f'LANGUAGE="{bcp}"', line)
                else:
                    line = line.replace("TYPE=AUDIO,", f'TYPE=AUDIO,LANGUAGE="{bcp}",')
                i += 1
            out.append(line)
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip() + "\n"
        master.write_text(text)

    def evict_cache(self, keep: str | None = None) -> None:
        limit = float(self.config["cache_limit_gb"]) * 1024 ** 3
        root = self.config.cache_dir
        entries = []
        for d in root.iterdir():
            if not d.is_dir():
                continue
            size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            entries.append((d.stat().st_mtime, d, size))
        total = sum(e[2] for e in entries)
        for _, d, size in sorted(entries):
            if total <= limit:
                break
            if d.name == keep or (d.name in self.jobs and self.jobs[d.name].state == "preparing"):
                continue
            shutil.rmtree(d, ignore_errors=True)
            self.jobs.pop(d.name, None)
            total -= size

    def clear_cache(self) -> None:
        for d in self.config.cache_dir.iterdir():
            if d.is_dir() and not (d.name in self.jobs and self.jobs[d.name].state == "preparing"):
                shutil.rmtree(d, ignore_errors=True)
                self.jobs.pop(d.name, None)

"""Videos found on websites: remembers what the browser extension found, relays the
stream to the TV untouched (so sites that check Referer/Cookies or lack CORS still
work), and fixes up HLS/DASH playlists so every request goes through the relay."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import aiohttp

log = logging.getLogger("beam.web")

KEEP_HEADERS = {"referer", "origin", "cookie", "user-agent", "authorization", "accept-language"}
HLS_TYPES = ("mpegurl",)
DASH_TYPES = ("dash+xml",)


def b64e(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def b64d(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def kind_of(url: str, content_type: str = "") -> str:
    path = urlsplit(url).path.lower()
    ct = (content_type or "").lower()
    if path.endswith(".m3u8") or any(t in ct for t in HLS_TYPES):
        return "hls"
    if path.endswith(".mpd") or any(t in ct for t in DASH_TYPES):
        return "dash"
    return "file"


def content_type_for(kind: str, url: str, ct: str = "") -> str:
    if kind == "hls":
        return "application/x-mpegurl"
    if kind == "dash":
        return "application/dash+xml"
    if ct.startswith("video/"):
        return ct.split(";")[0]
    path = urlsplit(url).path.lower()
    for ext, t in ((".webm", "video/webm"), (".mkv", "video/x-matroska"), (".mov", "video/mp4"),
                   (".m4v", "video/mp4"), (".ts", "video/mp2t")):
        if path.endswith(ext):
            return t
    return "video/mp4"


def clean_headers(headers: dict | None) -> dict:
    return {k: v for k, v in (headers or {}).items() if k.lower() in KEEP_HEADERS and v}


def srt_to_vtt(text: str) -> str:
    text = text.lstrip("﻿")
    if text.startswith("WEBVTT"):
        return text
    text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
    return "WEBVTT\n\n" + text


@dataclass
class Session:
    """One relayed web video: its headers and subtitle list."""
    id: str
    headers: dict
    subs: list[dict] = field(default_factory=list)
    created: float = field(default_factory=time.time)


class WebMedia:
    def __init__(self, config) -> None:
        self.config = config
        self.pages: dict[str, dict] = {}  # page_url -> {title, ts, items}
        self.sessions: dict[str, Session] = {}
        self.http: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        self.http = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60),
            auto_decompress=False)

    async def close(self) -> None:
        if self.http:
            await self.http.close()

    # ---------------- captures from the extension ----------------
    def clear(self, page_url: str | None = None) -> None:
        if page_url:
            self.pages.pop(page_url, None)
        else:
            self.pages.clear()

    def add_captures(self, page_url: str, page_title: str, items: list[dict], moved_from: str | None = None) -> None:
        if moved_from and moved_from in self.pages:
            # the extension re-filed these under the page the site switched to
            urls = {i.get("url") for i in items}
            old = self.pages[moved_from]
            old["items"] = [i for i in old["items"] if i["url"] not in urls]
            old["subs"] = [s for s in old.get("subs", []) if s["url"] not in urls]
            if not old["items"]:
                self.pages.pop(moved_from, None)
        page = self.pages.setdefault(page_url, {"url": page_url, "title": page_title, "items": []})
        page["title"] = page_title or page["title"]
        page["ts"] = time.time()
        known = {i["url"] for i in page["items"]}
        for it in items:
            if it.get("url") in known or not it.get("url"):
                continue
            kind = it.get("kind") or kind_of(it["url"], it.get("contentType", ""))
            if kind == "sub":
                continue
            page["items"].append({
                "id": secrets.token_urlsafe(8), "url": it["url"], "kind": kind,
                "contentType": it.get("contentType", ""), "size": it.get("size"),
                "headers": clean_headers(it.get("headers")), "label": it.get("label") or "",
                "subs": it.get("subs") or [], "found": time.time(),
            })
            known.add(it["url"])
        # attach subtitle files found on the page to every video on it
        subs = [s for s in items if s.get("kind") == "sub"]
        page.setdefault("subs", [])
        for s in subs:
            if s["url"] not in {x["url"] for x in page["subs"]}:
                page["subs"].append({"url": s["url"], "lang": s.get("lang") or "", "label": s.get("label") or "",
                                     "headers": clean_headers(s.get("headers"))})
        if len(self.pages) > 25:
            oldest = sorted(self.pages.values(), key=lambda p: p.get("ts", 0))[0]
            self.pages.pop(oldest["url"], None)

    def list_pages(self) -> list[dict]:
        pages = sorted(self.pages.values(), key=lambda p: p.get("ts", 0), reverse=True)
        return [{"url": p["url"], "title": p["title"], "ts": p.get("ts"),
                 "subs": len(p.get("subs", [])),
                 "sub_names": [s.get("label") or s["url"].split("?")[0].rsplit("/", 1)[-1] for s in p.get("subs", [])][:12],
                 "items": [{k: i.get(k) for k in ("id", "url", "kind", "size", "label", "found")} for i in p["items"]]}
                for p in pages if p["items"]]

    def find_item(self, item_id: str) -> tuple[dict, dict] | None:
        for p in self.pages.values():
            for i in p["items"]:
                if i["id"] == item_id:
                    return p, i
        return None

    # ---------------- yt-dlp fallback ----------------
    async def resolve_with_ytdlp(self, page_url: str) -> dict:
        if not shutil.which("yt-dlp"):
            raise RuntimeError("yt-dlp isn't installed. Run: brew install yt-dlp")
        proc = await asyncio.create_subprocess_exec(
            "yt-dlp", "-J", "--no-playlist", "--no-warnings",
            "-f", "best[vcodec!=none][acodec!=none][protocol^=http]/best[vcodec!=none][acodec!=none]/best",
            page_url, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError("yt-dlp couldn't find a video: " + err.decode(errors="replace").strip()[-300:])
        info = json.loads(out)
        url = info.get("url")
        if not url:
            raise RuntimeError("yt-dlp found no single playable stream for this page.")
        proto = info.get("protocol", "")
        kind = "hls" if "m3u8" in proto else "dash" if "dash" in proto else kind_of(url)
        subs = []
        for lang, lst in (info.get("subtitles") or {}).items():
            for s in lst:
                if s.get("ext") in ("vtt", "srt"):
                    subs.append({"url": s["url"], "lang": lang, "label": s.get("name") or lang})
                    break
        item = {"url": url, "kind": kind, "contentType": "", "size": info.get("filesize"),
                "headers": clean_headers(info.get("http_headers")), "label": info.get("format") or "",
                "subs": subs}
        self.add_captures(page_url, info.get("title") or page_url, [item] + [{**s, "kind": "sub"} for s in subs])
        found = [i for i in self.pages[page_url]["items"] if i["url"] == url][0]
        return {"page": self.pages[page_url], "item": found, "duration": info.get("duration"),
                "thumb": info.get("thumbnail")}

    # ---------------- relay ----------------
    def new_session(self, headers: dict, subs: list[dict]) -> Session:
        s = Session(id=secrets.token_urlsafe(12), headers=clean_headers(headers), subs=subs)
        self.sessions[s.id] = s
        if len(self.sessions) > 40:
            for k in sorted(self.sessions, key=lambda k: self.sessions[k].created)[:10]:
                self.sessions.pop(k, None)
        return s

    @staticmethod
    def relay_url(base: str, sid: str, url: str) -> str:
        sp = urlsplit(url)
        tail = sp.path.lstrip("/")
        q = f"?{sp.query}" if sp.query else ""
        return f"{base}/p/{sid}/{b64e(f'{sp.scheme}://{sp.netloc}')}/{tail}{q}"

    def rewrite_m3u8(self, text: str, src_url: str, base: str, sid: str) -> str:
        def fix(u: str) -> str:
            return self.relay_url(base, sid, urljoin(src_url, u.strip()))

        out = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                out.append(line)
            elif s.startswith("#"):
                out.append(re.sub(r'URI="([^"]+)"', lambda m: f'URI="{fix(m.group(1))}"', line))
            else:
                out.append(fix(s))
        return "\n".join(out) + "\n"

    def rewrite_mpd(self, text: str, src_url: str, base: str, sid: str) -> str:
        text = re.sub(r"https?://[^\"'<>\s]+",
                      lambda m: self.relay_url(base, sid, m.group(0).replace("&amp;", "&")).replace("&", "&amp;"),
                      text)
        # root-relative BaseURL
        text = re.sub(r"<BaseURL>(/[^<]*)</BaseURL>",
                      lambda m: f"<BaseURL>{self.relay_url(base, sid, urljoin(src_url, m.group(1)))}</BaseURL>",
                      text)
        return text

    async def fetch_text(self, url: str, headers: dict) -> tuple[str, str]:
        h = {**headers, "Accept-Encoding": "identity"}
        async with self.http.get(url, headers=h, allow_redirects=True) as r:
            r.raise_for_status()
            return (await r.text(errors="replace")), str(r.url)

    async def hls_formats(self, url: str, headers: dict) -> dict:
        """The Cast receiver must be told whether HLS segments are MPEG-TS or fragmented MP4."""
        extra: dict = {}
        try:
            text, final = await self.fetch_text(url, headers)
            variant, audio = None, None
            lines = text.splitlines()
            for i, line in enumerate(lines):
                if line.startswith("#EXT-X-STREAM-INF") and variant is None:
                    for nxt in lines[i + 1:]:
                        if nxt.strip() and not nxt.startswith("#"):
                            variant = urljoin(final, nxt.strip())
                            break
                if line.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in line and audio is None:
                    m = re.search(r'URI="([^"]+)"', line)
                    if m:
                        audio = urljoin(final, m.group(1))

            def seg_kind(pl: str) -> str:
                if "#EXT-X-MAP" in pl:
                    return "fmp4"
                segs = [x for x in pl.splitlines() if x.strip() and not x.startswith("#")]
                first = urlsplit(segs[0]).path.lower() if segs else ""
                if first.endswith((".m4s", ".mp4", ".cmfv", ".cmfa", ".m4a", ".m4v")):
                    return "fmp4"
                if first.endswith(".aac"):
                    return "aac"
                return "ts"

            vtext = (await self.fetch_text(variant, headers))[0] if variant else text
            vk = seg_kind(vtext)
            extra["hlsVideoSegmentFormat"] = "fmp4" if vk == "fmp4" else "mpeg2_ts"
            if audio:
                extra["hlsSegmentFormat"] = seg_kind((await self.fetch_text(audio, headers))[0])
            elif vk == "fmp4":
                extra["hlsSegmentFormat"] = "fmp4"
        except Exception as e:  # noqa: BLE001
            log.warning("Couldn't inspect HLS playlist: %s", e)
        return extra

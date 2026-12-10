# Beam: cast videos from your Mac to the TV in original quality

Beam sends videos from websites and from files on your Mac to your Google TV (TCL C6K) **without mirroring**. The TV plays the original stream itself, so nothing is re-compressed. You control playback (seek, pause, volume, audio language, subtitles) from a control page on your Mac or your phone.

| What you want to play | What Beam does | Quality |
|---|---|---|
| A video on a website | The Chrome extension finds the actual video stream (HLS, DASH or MP4) on the page. Beam relays those exact bytes to the TV and adds the site's Referer and Cookie headers so the site accepts the request. | Original |
| MP4/WebM file with one audio track | Serves the original file as-is | Original |
| MKV, files with several audio tracks, DTS/TrueHD audio | Repackages the file to HLS with `ffmpeg -c:v copy`. The picture is copied bit-for-bit (tested frame-by-frame). Every audio track stays switchable. Only audio the TV can't decode (DTS, TrueHD, PCM) is converted to Dolby Digital Plus 640k. | Picture identical; audio converted only where unavoidable |
| Subtitles (SRT/ASS/embedded text, `.srt` next to the movie, subtitle files found on websites) | Converted to WebVTT and shown as switchable tracks on the TV | – |

---

## 1. Set up (once)

You need [Homebrew](https://brew.sh). In Terminal:

```bash
cd ~/Downloads/beam   # wherever you unzipped it (a permanent spot like ~/Applications/beam is better)
./setup.sh
```

This installs ffmpeg, yt-dlp and Python 3.12 (if missing) and Beam's two Python libraries into a private folder (`.venv`).

## 2. Start Beam

- **Manually:** double-click `Beam.command`. The control panel opens at http://localhost:8765.
- **Automatically at every login (recommended):** `./install-autostart.sh`. This adds Beam as a Login Item that opens in a Terminal window; keep that window open (you can minimise it). To undo it, run `./uninstall-autostart.sh`. Beam runs through Terminal because macOS only lets Terminal, not a hidden background job, reach devices on your local network.

The first time it runs, macOS asks:
- **"Allow … to find devices on your local network?"** → **Allow.** Without this, Beam can't see the TV.
- **"Accept incoming network connections?"** → **Allow.** The TV and your phone fetch from Beam.

Beam finds the TV by itself and remembers it. If you have several TVs, pick one in the dropdown at the top.

## 3. Install the Chrome extension

1. Open `chrome://extensions` (Brave: `brave://extensions`, Edge: `edge://extensions`).
2. Turn on **Developer mode** (top right).
3. Click **Load unpacked** and choose the `extension` folder inside Beam.
4. Pin the Beam icon to the toolbar.

## 4. Use it

**Website videos:** open the video page and press play. The Beam icon shows a number when it has found videos. Click the icon, then **Cast**. Pick the **"All qualities"** entry when it's offered, so the TV chooses the best quality itself. If the extension finds nothing, click **Find with yt-dlp**, or paste the page link into the panel. Videos found in Chrome also appear in the panel's **Websites** tab, so you can start them from your phone.

**Your files:** open the **My files** tab, choose a movie, then **Play on TV**. Before you play, it shows the file's audio tracks and subtitles, and which audio tracks will be converted. MP4s start instantly. MKVs are prepared first; this takes a few seconds to about a minute, depending on how fast the disk is, and the progress bar shows how far along it is. Prepared movies are cached, so playing one again starts instantly and **Resume** continues where you stopped. Set your media folders in **Settings**; the defaults are ~/Movies, ~/Downloads and ~/Desktop.

**Torrents:** paste a magnet link (or a link to a `.torrent` file) into the **Torrents** tab, or right-click a magnet link in Chrome and choose **Stream on TV with Beam**. The extension popup also lists the magnet links on the current page. Pick the episode or movie and Beam downloads only that file, in playback order, so playback starts within seconds; seeking jumps the download to the new spot.
- MP4 files play as they download, with normal seeking.
- MKV files play right away with one audio track (switchable; switching restarts the stream at the same spot). Once the file has fully downloaded, press Play again to get every audio track and the embedded subtitles.
- Subtitle files inside the torrent are offered on the TV.
- Uploading is limited (Settings → Torrent upload limit, default 100 KB/s) and stops once the video has downloaded. Downloads count towards the cache limit; the oldest are deleted first. Delete a torrent to remove its files right away.
- Only stream content you have the right to. A VPN on the Mac also covers torrent traffic, since the TV only talks to the Mac.

**Kodi on the TV (Bluetooth headphones):** the TV's Cast player always sends sound to the TV speakers, even with headphones connected. Kodi (free, from the TV's Play Store) is an ordinary TV app, so its sound follows the TV's audio output. To set it up, open Kodi on the TV → Settings → Services → Control, turn on *Allow remote control via HTTP* and set a password. Then in Beam go to Settings → *Kodi on the TV*, enter the TV's IP, port (8080), username and password, and press *Test & save*. Pick "(Kodi)" or "(Cast)" in the TV list at the top. With Kodi, local files and torrents play the original file directly (every audio track, every subtitle including Blu-ray image subtitles, no preparing), and the panel controls everything as before. Kodi has to be open on the TV.

**Phone remote:** go to **Settings → Phone remote** and scan the QR code with your phone (it must be on the same Wi-Fi). Add the page to your home screen so it works like an app.

**Keyboard on the Mac panel:** Space pauses or plays, ←/→ skip 10 s, and Shift+←/→ skip 30 s.

---

## Limits

- **DRM-protected services** (Netflix, Prime Video, Hotstar, SonyLIV and similar) can't be cast this way. Use their own TV apps or their built-in Cast button.
- **Image-based subtitles** (PGS/VobSub, common on Blu-ray rips) can't be shown without burning them into the picture, which would mean re-encoding. Beam lists them as unsupported. Text subtitles work.
- **Old video codecs** (XviD/DivX, MPEG-2, VC-1, WMV) can't play on the TV without re-encoding, so Beam refuses them instead of quietly lowering the quality.
- **While the TV streams from your Mac** (your own files, or websites in Relay mode), the Mac must stay on and on Wi-Fi. Beam keeps the Mac awake automatically, but **closing the lid still puts it to sleep**. For websites you can switch to "TV fetches directly" in Settings so the Mac isn't needed. Some sites block that mode.
- **Disk space:** preparing an MKV temporarily needs free space about equal to the movie's size, in `~/Library/Caches/Beam`. The cache trims itself to the limit set in Settings (default 60 GB), and **Clear cache** empties it.
- A few sites build their streams in ways the extension can't see. yt-dlp works for many of those.

## Troubleshooting

- **"Searching for TVs…" forever:** the TV must be on (or in standby with "Chromecast built-in: Always on") and on the same Wi-Fi network. Check System Settings → Privacy & Security → Local Network, and make sure Terminal (or Python) is allowed.
- **The TV shows an error for a website video:** in Settings, make sure "Relay through the Mac" is selected (it's the default). Try the other entries in the extension's list, and prefer the "All qualities" one.
- **"macOS blocked access to this folder":** allow Terminal or Python under System Settings → Privacy & Security → Files and Folders, or keep movies in ~/Movies, which macOS doesn't restrict.
- **Stuttering on 4K remuxes:** keep the Mac on 5 GHz Wi-Fi or plug it into the router with an Ethernet cable.
- **Logs:** look in the Terminal window, or `~/Library/Logs/Beam.log` when Beam starts at login. Run `./.venv/bin/python -m beam -v` for detailed logs.

## How it works (for tinkering)

```
beam/server.py      web server: panel, JSON API, media for the TV, website relay (/p/…)
beam/caster.py      finds the TV and controls it (pychromecast, Google's Default Media Receiver)
beam/localmedia.py  ffprobe/ffmpeg: inspects files, lossless HLS repackaging, subtitle conversion
beam/webmedia.py    website videos: list from the extension, relay sessions, HLS/DASH playlist rewriting, yt-dlp
web/index.html      the control panel (Mac + phone)
extension/          Chrome extension (finds video requests with their headers)
```

Settings live in `~/.beam/config.json`. The panel works without a login on the Mac itself. Other devices need the secret link (the QR code), and requests that come from other websites are refused.

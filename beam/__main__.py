"""Start Beam:  python -m beam"""
import argparse
import logging
import shutil
import sys

from aiohttp import web

from .server import Beam


def main() -> None:
    ap = argparse.ArgumentParser(prog="beam", description="Cast web videos and local movies to your TV, losslessly.")
    ap.add_argument("--port", type=int, help="port for the control panel (default 8765)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    # also keep a log next to the app (beam.log) so problems are easy to inspect
    from logging.handlers import RotatingFileHandler
    from pathlib import Path
    fh = RotatingFileHandler(Path(__file__).resolve().parent.parent / "beam.log", maxBytes=1_000_000, backupCount=1)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(fh)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    if not args.verbose:
        logging.getLogger("pychromecast").setLevel(logging.WARNING)
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found. Install it with:  brew install ffmpeg")
    beam = Beam()
    if args.port:
        beam.config.set("port", args.port)
    port = beam.config["port"]
    import socket
    # Is another copy already answering on this port? (Connect test: unlike a bind test it
    # isn't fooled by connections from the previous run that macOS keeps around briefly.)
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(1)
    try:
        running = probe.connect_ex(("127.0.0.1", port)) == 0
    finally:
        probe.close()
    if running:
        sys.exit(f"Beam is already running on port {port} (maybe started at login).\n"
                 f"Open http://localhost:{port} , or stop the other copy first:\n"
                 f"  launchctl unload ~/Library/LaunchAgents/app.beam.cast.plist   (if you set up autostart)\n"
                 f"  or close the other Terminal window running Beam.")
    print(f"\n  Beam is running.\n  Control panel on this Mac:  http://localhost:{port}\n"
          f"  Phone link: open the panel → Settings → Phone remote (QR code)\n  Press Ctrl+C to stop.\n", flush=True)
    web.run_app(beam.make_app(), host="0.0.0.0", port=port, print=None, access_log=None)


if __name__ == "__main__":
    main()

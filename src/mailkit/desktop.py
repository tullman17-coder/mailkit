"""Desktop shell. The window is a client of the local API — no mail logic lives here."""

from __future__ import annotations

import sys
import threading
import time
import webbrowser
from pathlib import Path

from mailkit.config import load_config
from mailkit.errors import DaemonError
from mailkit.logutil import get_logger
from mailkit.paths import data_dir
from mailkit.service import (
    is_running,
    load_or_create_token,
    spawn_background,
    spawn_generation,
    wait_until_api,
)

log = get_logger("mailkit.desktop")


def desktop_dir() -> Path:
    here = Path(__file__).resolve()
    frozen = getattr(sys, "_MEIPASS", None)
    candidates = []
    if frozen:
        candidates.append(Path(frozen) / "desktop")
    candidates.extend(
        [
            here.parent / "ui",
            here.parents[2] / "desktop" if len(here.parents) > 2 else here / "desktop",
            Path.cwd() / "desktop",
        ]
    )
    for path in candidates:
        if (path / "index.html").exists():
            return path
    raise FileNotFoundError("Desktop UI not found. Expected desktop/index.html in the repo or app bundle.")


def ensure_os_service(root: Path | None = None) -> None:
    """Install the user launch agent / systemd unit so the engine starts at login."""
    try:
        from mailkit.cli.install import apply_os_service

        apply_os_service(data_dir(root), activate=True)
    except Exception as exc:
        log.warning("os service install: %s", exc)


def ensure_engine(root: Path | None = None) -> None:
    home = data_dir(root)
    if spawn_generation() >= 1:
        log.error("refusing nested engine spawn from a child process")
        return
    cfg = load_config(home)
    from mailkit.service import is_loopback_host

    if not cfg.daemon.auto_start or not is_loopback_host(cfg.daemon.host):
        log.info("using remote engine %s:%s", cfg.daemon.host, cfg.daemon.port)
        if not wait_until_api(home, timeout=8.0):
            log.warning("remote engine not reachable")
        return
    ensure_os_service(home)
    if not is_running(home):
        log.info("starting engine for desktop")
        try:
            spawn_background(home)
        except DaemonError as exc:
            log.warning("engine spawn: %s", exc)
    if wait_until_api(home, timeout=10.0):
        return
    if not is_running(home):
        try:
            spawn_background(home)
        except DaemonError as exc:
            log.warning("engine spawn retry: %s", exc)
        wait_until_api(home, timeout=8.0)


class DesktopBridge:
    """Tiny pywebview bridge: start the engine, open the system browser for OAuth."""

    def __init__(self, home: Path):
        self.home = home

    def ensureEngine(self) -> bool:
        ensure_engine(self.home)
        return wait_until_api(self.home, timeout=2.0)

    def openUrl(self, url: str) -> bool:
        text = str(url or "")
        if not text.startswith(("https://", "http://127.0.0.1", "http://localhost")):
            return False
        try:
            from mailkit.oauth_flow import open_authorize_url

            open_authorize_url(text)
            return True
        except Exception:
            try:
                webbrowser.open(text)
                return True
            except Exception:
                return False


def run_desktop(root: Path | None = None) -> int:
    home = data_dir(root)
    ensure_engine(home)
    cfg = load_config(home)
    token = load_or_create_token(home)
    try:
        index = desktop_dir() / "index.html"
    except FileNotFoundError as exc:
        raise SystemExit(str(exc)) from exc
    if not index.exists():
        raise SystemExit(f"Desktop UI not found at {index}")

    host = cfg.daemon.host or "127.0.0.1"
    if host in {"0.0.0.0", "::", "[::]"}:
        host = "127.0.0.1"
    origin = f"http://{host}:{cfg.daemon.port}"
    if wait_until_api(home, timeout=1.0):
        url = f"{origin}/ui/?token={token}"
    else:
        url = index.resolve().as_uri()

    try:
        import webview
    except ImportError:
        opened = webbrowser.open(url)
        if not opened:
            raise SystemExit(
                "Desktop extra missing. Install with: pip install 'mailkit[desktop]'\n"
                f"Or open {url}"
            )
        return 0

    window = webview.create_window(
        "Mailkit",
        url,
        js_api=DesktopBridge(home),
        width=1280,
        height=820,
        min_size=(720, 520),
        background_color="#2A1216",
    )

    def inject():
        deadline = time.time() + 12
        js = f"window.mailkitDesktop && window.mailkitDesktop.setToken({token!r}, {origin!r})"
        while time.time() < deadline:
            try:
                window.evaluate_js(js)
                return
            except Exception:
                time.sleep(0.25)
        log.warning("could not inject API token")

    threading.Thread(target=inject, daemon=True).start()
    webview.start()
    return 0

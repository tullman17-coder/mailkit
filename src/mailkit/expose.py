"""Public HTTPS relay in front of the loopback API (cloudflared quick tunnel)."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

from mailkit.errors import ConfigError, DaemonError
from mailkit.paths import data_dir

URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def expose_path(root: Path | None = None) -> Path:
    return (root or data_dir()) / "expose.json"


def _load(root: Path | None = None) -> dict:
    path = expose_path(root)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _save(root: Path | None, payload: dict) -> None:
    path = expose_path(root)
    path.write_text(json.dumps(payload, indent=2) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def find_cloudflared() -> str | None:
    return shutil.which("cloudflared")


def status(root: Path | None = None) -> dict:
    rec = _load(root)
    pid = rec.get("pid")
    alive = False
    if pid:
        try:
            os.kill(int(pid), 0)
            alive = True
        except OSError:
            alive = False
    rec["running"] = alive
    rec["cloudflared"] = find_cloudflared()
    return rec


def stop(root: Path | None = None) -> dict:
    rec = _load(root)
    pid = rec.get("pid")
    if pid:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass
    rec["running"] = False
    rec["pid"] = None
    _save(root, rec)
    return rec


def start(root: Path | None, *, origin: str, timeout: float = 25.0) -> dict:
    exe = find_cloudflared()
    if not exe:
        raise ConfigError(
            "cloudflared is not installed. brew install cloudflare/cloudflare/cloudflared "
            "— or skip the relay and push events with: mailkit webhooks add --url https://…"
        )
    current = status(root)
    if current.get("running") and current.get("url"):
        return current
    log_path = (root or data_dir()) / "logs" / "expose.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logf = open(log_path, "ab")
    proc = subprocess.Popen(
        [exe, "tunnel", "--url", origin, "--no-autoupdate"],
        stdout=logf,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    deadline = time.time() + timeout
    url = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            logf.close()
            raise DaemonError(f"cloudflared exited {proc.returncode}; see {log_path}")
        try:
            text = log_path.read_text(errors="replace")
        except OSError:
            text = ""
        found = URL_RE.findall(text)
        if found:
            url = found[-1]
            break
        time.sleep(0.25)
    rec = {
        "pid": proc.pid,
        "url": url,
        "origin": origin,
        "provider": "cloudflare",
        "log": str(log_path),
        "running": True,
    }
    _save(root, rec)
    logf.close()
    if not url:
        raise DaemonError(f"tunnel started pid {proc.pid} but no public URL yet; see {log_path}")
    return rec

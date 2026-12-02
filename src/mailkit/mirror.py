"""Last-seen mailbox snapshot for cloud agents when this Mac is unreachable."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path

from mailkit.logutil import get_logger
from mailkit.models import utcnow
from mailkit.paths import data_dir

log = get_logger("mailkit.mirror")


def snapshot_path(root: Path | None = None) -> Path:
    return (root or data_dir()) / "snapshot.json"


def build_snapshot(runtime, bus=None) -> dict:
    accounts = []
    for acc in runtime.config.accounts.values():
        accounts.append(
            {
                "id": acc.id,
                "name": acc.display_name(),
                "address": acc.address,
                "provider": acc.provider,
                "enabled": acc.enabled,
            }
        )
    messages = runtime.store.list_messages(limit=200)
    events = []
    if bus is not None:
        try:
            events = bus.replay(None, None, limit=100)
        except Exception:
            events = []
    hashes = []
    for rec in runtime.vault._data.get("api_keys", {}).values():
        if rec.get("hash"):
            hashes.append(rec["hash"])
    return {
        "schema": "mailkit.snapshot.v1",
        "ts": utcnow(),
        "accounts": accounts,
        "messages": messages,
        "events": events if isinstance(events, list) else [],
        "key_hashes": sorted(set(hashes)),
    }


def write_snapshot(runtime, bus=None) -> Path:
    payload = build_snapshot(runtime, bus)
    path = snapshot_path(runtime.root)
    path.write_text(json.dumps(payload, default=str))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def push_snapshot(runtime, bus=None) -> bool:
    url = (runtime.config.daemon.relay_url or os.environ.get("MAILKIT_RELAY_URL") or "").rstrip("/")
    token = runtime.config.daemon.relay_token or os.environ.get("MAILKIT_RELAY_TOKEN") or ""
    write_snapshot(runtime, bus)
    if not url:
        return False
    body = json.dumps(build_snapshot(runtime, bus), default=str).encode("utf-8")
    req = urllib.request.Request(
        url + "/mirror",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "mailkit/0.1.1",
            "Authorization": f"Bearer {token}" if token else "",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        log.warning("relay push HTTP %s", exc.code)
        return False
    except Exception as exc:
        log.warning("relay push failed: %s", exc)
        return False


def start_mirror_loop(runtime, bus, stop: threading.Event, interval: float = 60.0) -> None:
    def loop():
        while not stop.wait(max(15.0, interval)):
            try:
                push_snapshot(runtime, bus)
            except Exception as exc:
                log.warning("mirror loop: %s", exc)

    threading.Thread(target=loop, name="mailkit-mirror", daemon=True).start()
    try:
        push_snapshot(runtime, bus)
    except Exception as exc:
        log.warning("initial mirror: %s", exc)

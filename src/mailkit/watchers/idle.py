"""IMAP IDLE watcher. Primary real-time mechanism for standard IMAP."""

from __future__ import annotations

import queue
import socket
import threading
import time
from typing import Any, Callable

from mailkit.backoff import Backoff
from mailkit.config import AccountConfig
from mailkit.ids import idempotency_key, new_id
from mailkit.logutil import get_logger
from mailkit.models import Event, utcnow
from mailkit.providers.imap_smtp import ImapSmtpProvider

log = get_logger("mailkit.idle")
_RESPONSE_TIMEOUT_SECONDS = 10.0  # Preserve the previous DONE response budget.
_SEND_TIMEOUT_SECONDS = 1.0


class IdleWatcher:
    plugin_type = "watcher"
    id = "idle"

    def supports(self, account: AccountConfig, provider: Any) -> bool:
        return "idle" in getattr(provider, "capabilities", lambda: set())()

    def watch(self, account: AccountConfig, provider: ImapSmtpProvider, emit: Callable[[Event], None], stop: threading.Event) -> None:
        mailbox = account.folders.inbox or "INBOX"
        backoff = Backoff(initial=1, maximum=120)
        while not stop.is_set():
            client = None
            try:
                client = provider.open_idle_client()
                typ, _ = client.select(f'"{mailbox}"' if mailbox.upper() != "INBOX" else "INBOX")
                if typ != "OK":
                    raise RuntimeError(f"cannot select {mailbox}")
                last_uid = 0
                try:
                    # Index mail already in the folder so the UI is not empty.
                    provider.list_messages(mailbox, limit=80)
                except Exception as exc:
                    log.warning("initial mailbox index failed account=%s: %s", account.id, exc)
                try:
                    uids = provider.recent_uids(mailbox, None)
                    last_uid = max(uids) if uids else 0
                except Exception:
                    pass
                emit(
                    Event(
                        id=new_id("evt"),
                        ts=utcnow(),
                        account_id=account.id,
                        provider_id=provider.id,
                        mailbox=mailbox,
                        type="account.connected",
                        idempotency_key=idempotency_key(account.id, mailbox, "account.connected", "idle"),
                    )
                )
                backoff.reset()
                self._idle_loop(account, provider, client, mailbox, last_uid, emit, stop)
            except Exception as exc:
                log.warning("IDLE error account=%s: %s", account.id, exc)
                emit(
                    Event(
                        id=new_id("evt"),
                        ts=utcnow(),
                        account_id=account.id,
                        provider_id=getattr(provider, "id", "imap"),
                        mailbox=mailbox,
                        type="account.disconnected",
                        data={"error": str(exc)},
                    )
                )
                stop.wait(backoff.fail())
            finally:
                if client is not None:
                    try:
                        client.logout()
                    except Exception:
                        try:
                            client.shutdown()
                        except Exception:
                            pass

    def _idle_loop(self, account, provider, client, mailbox, last_uid, emit, stop) -> None:
        # Slice IDLE into 60s windows so shutdown is prompt; IMAP servers cap IDLE near 29 minutes.
        if not last_uid:
            try:
                known = provider.recent_uids(mailbox, None)
                last_uid = max(known) if known else 0
            except Exception:
                last_uid = 0
        while not stop.is_set():
            notified = _wait_idle(client, 60.0, stop)
            if stop.is_set():
                return
            try:
                new_uids = provider.recent_uids(mailbox, last_uid if last_uid else None)
            except Exception as exc:
                log.info("uid refresh failed: %s", exc)
                raise
            if not last_uid:
                last_uid = max(new_uids) if new_uids else 0
                continue
            for uid in new_uids:
                if uid <= last_uid:
                    continue
                last_uid = max(last_uid, uid)
                try:
                    msg = provider.get_message(mailbox, str(uid), peek=True)
                except Exception as exc:
                    log.warning("fetch uid %s failed: %s", uid, exc)
                    continue
                emit(
                    Event(
                        id=new_id("evt"),
                        ts=utcnow(),
                        account_id=account.id,
                        provider_id=provider.id,
                        mailbox=mailbox,
                        type="message.created",
                        thread_id=msg.thread_id,
                        message=msg.summary(),
                        idempotency_key=idempotency_key(account.id, mailbox, "message.created", str(uid)),
                    )
                )
            if not notified:
                try:
                    client.noop()
                except Exception:
                    raise


def _wait_idle(client, duration: float, stop: threading.Event) -> bool:
    """Block in IDLE until a server untagged response or timeout."""
    if hasattr(client, "idle"):
        deadline = time.time() + duration
        try:
            with client.idle(duration=duration) as idler:
                for _typ, data in idler:
                    if stop.is_set():
                        return False
                    joined = b" ".join(x if isinstance(x, bytes) else str(x).encode() for x in (data or []))
                    if any(token in joined.upper() for token in (b"EXISTS", b"EXPUNGE", b"FETCH", b"RECENT")):
                        return True
                    if time.time() >= deadline:
                        return False
        except Exception:
            raise
        return False
    return _idle_legacy(client, duration, stop)


def _idle_legacy(client, duration: float, stop: threading.Event) -> bool:
    if stop.is_set() or duration <= 0:
        return False
    sock = client.socket()
    original_timeout = sock.gettimeout()
    tag = client._new_tag()
    responses = queue.Queue()

    def read_responses():
        # Only imaplib reads: its buffered file may already contain later replies
        # or FETCH literals. Socket recv/select cannot safely replace that reader.
        try:
            while True:
                response = client._get_response()
                client._check_bye()
                complete = client.tagged_commands[tag] is not None
                responses.put((response, complete))
                if complete:
                    return
        except Exception as exc:
            responses.put(exc)

    def send(data):
        # A socket timeout would also affect the concurrent buffered reader.
        # Bound only the write; an expired exchange must discard this socket.
        expired = threading.Event()
        def expire():
            expired.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        timer = threading.Timer(_SEND_TIMEOUT_SECONDS, expire)
        timer.name = "mailkit-idle-send-deadline"
        timer.daemon = True
        timer.start()
        try:
            client.send(data)
        finally:
            timer.cancel()
            timer.join()
        if expired.is_set():
            raise TimeoutError("IMAP IDLE write deadline exceeded")

    reader = threading.Thread(target=read_responses, name="mailkit-idle-reader", daemon=True)
    continuation = done = notified = False
    idle_deadline = time.monotonic() + duration
    deadline = min(idle_deadline, time.monotonic() + _RESPONSE_TIMEOUT_SECONDS)
    try:
        sock.settimeout(None)
        send(tag + b" IDLE\r\n")
        # Buffered socket readers cannot be resumed after a read timeout. The
        # caller bounds the whole read (including trickling partial replies),
        # and shuts down this dedicated socket on any incomplete exchange.
        reader.start()
        while True:
            now = time.monotonic()
            if stop.is_set():
                deadline = min(deadline, now + 1.0)
            ending = stop.is_set() or now >= deadline
            if not done and (ending or (continuation and notified)):
                if not continuation:
                    raise TimeoutError("IMAP IDLE continuation deadline exceeded")
                send(b"DONE\r\n")
                done = True
                deadline = now + 1.0 if stop.is_set() else time.monotonic() + _RESPONSE_TIMEOUT_SECONDS
            if done and now >= deadline:
                raise TimeoutError("IMAP IDLE completion deadline exceeded")
            try:
                item = responses.get(timeout=min(0.05, max(0, deadline - time.monotonic())))
            except queue.Empty:
                continue
            if isinstance(item, Exception):
                raise item
            response, complete = item
            if complete:
                reader.join()
                typ, _ = client._command_complete("IDLE", tag)
                if typ != "OK" or not done:
                    raise client.abort("IMAP IDLE did not complete after DONE")
                return notified
            if response is None:
                if continuation:
                    raise client.abort("unexpected IMAP IDLE continuation")
                continuation = True
                deadline = idle_deadline
            else:
                fields = response.upper().split(b" ", 3)
                if len(fields) >= 3 and fields[0] == b"*" and fields[1].isdigit():
                    notified |= fields[2] in (b"EXISTS", b"EXPUNGE", b"FETCH", b"RECENT")
    except BaseException:
        # Never return a failed/partially consumed exchange to NOOP or LOGOUT.
        client.state = "LOGOUT"
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if reader.ident is not None:
            reader.join(timeout=1.0)
        raise
    finally:
        sock.settimeout(original_timeout)
        if client.state == "LOGOUT" and not reader.is_alive():
            client.shutdown()


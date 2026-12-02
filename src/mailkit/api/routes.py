"""HTTP route table for the local v1 API."""

from __future__ import annotations

import json
import hashlib
import hmac
import threading
import time
from typing import Any
from urllib.parse import unquote

from mailkit.api.http import App, Response, json_response
from mailkit.compose import build_message, reply_subject, recipients
from dataclasses import fields

from mailkit.config import AccountConfig, FolderSettings, ImapSettings, SmtpSettings, OAuthSettings, save_config
from mailkit.discovery import discover
from mailkit.authz import needed_scope, require_scope
from mailkit.errors import MailkitError, NetworkError, NotFoundError, UsageError, ConflictError
from mailkit.logutil import get_logger
from mailkit.ids import new_id
from mailkit.models import EventFilter, Mailbox, fail, ok, utcnow
from mailkit.rules import Rule, RulesEngine, event_filter_match

log = get_logger("mailkit.api")
# ponytail: one daemon serializes outbound draft/unsubscribe effects; split by account if throughput matters.
_action_lock = threading.RLock()


def dispatch(app: App, method: str, path: str, qs: dict, body: dict, handler) -> Any:
    parts = [p for p in path.split("/") if p]
    if not parts:
        return ok({"service": "mailkit", "api": "v1"})
    if parts[0] != "v1":
        raise UsageError("API is versioned under /v1/")
    rest = parts[1:]
    key = (method.upper(), rest[0] if rest else "")
    if method == "GET" and rest == ["health"]:
        return ok({"status": "ok", "ts": utcnow()})
    if handler is None:
        principal = {"id": "local", "name": "local", "scopes": ["read", "write", "admin"]}
    else:
        principal = getattr(handler, "principal", None)
    if rest[:1] != ["health"]:
        require_scope(principal, needed_scope(method, rest))
    if rest[:1] == ["keys"]:
        return _keys(app, method, rest[1:], body)
    if method == "GET" and rest == ["status"]:
        return ok(_status(app))
    if rest[:1] == ["doctor"]:
        return _doctor(app, method, rest[1:], qs, body)
    if rest[:1] == ["accounts"]:
        return _accounts(app, method, rest[1:], qs, body)
    if rest[:1] == ["mailboxes"]:
        return _mailboxes(app, method, rest[1:], qs, body)
    if rest[:1] == ["messages"]:
        return _messages(app, method, rest[1:], qs, body)
    if rest == ["send"] and method == "POST":
        return _send(app, body)
    if rest == ["reply"] and method == "POST":
        return _reply(app, body)
    if rest == ["unsubscribe"] and method == "POST":
        return _unsubscribe(app, body)
    if rest[:1] == ["events"]:
        return _events(app, method, rest[1:], qs, body, handler)
    if rest[:1] == ["subscriptions"]:
        return _subscriptions(app, method, rest[1:], qs, body)
    if rest[:1] == ["webhooks"]:
        return _webhooks(app, method, rest[1:], qs, body)
    if rest[:1] == ["rules"]:
        return _rules(app, method, rest[1:], qs, body)
    if rest[:1] == ["plugins"] and method == "GET":
        return ok(_plugins(app))
    if rest[:1] == ["discover"] and method in {"GET", "POST"}:
        address = body.get("address") or (qs.get("address") or [""])[0]
        spec = discover(address).to_dict()
        from mailkit.config import AccountConfig, OAuthSettings
        from mailkit.oauth_flow import resolve_client_id

        probe = AccountConfig(
            id="probe",
            address=address,
            provider=spec.get("provider_id") or "imap",
            oauth=OAuthSettings(
                auth_url=(spec.get("oauth") or {}).get("auth_url") or "",
                token_url=(spec.get("oauth") or {}).get("token_url") or "",
                scopes=(spec.get("oauth") or {}).get("scopes") or [],
            ),
        )
        spec["oauth_client_configured"] = bool(resolve_client_id(probe, vault=app.runtime.vault))
        return ok(spec)
    if rest == ["provider-hooks", "graph"] and method == "POST":
        # Graph validationToken handshake + notifications.
        token = (qs.get("validationToken") or [None])[0]
        if token:
            return Response(status=200, body=token.encode(), headers={"Content-Type": "text/plain"})
        for note in body.get("value") or []:
            app.bus.publish(
                __import__("mailkit.models", fromlist=["Event"]).Event(
                    id=new_id("evt"),
                    account_id=note.get("clientState") or "",
                    provider_id="graph",
                    type="message.updated",
                    data={"graph_notification": note},
                )
            )
        return ok({"accepted": True})
    raise NotFoundError(f"No route for {method} {path}")


def _status(app: App) -> dict:
    return {
        "schema": "mailkit.status.v1",
        "started_at": app.started_at,
        "accounts": app.supervisor.status(),
        "event_cursor": app.runtime.store.last_event_id(),
        "subscriptions": len(app.runtime.store.list_subscriptions()),
    }


def _oauth_status(app: App, acc: AccountConfig) -> str:
    if acc.auth not in {"oauth2", "xoauth2"}:
        return "password"
    secrets = app.runtime.vault.get_account(acc.id)
    if secrets.get("refresh_token") or secrets.get("access_token"):
        return "ready"
    session = getattr(app, "oauth_sessions", {}).get(acc.id)
    if session is not None:
        return session.status
    return "missing"


def _account_view(acc: AccountConfig, app: App | None = None) -> dict:
    view = {
        "schema": "mailkit.account.v1",
        "id": acc.id,
        "name": acc.display_name(),
        "address": acc.address,
        "provider": acc.provider,
        "auth": acc.auth,
        "enabled": acc.enabled,
        "watch": acc.watch,
        "imap": dict(acc.imap.__dict__),
        "smtp": dict(acc.smtp.__dict__),
        "folders": acc.folders.overrides(),
    }
    if app is not None:
        view["oauth_status"] = _oauth_status(app, acc)
        secrets = app.runtime.vault.get_account(acc.id)
        if secrets.get("username"):
            view["username"] = secrets["username"]
        session = getattr(app, "oauth_sessions", {}).get(acc.id)
        if session is not None:
            view["oauth_flow"] = session.public()
    return view


def _begin_oauth(app: App, acc: AccountConfig, secrets: dict, *, open_browser: bool = True):
    from mailkit.oauth_flow import start_oauth_session

    session = start_oauth_session(acc, secrets, open_browser=open_browser)
    app.oauth_sessions[acc.id] = session

    def _complete():
        try:
            tokens = session.wait()
            app.runtime.vault.put_account(acc.id, {**secrets, **tokens})
            if acc.enabled:
                app.supervisor.start_account(acc.id)
        except Exception as exc:
            session.status = "error"
            session.error = str(exc)

    threading.Thread(target=_complete, daemon=True, name=f"mailkit-oauth-{acc.id}").start()
    return session


def _reject_duplicate_address(app: App, acc) -> None:
    from mailkit.errors import ConflictError
    if any(a.address.casefold() == acc.address.casefold() for a in app.runtime.config.accounts.values()):
        raise ConflictError(f"{acc.address} is already added")


def _unique_account_id(app: App, acc) -> str:
    """Account ids default to the address's local part; add the domain, then a number, when that is taken."""
    taken = app.runtime.config.accounts
    if acc.id not in taken:
        return acc.id
    domain = acc.address.rsplit("@", 1)[-1].split(".")[0].lower()
    candidate = f"{acc.id}-{domain}" if domain else acc.id
    n = 2
    while candidate in taken:
        candidate, n = f"{acc.id}-{domain}-{n}", n + 1
    return candidate


def _validate_account(app: App, body: dict) -> dict:
    """Check a new password account's IMAP and SMTP logins without saving anything."""
    acc = _account_from_body(body)
    _reject_duplicate_address(app, acc)
    if acc.auth in {"oauth2", "xoauth2"}:
        raise UsageError("OAuth accounts are checked during sign-in")
    if not acc.imap.host or not acc.smtp.host:
        raise UsageError("Both IMAP and SMTP server hosts are required")
    if not body.get("password"):
        raise UsageError("A password or app password is required")
    secrets = {k: body[k] for k in ("password", "username") if body.get(k)}
    plugin = app.runtime.plugins.provider_for(acc)
    if not plugin:
        raise UsageError("Unsupported mail provider")
    provider = plugin.create(acc, secrets, store=None)
    try:
        provider.connect()
        boxes = provider.list_mailboxes()
    finally:
        provider.close()
    provider.check_smtp()
    return {"ok": True, "imap": True, "smtp": True, "mailboxes": len(boxes)}


def _add_account(app: App, body: dict):
    from mailkit.errors import ConflictError
    from mailkit.oauth_flow import resolve_client_id, resolve_client_secret

    acc = _account_from_body(body)
    _reject_duplicate_address(app, acc)
    if not body.get("id"):
        acc.id = _unique_account_id(app, acc)
    if acc.id in app.runtime.config.accounts:
        raise ConflictError(f"Account {acc.id} already exists")
    if not acc.imap.host:
        spec = discover(acc.address) if acc.address else None
        note = (spec.notes[0] if spec and spec.notes else "No IMAP server found for this address.")
        raise UsageError(note, details={"need": "imap_host", "discovery": spec.to_dict() if spec else {}})
    secrets = {
        k: body[k]
        for k in ("password", "username", "refresh_token", "access_token", "client_secret", "client_id")
        if body.get(k)
    }
    oauth_pending = False
    if acc.auth in {"oauth2", "xoauth2"}:
        cid = resolve_client_id(acc, secrets, vault=app.runtime.vault)
        secret = resolve_client_secret(acc, secrets, vault=app.runtime.vault)
        if cid:
            from mailkit.oauth_flow import require_usable_client_id

            require_usable_client_id(acc, cid)
            acc.oauth.client_id = cid
            secrets["client_id"] = cid
        if secret:
            secrets["client_secret"] = secret
        if body.get("client_id") or cid:
            app.runtime.vault.put_oauth_client(
                acc.provider or "gmail",
                {"client_id": cid or body.get("client_id"), "client_secret": secret},
            )
        has_tokens = bool(secrets.get("refresh_token") or secrets.get("access_token"))
        if not has_tokens and not acc.oauth.client_id:
            raise UsageError(
                "OAuth client_id is required once for this provider (Desktop app, PKCE).",
                details={"need": "client_id", "provider": acc.provider},
            )
        oauth_pending = not has_tokens
    app.runtime.config.accounts[acc.id] = acc
    save_config(app.runtime.config, app.runtime.root)
    if secrets:
        app.runtime.vault.put_account(acc.id, secrets)
    view = _account_view(acc, app)
    if oauth_pending:
        session = _begin_oauth(app, acc, secrets, open_browser=body.get("open_browser", True))
        view["oauth_status"] = session.status
        view["oauth_flow"] = session.public()
    elif acc.enabled:
        app.supervisor.start_account(acc.id)
    return ok(view)


def _merge_settings(cls, current, incoming: dict | None):
    if not incoming:
        return current
    cleaned = {k: v for k, v in incoming.items() if v is not None and v != ""}
    if not cleaned:
        return current
    return _fill(cls, current.__dict__, cleaned)


def apply_account_patch(runtime, acc: AccountConfig, body: dict) -> AccountConfig:
    if "name" in body and body["name"] is not None:
        acc.name = str(body["name"])
    if "address" in body and body["address"]:
        acc.address = str(body["address"])
    if "provider" in body and body["provider"]:
        acc.provider = str(body["provider"])
    if "auth" in body and body["auth"]:
        acc.auth = "password" if body["auth"] == "app_password" else str(body["auth"])
    if "enabled" in body and body["enabled"] is not None:
        acc.enabled = bool(body["enabled"])
    if "watch" in body and body["watch"]:
        acc.watch = str(body["watch"])
    if body.get("poll_interval") not in (None, ""):
        acc.poll_interval = int(body["poll_interval"])
    acc.imap = _merge_settings(ImapSettings, acc.imap, body.get("imap"))
    acc.smtp = _merge_settings(SmtpSettings, acc.smtp, body.get("smtp"))
    acc.folders = _merge_settings(FolderSettings, acc.folders, body.get("folders"))
    if body.get("oauth"):
        acc.oauth = _merge_settings(OAuthSettings, acc.oauth, body.get("oauth"))
    secrets = {
        k: body[k]
        for k in ("password", "username", "refresh_token", "access_token", "client_secret", "client_id")
        if body.get(k)
    }
    save_config(runtime.config, runtime.root)
    if secrets:
        current = runtime.vault.get_account(acc.id)
        runtime.vault.put_account(acc.id, {**current, **secrets})
    return acc


def _update_account(app: App, acc: AccountConfig, body: dict):
    apply_account_patch(app.runtime, acc, body)
    if acc.enabled:
        app.supervisor.start_account(acc.id)
    else:
        app.supervisor.stop_account(acc.id)
    return ok(_account_view(acc, app))


def _accounts(app: App, method: str, rest: list[str], qs: dict, body: dict):
    if method == "GET" and not rest:
        return ok([_account_view(a, app) for a in app.runtime.config.accounts.values()])
    if method == "POST" and not rest:
        return _add_account(app, body)
    if method == "POST" and rest == ["validate"]:
        return ok(_validate_account(app, body))
    if not rest:
        raise UsageError("Missing account id")
    account_id = unquote(rest[0])
    acc = app.runtime.config.accounts.get(account_id)
    if not acc:
        raise NotFoundError(f"Unknown account: {account_id}")
    if method == "GET" and len(rest) == 1:
        return ok(_account_view(acc, app))
    if method == "DELETE" and len(rest) == 1:
        app.runtime.drop_session(account_id)
        app.supervisor.stop_account(account_id)
        app.runtime.config.accounts.pop(account_id, None)
        save_config(app.runtime.config, app.runtime.root)
        app.runtime.vault.delete_account(account_id)
        getattr(app, "oauth_sessions", {}).pop(account_id, None)
        return ok({"removed": account_id})
    if method in {"PATCH", "PUT"} and len(rest) == 1:
        app.runtime.drop_session(account_id)
        return _update_account(app, acc, body)
    if rest[1:] == ["oauth"] and method == "GET":
        session = getattr(app, "oauth_sessions", {}).get(account_id)
        payload = {"status": _oauth_status(app, acc)}
        if session is not None:
            payload.update(session.public())
        return ok(payload)
    if rest[1:] == ["oauth"] and method == "POST":
        from mailkit.oauth_flow import require_usable_client_id

        secrets = app.runtime.vault.get_account(account_id)
        if body.get("client_id"):
            require_usable_client_id(acc, body["client_id"])
            acc.oauth.client_id = body["client_id"]
            secrets["client_id"] = body["client_id"]
            app.runtime.vault.put_oauth_client(acc.provider or "gmail", {"client_id": body["client_id"]})
            save_config(app.runtime.config, app.runtime.root)
        require_usable_client_id(acc, acc.oauth.client_id or secrets.get("client_id") or "")
        session = _begin_oauth(app, acc, secrets, open_browser=body.get("open_browser", True))
        return ok({**_account_view(acc, app), "oauth_flow": session.public()})
    if rest[1:] == ["test"] and method == "POST":
        provider, _, _ = app.runtime.provider_for(account_id)
        provider.connect()
        boxes = provider.list_mailboxes()
        provider.close()
        return ok({"ok": True, "mailboxes": [b.name for b in boxes]})
    if rest[1:] == ["mailboxes"] and method == "GET":
        with app.runtime.session(account_id) as provider:
            boxes = _fresh_boxes(provider)
        return ok([b.__dict__ if hasattr(b, "__dict__") else b for b in boxes])
    raise NotFoundError("Unknown accounts route")


def _fill(cls, *dicts: dict):
    merged: dict = {}
    for data in dicts:
        if data:
            merged.update(data)
    allowed = {f.name for f in fields(cls)}
    kwargs = {k: v for k, v in merged.items() if k in allowed and v is not None}
    if "port" in kwargs:
        kwargs["port"] = int(kwargs["port"])
    return cls(**kwargs)


def _account_from_body(body: dict) -> AccountConfig:
    address = body.get("address") or ""
    if not address:
        raise UsageError("address is required")
    acc_id = body.get("id") or address.split("@")[0].replace(".", "-")
    discovered = None
    if body.get("discover", True) and not (body.get("imap") or {}).get("host"):
        discovered = discover(address)
    imap = _fill(ImapSettings, discovered.to_dict()["imap"] if discovered else {}, body.get("imap") or {})
    smtp = _fill(SmtpSettings, discovered.to_dict()["smtp"] if discovered else {}, body.get("smtp") or {})
    oauth_body = body.get("oauth") or {}
    oauth = OAuthSettings(
        client_id=oauth_body.get("client_id") or body.get("client_id") or "",
        tenant=oauth_body.get("tenant") or "common",
        token_url=oauth_body.get("token_url") or (discovered.oauth_token_url if discovered else ""),
        auth_url=oauth_body.get("auth_url") or (discovered.oauth_auth_url if discovered else ""),
        scopes=oauth_body.get("scopes") or (discovered.oauth_scopes if discovered else []),
        pubsub_topic=oauth_body.get("pubsub_topic") or "",
        pubsub_subscription=oauth_body.get("pubsub_subscription") or "",
        graph_notify_url=oauth_body.get("graph_notify_url") or "",
    )
    folders = FolderSettings(**(body.get("folders") or {}))
    provider = body.get("provider") or (discovered.provider_id if discovered else "imap")
    auth = body.get("auth") or (discovered.auth_hint if discovered else "password")
    return AccountConfig(
        id=acc_id,
        name=body.get("name") or address,
        address=address,
        provider=provider,
        auth=auth if auth != "app_password" else "password",
        enabled=body.get("enabled", True),
        watch=body.get("watch") or "auto",
        poll_interval=int(body.get("poll_interval") or 45),
        imap=imap,
        smtp=smtp,
        oauth=oauth,
        folders=folders,
    )


FOLDER_LIST_TTL = 120.0


def _fresh_boxes(provider):
    boxes = provider.list_mailboxes()
    provider._boxes_cache = (time.monotonic(), boxes)
    return boxes


def _recent_boxes(provider):
    cached = getattr(provider, "_boxes_cache", None)
    if cached and time.monotonic() - cached[0] < FOLDER_LIST_TTL:
        return cached[1]
    return _fresh_boxes(provider)


def _mailboxes(app: App, method: str, rest: list[str], qs: dict, body: dict):
    account_id = (qs.get("account") or [None])[0]
    acc = app.runtime.config.require_account(account_id)
    with app.runtime.session(acc.id) as provider:
        boxes = _fresh_boxes(provider)
    return ok([_box_dict(b, acc.id) for b in boxes])


def _box_dict(box, account_id: str) -> dict:
    if hasattr(box, "__dict__"):
        data = dict(box.__dict__)
        data["account_id"] = account_id
        data["schema"] = "mailkit.mailbox.v1"
        return data
    return box


def _qbool(qs, name):
    raw = (qs.get(name) or [None])[0]
    if raw is None:
        return None
    return raw.lower() in {"1", "true", "yes"}


def _messages(app: App, method: str, rest: list[str], qs: dict, body: dict):
    if rest and rest[0] == "search" and method in {"GET", "POST"}:
        params = {**{k: v[0] if v else "" for k, v in qs.items()}, **body}
        return _list_messages(app, params)
    if rest and method == "GET" and rest[0] not in {"search"}:
        stored = app.runtime.store.get_message(rest[0])
        if stored and (stored.get("body_html") or stored.get("body_text")):
            return ok(stored)
        account_id = (stored or {}).get("account_id") or (qs.get("account") or [None])[0]
        mailbox = (stored or {}).get("mailbox") or (qs.get("mailbox") or ["INBOX"])[0]
        native = (stored or {}).get("native_id") or (stored or {}).get("uid") or rest[0]
        acc = app.runtime.config.require_account(account_id)
        with app.runtime.session(acc.id) as provider:
            fetched = provider.get_message(mailbox, str(native), peek=True)
        return ok(fetched.to_dict())
    if rest and method == "POST" and len(rest) >= 2:
        msg_id = rest[0]
        action = rest[1]
        return _mutate_message(app, msg_id, action, body, qs)
    if method == "GET":
        params = {k: v[0] if v else "" for k, v in qs.items()}
        return _list_messages(app, params)
    raise UsageError("Unsupported messages route")


def _list_messages(app: App, params: dict):
    unified = str(params.get("unified") or "").lower() in {"1", "true", "yes"}
    account_id = params.get("account")
    mailbox = params.get("mailbox") or params.get("section") or "INBOX"
    unread = params.get("unread")
    flagged = params.get("flagged")
    tagged = params.get("tagged") or params.get("tag")
    limit = int(params.get("limit") or 50)
    if unified:
        rows = app.runtime.store.list_messages(
            unread=_truth(unread),
            flagged=_truth(flagged),
            tagged=tagged or None,
            since=params.get("since") or None,
            before=params.get("before") or None,
            query=params.get("query") or params.get("text") or None,
            limit=limit,
        )
        return ok(rows)
    acc = app.runtime.config.require_account(account_id)
    with app.runtime.session(acc.id) as provider:
        return _list_live_or_cached(app, acc, provider, mailbox, tagged, limit, params)


def _list_live_or_cached(app: App, acc, provider, mailbox: str, tagged, limit: int, params: dict):
    # Resolve section names like inbox/saved/sent. The folder list rarely changes, so
    # reuse the connection's recent copy instead of a LIST round trip on every page.
    folder = mailbox
    if mailbox.lower() in {"inbox", "saved", "sent", "drafts", "archives", "trash", "junk"}:
        boxes = _recent_boxes(provider)
        role = mailbox.lower()
        match = next((b for b in boxes if getattr(b, "role", "") == role), None)
        if role == "saved" and (not match or match.name.upper() == "INBOX"):
            folder = match.name if match else "INBOX"
            params["flagged"] = "true"
        elif match:
            folder = match.name
    live = str(params.get("live") or "true").lower() != "false"
    if live:
        try:
            messages = provider.list_messages(
                folder,
                unread=_truth(params.get("unread")),
                flagged=_truth(params.get("flagged")),
                since=params.get("since"),
                before=params.get("before"),
                from_=params.get("from") or params.get("sender"),
                subject=params.get("subject"),
                text=params.get("query") or params.get("text"),
                limit=limit,
            )
            rows = [m.summary() for m in messages]
            if tagged:
                rows = [r for r in rows if tagged in (r.get("tags") or [])]
            return ok(rows)
        except Exception as exc:
            log.warning("live list failed account=%s mailbox=%s: %s", acc.id, folder, exc)
            if isinstance(exc, MailkitError):
                raise
            raise NetworkError(str(exc)) from exc
    rows = app.runtime.store.list_messages(
        account_id=acc.id,
        mailbox=folder,
        unread=_truth(params.get("unread")),
        flagged=_truth(params.get("flagged")),
        tagged=tagged or None,
        since=params.get("since") or None,
        before=params.get("before") or None,
        query=params.get("query") or params.get("text") or None,
        limit=limit,
    )
    return ok(rows)


def _truth(value) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    return str(value).lower() in {"1", "true", "yes"}


def _mutate_message(app: App, msg_id: str, action: str, body: dict, qs: dict):
    stored = app.runtime.store.get_message(msg_id)
    account_id = (stored or {}).get("account_id") or (qs.get("account") or [None])[0]
    mailbox = (stored or {}).get("mailbox") or (qs.get("mailbox") or ["INBOX"])[0]
    native = (stored or {}).get("native_id") or (stored or {}).get("uid") or body.get("native_id")
    acc = app.runtime.config.require_account(account_id)
    if action == "move":
        dest = body.get("mailbox") or body.get("dest")
        if not dest:
            raise UsageError("move requires mailbox")
        with app.runtime.session(acc.id) as provider:
            provider.move(mailbox, str(native), dest)
        if stored:
            stored["mailbox"] = dest
            app.runtime.store.conn.execute(
                "UPDATE messages SET mailbox=?, updated_at=? WHERE id=?",
                (dest, utcnow(), msg_id),
            )
            app.runtime.store.conn.commit()
        return ok({"moved": msg_id, "mailbox": dest, "account_id": acc.id})
    if action in {"flag", "unflag", "read", "unread"}:
        add, remove = [], []
        if action == "flag":
            add = ["Flagged"]
        elif action == "unflag":
            remove = ["Flagged"]
        elif action == "read":
            add = ["Seen"]
        else:
            remove = ["Seen"]
        with app.runtime.session(acc.id) as provider:
            provider.set_flags(mailbox, str(native), add=add, remove=remove)
        return ok({"id": msg_id, "action": action})
    if action == "tag":
        tags = body.get("tags") or body.get("tag") or []
        if isinstance(tags, str):
            tags = [tags]
        current = (stored or {}).get("tags") or []
        updated = app.runtime.store.set_tags(msg_id, list(current) + list(tags))
        return ok(updated or {"id": msg_id, "tags": tags})
    if action == "untag":
        tags = body.get("tags") or []
        if isinstance(tags, str):
            tags = [tags]
        current = [t for t in ((stored or {}).get("tags") or []) if t not in tags]
        updated = app.runtime.store.set_tags(msg_id, current)
        return ok(updated)
    raise UsageError(f"Unknown message action {action}")


def _send(app: App, body: dict):
    acc = app.runtime.config.require_account(body.get("account"))
    to = recipients(body.get("to") or [])
    cc = recipients(body.get("cc") or [])
    bcc = recipients(body.get("bcc") or [])
    if not to:
        raise UsageError("to is required")
    msg = build_message(
        from_addr=body.get("from") or acc.address,
        to=to,
        cc=cc,
        bcc=bcc,
        subject=body.get("subject") or "",
        body=body.get("body") or body.get("text") or "",
        html=body.get("html"),
    )
    provider, _, _ = app.runtime.provider_for(acc.id)
    try:
        mid = provider.send(acc.address, to + cc + bcc, msg.as_bytes())
        return ok({"message_id": mid, "account_id": acc.id})
    finally:
        provider.close()


def _save_draft(app: App, acc, provider, msg, original_key: str):
    digest = hashlib.sha256(f"{acc.id}:{original_key}".encode()).hexdigest()
    msg.replace_header("Message-ID", f"<mailkit-draft-{digest}@mailkit.local>")
    key = f"draft:{digest}"
    with _action_lock:
        # Commit intent before APPEND. An uncertain outcome can only be reconciled, never blindly repeated.
        existing = app.runtime.store.get_meta(key)
        app.runtime.store.set_meta(key, existing or json.dumps({"status": "pending"}))
        result = provider.save_draft(msg.as_bytes(), lookup_only=bool(existing))
        result = {**result, "status": "draft_saved", "sent": False}
        app.runtime.store.set_meta(key, json.dumps(result))
        return ok(result)


def _reply(app: App, body: dict):
    if "draft" in body and not isinstance(body["draft"], bool):
        raise UsageError("draft must be a boolean")
    msg_id = body.get("id") or body.get("message_id")
    stored = app.runtime.store.get_message(msg_id) if msg_id else None
    if not stored:
        raise NotFoundError("Original message not found; pass id of a cached message")
    if body.get("account") and body["account"] != stored.get("account_id"):
        raise UsageError("Reply account must match the original message account")
    acc = app.runtime.config.require_account(stored.get("account_id"))
    to = recipients(body["to"] if "to" in body else
                    [a.get("address") for a in (stored.get("reply_to") or stored.get("from") or []) if a.get("address")])
    if not to:
        raise UsageError("Reply requires a recipient")
    refs = stored.get("references") or []
    if stored.get("message_id"):
        refs = list(refs) + [stored["message_id"]]
    msg = build_message(
        from_addr=acc.address,
        to=to,
        subject=body.get("subject") or reply_subject(stored.get("subject") or ""),
        body=body.get("body") or body.get("text") or "",
        html=body.get("html"),
        in_reply_to=stored.get("message_id"),
        references=refs,
    )
    provider, _, _ = app.runtime.provider_for(acc.id)
    try:
        if body.get("draft") is True:
            return _save_draft(app, acc, provider, msg, f"reply:{stored.get('message_id') or stored['id']}")
        mid = provider.send(acc.address, to, msg.as_bytes())
        native = stored.get("native_id") or stored.get("uid")
        if native:
            try:
                provider.set_flags(stored.get("mailbox") or "INBOX", str(native), add=["Answered"])
            except Exception:
                pass
        return ok({"message_id": mid, "account_id": acc.id, "in_reply_to": stored.get("message_id")})
    finally:
        provider.close()


def _unsubscribe(app: App, body: dict):
    from mailkit import unsubscribe

    stored = app.runtime.store.get_message(body.get("id")) if body.get("id") else None
    if not stored:
        raise NotFoundError("Original message not found; read/cache it first")
    if body.get("account") and body["account"] != stored.get("account_id"):
        raise UsageError("Unsubscribe account must match the original message account")
    acc = app.runtime.config.require_account(stored.get("account_id"))
    # Pre-upgrade cached bodies may lack these fields. Refresh headers, never mine body links.
    if "list_unsubscribe" not in stored:
        provider, _, _ = app.runtime.provider_for(acc.id)
        try:
            stored = provider.get_message(stored["mailbox"], str(stored.get("native_id") or stored["uid"]), peek=True).to_dict()
        finally:
            provider.close()
    plan = unsubscribe.preview(stored)
    token = body.get("confirmation_token")
    if token is None:
        return ok({**plan, "account_id": acc.id, "id": stored["id"]})
    if (not isinstance(token, str) or len(token) != 64 or any(c not in "0123456789abcdef" for c in token)
            or not hmac.compare_digest(token, plan["confirmation_token"])):
        raise UsageError("Unsubscribe target changed or confirmation token is invalid; preview again")
    if plan["method"] == "mailto":
        msg = build_message(from_addr=acc.address, to=recipients(plan["to"]),
                            subject=plan["subject"] or "Unsubscribe",
                            body=plan["body"] or "Please unsubscribe this email address from this mailing list.")
        provider, _, _ = app.runtime.provider_for(acc.id)
        try:
            return _save_draft(app, acc, provider, msg, f"unsubscribe:{token}")
        finally:
            provider.close()
    if plan["method"] != "https_one_click":
        raise UsageError(plan.get("reason") or "This unsubscribe requires manual review")
    key = f"unsubscribe:{token}"
    with _action_lock:
        previous = app.runtime.store.get_meta(key)
        if previous:
            receipt = json.loads(previous)
            if receipt.get("status") == "request_accepted":
                return ok({**receipt, "already_requested": True})
            raise ConflictError("A prior unsubscribe attempt is pending, failed or uncertain; inspect before retrying")
        app.runtime.store.set_meta(key, json.dumps({"status": "pending"}))
        result = {**unsubscribe.execute(plan), "account_id": acc.id}
        app.runtime.store.set_meta(key, json.dumps(result))
        if not result.get("ok"):
            raise NetworkError("Unsubscribe was not confirmed; no automatic retry. Inspect the request outcome", details=result)
        return ok(result)


def _events(app: App, method: str, rest: list[str], qs: dict, body: dict, handler):
    if rest == ["stream"] and method == "GET":
        filt = EventFilter.from_dict({k: v[0] if len(v) == 1 else v for k, v in qs.items() if k not in {"token", "cursor"}})
        cursor = (qs.get("cursor") or [None])[0]
        stop = threading.Event()

        def stream(wfile):
            for ev in app.bus.stream(filt, cursor, stop):
                chunk = f"id: {ev.get('id')}\nevent: {ev.get('type')}\ndata: {json.dumps(ev)}\n\n"
                wfile.write(chunk.encode("utf-8"))
                wfile.flush()

        return Response(stream=stream)
    if rest == ["ack"] and method == "POST":
        sub = body.get("subscription_id")
        event_id = body.get("event_id")
        if not sub or not event_id:
            raise UsageError("subscription_id and event_id required")
        app.runtime.store.ack(sub, event_id, "acked")
        return ok({"acked": event_id})
    if method == "GET" and not rest:
        filt = EventFilter.from_dict({k: v[0] if len(v) == 1 else v for k, v in qs.items() if k not in {"token", "cursor", "limit"}})
        cursor = (qs.get("cursor") or [None])[0]
        limit = int((qs.get("limit") or ["50"])[0])
        return ok(app.bus.replay(filt, cursor, limit=limit))
    raise NotFoundError("Unknown events route")


def _subscriptions(app: App, method: str, rest: list[str], qs: dict, body: dict):
    if method == "GET" and not rest:
        rows = []
        for s in app.runtime.store.list_subscriptions():
            item = dict(s)
            item["filter"] = json.loads(item.pop("filter_json") or "{}")
            item["schema"] = "mailkit.subscription.v1"
            rows.append(item)
        return ok(rows)
    if method == "POST" and not rest:
        sub_id = body.get("id") or new_id("sub")
        filt = EventFilter.from_dict(body.get("filter") or body)
        app.runtime.store.save_subscription(
            sub_id,
            body.get("name") or sub_id,
            filt,
            durable=body.get("durable", True),
            ack_required=body.get("ack_required", True),
            cursor=body.get("cursor") or app.runtime.store.last_event_id(),
        )
        return ok({"id": sub_id, "filter": filt.to_dict()})
    if rest and method == "DELETE":
        app.runtime.store.delete_subscription(rest[0])
        return ok({"removed": rest[0]})
    raise UsageError("Unknown subscriptions route")


def _webhooks(app: App, method: str, rest: list[str], qs: dict, body: dict):
    if method == "GET" and not rest:
        rows = []
        for h in app.runtime.store.list_webhooks():
            item = dict(h)
            item["filter"] = json.loads(item.pop("filter_json") or "{}")
            item["schema"] = "mailkit.webhook.v1"
            rows.append(item)
        return ok(rows)
    if method == "POST" and not rest:
        import os

        hook_id = body.get("id") or new_id("wh")
        url = body.get("url")
        if not url:
            raise UsageError("url is required")
        filt = EventFilter.from_dict(body.get("filter") or {})
        app.runtime.store.save_webhook(hook_id, body.get("name") or hook_id, url, filt, enabled=body.get("enabled", True))
        secret = body.get("secret") or os.urandom(24).hex()
        app.runtime.vault.put_webhook_secret(hook_id, secret)
        return ok({"id": hook_id, "url": url, "secret": secret})
    if rest and method == "DELETE":
        app.runtime.store.delete_webhook(rest[0])
        return ok({"removed": rest[0]})
    raise UsageError("Unknown webhooks route")


def _rules(app: App, method: str, rest: list[str], qs: dict, body: dict):
    if method == "GET" and not rest:
        return ok(app.runtime.store.list_rules())
    if method == "POST" and rest == ["test"]:
        engine = RulesEngine(
            [
                Rule(
                    id=r["id"],
                    name=r.get("name") or "",
                    priority=int(r.get("priority") or 0),
                    enabled=bool(r.get("enabled")),
                    stop=bool(r.get("stop")),
                    match=r.get("match") or {},
                    actions=r.get("actions") or {},
                )
                for r in app.runtime.store.list_rules()
            ]
        )
        from mailkit.supervisor import _message_from_summary

        msg = _message_from_summary(body.get("message") or body)
        action = engine.evaluate(msg, account_id=body.get("account_id") or msg.account_id, mailbox=body.get("mailbox") or msg.mailbox)
        return ok(action.__dict__)
    if method == "POST" and not rest:
        rule_id = body.get("id") or new_id("rule")
        app.runtime.store.save_rule(
            rule_id,
            body.get("name") or rule_id,
            int(body.get("priority") or 0),
            bool(body.get("enabled", True)),
            bool(body.get("stop", False)),
            body.get("match") or {},
            body.get("actions") or {},
        )
        return ok({"id": rule_id})
    if rest and method == "DELETE":
        app.runtime.store.delete_rule(rest[0])
        return ok({"removed": rest[0]})
    raise UsageError("Unknown rules route")


def _doctor(app: App, method: str, rest: list[str], qs: dict, body: dict):
    from mailkit.doctor import run_doctor

    repair = method == "POST" or str((qs.get("repair") or ["false"])[0]).lower() in {"1", "true", "yes"}
    if rest and rest[0] == "repair":
        repair = True
    report = run_doctor(app.runtime.root, repair=repair, app=app, runtime=app.runtime)
    return ok(report.to_dict())


def _plugins(app: App) -> dict:
    return {
        "providers": sorted(app.runtime.plugins.providers),
        "auth": sorted(app.runtime.plugins.auth),
        "hooks": sorted(app.runtime.plugins.hooks),
        "watchers": sorted(app.runtime.plugins.watchers),
    }


def _keys(app: App, method: str, rest: list[str], body: dict):
    vault = app.runtime.vault
    if method == "GET" and not rest:
        return ok(vault.list_api_keys())
    if method == "POST" and not rest:
        scopes = body.get("scopes") or body.get("scope") or []
        if isinstance(scopes, str):
            scopes = [s.strip() for s in scopes.split(",") if s.strip()]
        created = vault.create_api_key(body.get("name") or "agent", scopes)
        return ok(created)
    if rest and method == "DELETE":
        if not vault.delete_api_key(rest[0]):
            raise NotFoundError(f"Unknown key {rest[0]}")
        return ok({"removed": rest[0]})
    raise UsageError("Unknown keys route")

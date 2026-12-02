"""Bearer tokens: the local daemon token plus named agent API keys."""

from __future__ import annotations

import hmac
from typing import Any

from mailkit.errors import AuthError

SCOPES = ("read", "write", "admin")
LOCAL_PRINCIPAL = {"id": "local", "name": "daemon", "scopes": ["read", "write", "admin"]}


def normalize_scopes(scopes: list[str] | None) -> list[str]:
    raw = [s.strip().lower() for s in (scopes or []) if s and s.strip()]
    if not raw:
        raw = ["read", "write"]
    if "admin" in raw:
        return ["read", "write", "admin"]
    out = [s for s in SCOPES if s in raw]
    return out or ["read"]


def has_scope(principal: dict | None, needed: str) -> bool:
    if not principal:
        return False
    have = set(principal.get("scopes") or [])
    if "admin" in have:
        return True
    return needed in have


def require_scope(principal: dict | None, needed: str) -> None:
    if not has_scope(principal, needed):
        raise AuthError(f"token lacks {needed} scope")


def needed_scope(method: str, rest: list[str]) -> str:
    """Minimum scope for a /v1 route. health is unauthenticated."""
    method = method.upper()
    head = rest[0] if rest else ""
    if head in {"keys", "doctor", "rules"}:
        return "admin"
    if head == "accounts" and method != "GET":
        return "admin"
    if method == "GET":
        return "read"
    if head in {"send", "reply", "unsubscribe", "messages", "subscriptions", "events", "webhooks"}:
        return "write"
    return "read"


def _same_secret(a: str, b: str) -> bool:
    if not a or not b or len(a) != len(b):
        return False
    return hmac.compare_digest(a, b)


def resolve_principal(app: Any, token: str) -> dict | None:
    if not token:
        return None
    if _same_secret(token, getattr(app, "token", "") or ""):
        return dict(LOCAL_PRINCIPAL)
    vault = getattr(getattr(app, "runtime", None), "vault", None)
    if vault is None:
        return None
    rec = vault.verify_api_key(token)
    return rec

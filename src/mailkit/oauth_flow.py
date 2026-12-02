"""Loopback OAuth2 authorization-code + PKCE flow for Gmail and Microsoft."""

from __future__ import annotations

import base64
import hashlib
import http.server
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass, field
from secrets import token_urlsafe
from typing import Any

from mailkit.auth.xoauth2 import oauth_tokens
from mailkit.config import AccountConfig
from mailkit.errors import AuthError


def looks_like_google_client_id(client_id: str) -> bool:
    text = (client_id or "").strip()
    return ".apps.googleusercontent.com" in text and " " not in text


def require_usable_client_id(account: AccountConfig, client_id: str) -> None:
    """Refuse IDs that will 401 at Google before we open the browser."""
    from mailkit.errors import UsageError

    cid = (client_id or "").strip()
    host = urllib.parse.urlparse(account.oauth.auth_url or "").netloc.lower()
    gmail = account.provider == "gmail" or "google" in host
    if gmail and not looks_like_google_client_id(cid):
        raise UsageError(
            "That is not a Google OAuth client ID. Create a Desktop app client in Google Cloud "
            "(APIs & Services → Credentials). It looks like 123-abc.apps.googleusercontent.com. "
            "Or choose Use app password — no Cloud project needed.",
            details={"need": "client_id", "provider": "gmail"},
        )


_ENV_CLIENT_IDS = {
    "gmail": ("MAILKIT_GMAIL_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_ID"),
    "graph": ("MAILKIT_GRAPH_CLIENT_ID", "MICROSOFT_OAUTH_CLIENT_ID"),
    "yahoo": ("MAILKIT_YAHOO_CLIENT_ID", "YAHOO_OAUTH_CLIENT_ID"),
}

# Keep the loopback callback off the engine port (8765/8766).
OAUTH_CALLBACK_PORT = 18766


def pkce_pair() -> tuple[str, str]:
    verifier = token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def resolve_client_id(account: AccountConfig, secrets: dict | None = None, vault: Any = None) -> str:
    secrets = secrets or {}
    for candidate in (account.oauth.client_id, secrets.get("client_id")):
        if candidate:
            return str(candidate)
    provider = (account.provider or "").lower()
    if vault is not None:
        for key in (provider, "gmail" if provider in {"auto", "imap"} else provider):
            stored = vault.get_oauth_client(key) or {}
            if stored.get("client_id"):
                return str(stored["client_id"])
    for env_key in _ENV_CLIENT_IDS.get(provider, ()) + ("MAILKIT_OAUTH_CLIENT_ID",):
        value = os.environ.get(env_key)
        if value:
            return value
    if provider in {"auto", "imap"}:
        for env_key in _ENV_CLIENT_IDS["gmail"] + _ENV_CLIENT_IDS["graph"]:
            value = os.environ.get(env_key)
            if value:
                return value
    return ""


def resolve_client_secret(account: AccountConfig, secrets: dict | None = None, vault: Any = None) -> str:
    secrets = secrets or {}
    if secrets.get("client_secret"):
        return str(secrets["client_secret"])
    provider = (account.provider or "").lower()
    if vault is not None:
        stored = vault.get_oauth_client(provider) or {}
        if stored.get("client_secret"):
            return str(stored["client_secret"])
    for env_key in (
        "MAILKIT_OAUTH_CLIENT_SECRET",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "MICROSOFT_OAUTH_CLIENT_SECRET",
        "MAILKIT_YAHOO_CLIENT_SECRET",
        "YAHOO_OAUTH_CLIENT_SECRET",
    ):
        value = os.environ.get(env_key)
        if value:
            return value
    return ""


def authorization_url(
    account: AccountConfig,
    redirect_uri: str,
    state: str,
    *,
    code_challenge: str | None = None,
    login_hint: str | None = None,
) -> str:
    params = {
        "client_id": account.oauth.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(account.oauth.scopes),
        "state": state,
    }
    host = urllib.parse.urlparse(account.oauth.auth_url or "").netloc.lower()
    provider = (account.provider or "").lower()
    if "google" in host or provider == "gmail":
        params["access_type"] = "offline"
        params["prompt"] = "consent"
        params["include_granted_scopes"] = "true"
    elif "microsoftonline" in host or provider == "graph":
        params["response_mode"] = "query"
        params["prompt"] = "select_account"
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"
    hint = login_hint or account.address
    if hint:
        params["login_hint"] = hint
    return account.oauth.auth_url + "?" + urllib.parse.urlencode(params)


def open_authorize_url(url: str) -> None:
    try:
        if sys.platform == "darwin":
            subprocess.Popen(
                ["open", url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        webbrowser.open(url)
    except Exception:
        try:
            webbrowser.open(url)
        except Exception:
            pass


def _bind_loopback(start: int = OAUTH_CALLBACK_PORT, span: int = 20) -> tuple[http.server.HTTPServer, int]:
    last_exc: Exception | None = None
    for port in range(start, start + span):
        try:
            server = http.server.HTTPServer(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
            return server, port
        except OSError as exc:
            last_exc = exc
    raise AuthError(f"No free loopback port for OAuth callback ({start}-{start + span - 1})") from last_exc


@dataclass
class OAuthSession:
    account: AccountConfig
    secrets: dict = field(default_factory=dict)
    status: str = "starting"
    authorize_url: str = ""
    error: str = ""
    tokens: dict | None = None
    port: int = OAUTH_CALLBACK_PORT
    open_browser: bool = True
    _done: threading.Event = field(default_factory=threading.Event)
    _code: str = ""
    _server: http.server.HTTPServer | None = None

    def public(self) -> dict:
        return {
            "status": self.status,
            "authorize_url": self.authorize_url,
            "error": self.error,
        }

    def start(self) -> "OAuthSession":
        if not self.account.oauth.client_id or not self.account.oauth.auth_url or not self.account.oauth.token_url:
            raise AuthError("OAuth client_id, auth_url, and token_url are required")
        state = token_urlsafe(16)
        verifier, challenge = pkce_pair()
        holder = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/oauth/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                if qs.get("state", [""])[0] != state:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"state mismatch")
                    holder.status = "error"
                    holder.error = "OAuth state mismatch"
                    holder._done.set()
                    return
                holder._code = qs.get("code", [""])[0]
                if qs.get("error"):
                    holder.status = "error"
                    holder.error = qs.get("error_description", qs.get("error"))[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    b"<html><body style='font-family:sans-serif;padding:2rem'>"
                    b"<p>Mailkit authorized. You can close this tab and return to the app.</p>"
                    b"</body></html>"
                )
                holder._done.set()

            def log_message(self, fmt, *args):
                return

        raw_server, port = _bind_loopback(self.port)
        raw_server.server_close()
        self.port = port
        redirect_uri = f"http://127.0.0.1:{port}/oauth/callback"
        self.authorize_url = authorization_url(
            self.account,
            redirect_uri,
            state,
            code_challenge=challenge,
            login_hint=self.account.address,
        )
        server = http.server.HTTPServer(("127.0.0.1", port), Handler)
        self._server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.status = "pending"
        if self.open_browser:
            open_authorize_url(self.authorize_url)
        threading.Thread(target=self._finish, args=(verifier, redirect_uri), daemon=True).start()
        return self

    def _finish(self, verifier: str, redirect_uri: str) -> None:
        try:
            if not self._done.wait(timeout=300):
                self.status = "error"
                self.error = "OAuth timed out waiting for the browser callback"
                return
            if self.status == "error":
                return
            if not self._code:
                self.status = "error"
                self.error = "OAuth callback did not include an authorization code"
                return
            payload = oauth_tokens(
                self.account.oauth.token_url,
                client_id=self.account.oauth.client_id,
                client_secret=self.secrets.get("client_secret") or "",
                code=self._code,
                redirect_uri=redirect_uri,
                extra={"code_verifier": verifier},
            )
            self.tokens = {
                "access_token": payload["access_token"],
                "refresh_token": payload.get("refresh_token") or self.secrets.get("refresh_token"),
                "token_expiry": int(time.time()) + int(payload.get("expires_in") or 3600),
                "client_id": self.account.oauth.client_id,
                "token_url": self.account.oauth.token_url,
            }
            self.status = "ready"
        except Exception as exc:
            self.status = "error"
            self.error = str(exc)
        finally:
            if self._server is not None:
                try:
                    self._server.shutdown()
                except Exception:
                    pass

    def wait(self, timeout: float = 300) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.status == "ready" and self.tokens:
                return self.tokens
            if self.status == "error":
                raise AuthError(self.error or "OAuth failed")
            time.sleep(0.2)
        raise AuthError("OAuth timed out waiting for the browser callback")


def start_oauth_session(
    account: AccountConfig, secrets: dict, *, port: int = OAUTH_CALLBACK_PORT, open_browser: bool = True
) -> OAuthSession:
    session = OAuthSession(account=account, secrets=dict(secrets or {}), port=port, open_browser=open_browser)
    return session.start()


def run_local_oauth(
    account: AccountConfig, secrets: dict, *, port: int = OAUTH_CALLBACK_PORT, open_browser: bool = True
) -> dict:
    cid = account.oauth.client_id or resolve_client_id(account, secrets)
    if cid and not account.oauth.client_id:
        account.oauth.client_id = cid
    secret = resolve_client_secret(account, secrets)
    merged = dict(secrets or {})
    if secret:
        merged["client_secret"] = secret
    session = start_oauth_session(account, merged, port=port, open_browser=open_browser)
    return session.wait()

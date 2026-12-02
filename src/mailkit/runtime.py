"""Shared runtime: config, vault, store, plugins, providers."""

from __future__ import annotations

import imaplib
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mailkit.config import AppConfig, load_config
from mailkit.db import Store
from mailkit.errors import ConfigError, NetworkError, NotFoundError
from mailkit.plugins.registry import PluginRegistry, load_plugins
from mailkit.vault import Vault

# Mail servers and NAT routers silently drop idle connections. Past this age a pooled
# connection is replaced instead of probed, so a dead socket never stalls a request.
IDLE_RESET = 240.0


@dataclass
class _PoolEntry:
    lock: Any = field(default_factory=threading.Lock)
    provider: Any = None
    account: Any = None
    secrets: dict = field(default_factory=dict)
    used: float = 0.0


def _discard(provider) -> None:
    """Drop a provider's connection without a LOGOUT round trip (the socket may be dead)."""
    imap = getattr(provider, "_imap", None)
    if imap is None:
        return
    with suppress(Exception):
        imap.shutdown()
    provider._imap = None
    with suppress(Exception):
        provider._selected = None
        provider._uidvalidity.clear()


@dataclass
class Runtime:
    root: Path
    config: AppConfig
    vault: Vault
    store: Store
    plugins: PluginRegistry
    _pool: dict = field(default_factory=dict, repr=False)
    _pool_guard: Any = field(default_factory=threading.Lock, repr=False)

    def reload(self) -> None:
        self.config = load_config(self.root)

    def account(self, account_id: str | None, *, unified: bool = False):
        return self.config.require_account(account_id, unified=unified)

    def provider_for(self, account_id: str):
        acc = self.config.accounts.get(account_id)
        if not acc:
            raise NotFoundError(f"Unknown account: {account_id}")
        plugin = self.plugins.provider_for(acc)
        if not plugin:
            raise ConfigError(f"No provider plugin for account {account_id}")
        secrets = self.vault.get_account(account_id)
        provider = plugin.create(acc, secrets, store=self.store)
        if hasattr(provider, "vault"):
            provider.vault = self.vault
        return provider, acc, secrets

    @contextmanager
    def session(self, account_id: str):
        """Yield a pooled provider for one account, reusing its logged-in IMAP connection.

        Requests for the same account run one at a time on that connection; different
        accounts run in parallel. A connection idle for longer than IDLE_RESET is dropped
        without a round trip, and a network failure discards it so the next request
        reconnects. A changed account config or changed credentials builds a fresh provider.
        """
        acc = self.config.accounts.get(account_id)
        if not acc:
            raise NotFoundError(f"Unknown account: {account_id}")
        with self._pool_guard:
            entry = self._pool.setdefault(account_id, _PoolEntry())
        with entry.lock:
            secrets = self.vault.get_account(account_id)
            if entry.provider is not None and (entry.account is not acc or entry.secrets != secrets
                                               or time.monotonic() - entry.used > IDLE_RESET):
                _discard(entry.provider)
                entry.provider = None
            if entry.provider is None:
                entry.provider, _, _ = self.provider_for(account_id)
                entry.account, entry.secrets = acc, dict(secrets)
            try:
                yield entry.provider
            except (NetworkError, OSError, imaplib.IMAP4.abort, imaplib.IMAP4.error):
                _discard(entry.provider)
                entry.provider = None
                raise
            finally:
                entry.used = time.monotonic()

    def drop_session(self, account_id: str) -> None:
        with self._pool_guard:
            entry = self._pool.pop(account_id, None)
        if entry is not None:
            with entry.lock:
                if entry.provider is not None:
                    _discard(entry.provider)
                    entry.provider = None

    def close(self) -> None:
        for account_id in list(self._pool):
            self.drop_session(account_id)
        self.store.close()


def open_runtime(root: Path | None = None) -> Runtime:
    from mailkit.paths import data_dir

    home = data_dir(root)
    cfg = load_config(home)
    vault = Vault(home)
    store = Store(home)
    plugins = load_plugins(home)
    return Runtime(root=home, config=cfg, vault=vault, store=store, plugins=plugins)

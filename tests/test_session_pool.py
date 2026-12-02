"""Pooled provider sessions reuse one logged-in connection per account."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mailkit import runtime as runtime_module
from mailkit.config import AccountConfig, AppConfig
from mailkit.errors import NetworkError, NotFoundError
from mailkit.runtime import Runtime


class FakeProvider:
    def __init__(self):
        self._imap = Mock()
        self._selected = "INBOX"
        self._uidvalidity = {"INBOX": 1}


def make_runtime(secrets=None):
    secrets = secrets if secrets is not None else {"password": "one"}
    config = AppConfig(accounts={"work": AccountConfig(id="work", address="work@example.test")})
    created = []

    def create(acc, account_secrets, store=None):
        created.append(FakeProvider())
        return created[-1]

    plugins = SimpleNamespace(provider_for=lambda acc: SimpleNamespace(create=create))
    vault = SimpleNamespace(get_account=lambda _id: dict(secrets))
    rt = Runtime(root=None, config=config, vault=vault, store=Mock(), plugins=plugins)
    return rt, created, secrets


def test_session_reuses_provider_between_requests():
    rt, created, _ = make_runtime()
    with rt.session("work") as first:
        pass
    with rt.session("work") as second:
        pass
    assert first is second and len(created) == 1


def test_network_failure_discards_the_connection():
    rt, created, _ = make_runtime()
    with pytest.raises(NetworkError):
        with rt.session("work") as provider:
            raise NetworkError("dropped")
    provider_socket = created[0]
    assert provider_socket._imap is None and provider_socket._selected is None
    with rt.session("work"):
        pass
    assert len(created) == 2


def test_other_errors_keep_the_connection():
    rt, created, _ = make_runtime()
    with pytest.raises(NotFoundError):
        with rt.session("work"):
            raise NotFoundError("no such mailbox")
    with rt.session("work"):
        pass
    assert len(created) == 1 and created[0]._imap is not None


def test_changed_credentials_or_config_build_a_new_provider():
    rt, created, secrets = make_runtime()
    with rt.session("work"):
        pass
    secrets["password"] = "two"
    with rt.session("work"):
        pass
    rt.config.accounts["work"] = AccountConfig(id="work", address="work@example.test")
    with rt.session("work"):
        pass
    assert len(created) == 3
    assert created[0]._imap is None and created[1]._imap is None


def test_idle_connection_is_replaced_without_probing(monkeypatch):
    rt, created, _ = make_runtime()
    clock = [1000.0]
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: clock[0])
    with rt.session("work"):
        pass
    socket = created[0]._imap
    clock[0] += runtime_module.IDLE_RESET + 1
    with rt.session("work"):
        pass
    assert len(created) == 2 and created[0]._imap is None
    socket.shutdown.assert_called_once()
    socket.noop.assert_not_called()
    socket.logout.assert_not_called()


def test_unknown_or_removed_account():
    rt, created, _ = make_runtime()
    with rt.session("work"):
        pass
    rt.drop_session("work")
    assert created[0]._imap is None
    with pytest.raises(NotFoundError):
        with rt.session("missing"):
            pass


def test_connect_probes_at_most_once_per_interval(monkeypatch):
    from mailkit.providers import imap_smtp
    provider = imap_smtp.ImapSmtpProvider(AccountConfig(id="work", address="work@example.test"), {})
    provider._imap = Mock()
    clock = [500.0]
    monkeypatch.setattr(imap_smtp.time, "monotonic", lambda: clock[0])
    provider.connect(); provider.connect(); provider.connect()
    assert provider._imap.noop.call_count == 1
    clock[0] += imap_smtp.CHECK_INTERVAL + 1
    provider.connect()
    assert provider._imap.noop.call_count == 2

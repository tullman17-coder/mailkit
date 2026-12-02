"""Adding accounts from the apps: credential checks, duplicate addresses, unique ids."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mailkit.api.routes import _unique_account_id, dispatch
from mailkit.config import AccountConfig, AppConfig
from mailkit.errors import AuthError, ConflictError, UsageError

BODY = {"address": "tom@gmail.com", "provider": "gmail", "auth": "app_password", "password": "app-pass",
        "discover": False, "imap": {"host": "imap.gmail.com", "port": 993, "tls": True, "starttls": False},
        "smtp": {"host": "smtp.gmail.com", "port": 587, "tls": False, "starttls": True}}


def app_with(provider, existing=("tom@zermobrands.com",)):
    accounts = {a.split("@")[0]: AccountConfig(id=a.split("@")[0], address=a) for a in existing}
    plugin = SimpleNamespace(create=Mock(return_value=provider))
    runtime = SimpleNamespace(config=AppConfig(accounts=accounts),
                              plugins=SimpleNamespace(provider_for=lambda acc: plugin))
    return SimpleNamespace(runtime=runtime), plugin


def test_validate_checks_imap_and_smtp_without_saving():
    provider = Mock()
    provider.list_mailboxes.return_value = ["INBOX", "Sent"]
    app, plugin = app_with(provider)
    result = dispatch(app, "POST", "/v1/accounts/validate", {}, dict(BODY), None)
    assert result["data"] == {"ok": True, "imap": True, "smtp": True, "mailboxes": 2}
    provider.connect.assert_called_once()
    provider.close.assert_called_once()
    provider.check_smtp.assert_called_once()
    assert plugin.create.call_args.kwargs["store"] is None
    assert plugin.create.call_args.args[1] == {"password": "app-pass"}
    assert set(app.runtime.config.accounts) == {"tom"}


def test_validate_reports_rejected_login_and_still_disconnects():
    provider = Mock()
    provider.connect.side_effect = AuthError("IMAP login failed for tom@gmail.com")
    app, _ = app_with(provider)
    with pytest.raises(AuthError):
        dispatch(app, "POST", "/v1/accounts/validate", {}, dict(BODY), None)
    provider.close.assert_called_once()
    provider.check_smtp.assert_not_called()


@pytest.mark.parametrize("change", [{"password": ""}, {"auth": "oauth2"}])
def test_validate_requires_a_password_account(change):
    app, plugin = app_with(Mock())
    with pytest.raises(UsageError):
        dispatch(app, "POST", "/v1/accounts/validate", {}, {**BODY, **change}, None)
    plugin.create.assert_not_called()


def test_an_address_cannot_be_added_twice():
    app, plugin = app_with(Mock(), existing=("Tom@Gmail.com",))
    with pytest.raises(ConflictError):
        dispatch(app, "POST", "/v1/accounts/validate", {}, dict(BODY), None)
    plugin.create.assert_not_called()


def test_account_ids_stay_unique_when_local_parts_match():
    app, _ = app_with(Mock(), existing=("tom@zermobrands.com",))
    acc = AccountConfig(id="tom", address="tom@gmail.com")
    assert _unique_account_id(app, acc) == "tom-gmail"
    app.runtime.config.accounts["tom-gmail"] = AccountConfig(id="tom-gmail", address="x@gmail.com")
    assert _unique_account_id(app, acc) == "tom-gmail-2"
    fresh = AccountConfig(id="sam", address="sam@gmail.com")
    assert _unique_account_id(app, fresh) == "sam"

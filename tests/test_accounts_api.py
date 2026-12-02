from mailkit.api.http import App
from mailkit.api.routes import dispatch
from mailkit.config import AccountConfig, ImapSettings, SmtpSettings, save_config
from mailkit.events import EventBus
from mailkit.runtime import open_runtime
from mailkit.supervisor import Supervisor
from mailkit.webhooks import WebhookDispatcher


def _app(tmp_path):
    runtime = open_runtime(tmp_path)
    runtime.config.accounts["work"] = AccountConfig(
        id="work",
        name="Work",
        address="me@example.com",
        provider="imap",
        auth="password",
        enabled=False,
        imap=ImapSettings(host="imap.example.com", port=993, tls=True),
        smtp=SmtpSettings(host="smtp.example.com", port=587, starttls=True),
    )
    save_config(runtime.config, tmp_path)
    runtime.vault.put_account("work", {"password": "old", "username": "me@example.com"})
    bus = EventBus(runtime.store)
    return App(
        runtime=runtime,
        bus=bus,
        supervisor=Supervisor(runtime, bus),
        webhooks=WebhookDispatcher(runtime.store, runtime.vault),
        token="t",
        started_at="now",
    )


def _data(result):
    if isinstance(result, dict) and "data" in result:
        return result["data"]
    return result


def test_patch_account_updates_name_hosts_and_password(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILKIT_HOME", str(tmp_path))
    app = _app(tmp_path)
    result = dispatch(
        app,
        "PATCH",
        "/v1/accounts/work",
        {},
        {
            "name": "Office",
            "imap": {"host": "imap.office.example", "port": 993},
            "smtp": {"host": "smtp.office.example"},
            "password": "new-secret",
        },
        None,
    )
    data = _data(result)
    assert data["name"] == "Office"
    assert data["imap"]["host"] == "imap.office.example"
    assert data["smtp"]["host"] == "smtp.office.example"
    assert app.runtime.vault.get_account("work")["password"] == "new-secret"
    app.runtime.reload()
    assert app.runtime.config.accounts["work"].name == "Office"


def test_patch_can_disable_account(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILKIT_HOME", str(tmp_path))
    app = _app(tmp_path)
    data = _data(dispatch(app, "PATCH", "/v1/accounts/work", {}, {"enabled": False}, None))
    assert data["enabled"] is False


def test_delete_account_drops_config_and_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILKIT_HOME", str(tmp_path))
    app = _app(tmp_path)
    data = _data(dispatch(app, "DELETE", "/v1/accounts/work", {}, {}, None))
    assert data["removed"] == "work"
    app.runtime.reload()
    assert "work" not in app.runtime.config.accounts
    assert app.runtime.vault.get_account("work") == {}


def test_cli_parses_accounts_edit():
    from mailkit.cli.main import build_parser

    args = build_parser().parse_args(["accounts", "edit", "work", "--name", "Office", "--no-enabled"])
    assert args.acc_cmd == "edit"
    assert args.id == "work"
    assert args.name == "Office"
    assert args.enabled is False

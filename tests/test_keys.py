from mailkit.authz import has_scope, needed_scope, normalize_scopes, resolve_principal
from mailkit.vault import Vault


class FakeApp:
    def __init__(self, token, vault):
        self.token = token
        self.runtime = type("R", (), {"vault": vault})()


def test_create_and_verify_api_key(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILKIT_HOME", str(tmp_path))
    vault = Vault(tmp_path)
    created = vault.create_api_key("grok", ["read"])
    assert created["token"].startswith("mk_")
    assert "hash" not in created
    rec = vault.verify_api_key(created["token"])
    assert rec["name"] == "grok"
    assert rec["scopes"] == ["read"]
    assert vault.verify_api_key("mk_nope") is None
    listed = vault.list_api_keys()
    assert listed[0]["prefix"] == created["prefix"]
    assert "token" not in listed[0]
    assert vault.delete_api_key(created["id"]) is True


def test_daemon_token_is_admin(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILKIT_HOME", str(tmp_path))
    vault = Vault(tmp_path)
    app = FakeApp("daemon-secret-token-32chars-aaaa", vault)
    principal = resolve_principal(app, "daemon-secret-token-32chars-aaaa")
    assert has_scope(principal, "admin")
    assert resolve_principal(app, "wrong") is None


def test_agent_key_cannot_admin(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILKIT_HOME", str(tmp_path))
    vault = Vault(tmp_path)
    created = vault.create_api_key("bot", ["read", "write"])
    app = FakeApp("local-token-local-token-local12", vault)
    principal = resolve_principal(app, created["token"])
    assert has_scope(principal, "read")
    assert has_scope(principal, "write")
    assert not has_scope(principal, "admin")
    assert needed_scope("GET", ["messages"]) == "read"
    assert needed_scope("POST", ["send"]) == "write"
    assert needed_scope("POST", ["accounts"]) == "admin"
    assert needed_scope("POST", ["keys"]) == "admin"


def test_admin_scope_implies_all():
    assert normalize_scopes(["admin"]) == ["read", "write", "admin"]
    assert normalize_scopes([]) == ["read", "write"]

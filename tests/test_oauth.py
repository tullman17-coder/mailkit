from mailkit.config import AccountConfig, OAuthSettings
from mailkit.oauth_flow import authorization_url, pkce_pair, resolve_client_id


def test_pkce_pair_is_s256_shape():
    verifier, challenge = pkce_pair()
    assert len(verifier) > 40
    assert "=" not in challenge
    assert len(challenge) == 43


def test_authorization_url_includes_pkce_and_login_hint():
    acc = AccountConfig(
        id="me",
        address="me@gmail.com",
        provider="gmail",
        oauth=OAuthSettings(
            client_id="desktop.apps.googleusercontent.com",
            auth_url="https://accounts.google.com/o/oauth2/v2/auth",
            scopes=["https://mail.google.com/"],
        ),
    )
    url = authorization_url(
        acc,
        "http://127.0.0.1:8766/oauth/callback",
        "state-1",
        code_challenge="abc",
        login_hint="me@gmail.com",
    )
    assert "code_challenge=abc" in url
    assert "code_challenge_method=S256" in url
    assert "login_hint=me%40gmail.com" in url
    assert "access_type=offline" in url


def test_resolve_client_id_prefers_account_then_env(monkeypatch):
    acc = AccountConfig(id="me", address="me@gmail.com", provider="gmail")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "from-env")
    assert resolve_client_id(acc, {}) == "from-env"
    acc.oauth.client_id = "from-account"
    assert resolve_client_id(acc, {}) == "from-account"
    assert resolve_client_id(acc, {"client_id": "from-secrets"}) == "from-account"


def test_resolve_client_id_from_vault():
    class Vault:
        def get_oauth_client(self, provider):
            return {"client_id": f"vault-{provider}"}

    acc = AccountConfig(id="me", address="me@gmail.com", provider="gmail")
    assert resolve_client_id(acc, {}, vault=Vault()) == "vault-gmail"


def test_add_account_oauth_starts_session(tmp_path, monkeypatch):
    from mailkit.api.http import App
    from mailkit.api.routes import _add_account
    from mailkit.config import AppConfig, save_config
    from mailkit.oauth_flow import OAuthSession
    from mailkit.runtime import open_runtime

    save_config(AppConfig(), tmp_path)
    runtime = open_runtime(tmp_path)
    started = []

    def fake_start(account, secrets, *, open_browser=True, port=8766):
        session = OAuthSession(account=account, secrets=secrets, open_browser=False)
        session.status = "pending"
        session.authorize_url = "https://example.test/auth"
        session.wait = lambda timeout=300: (_ for _ in ()).throw(RuntimeError("not in this test"))
        started.append(account.address)
        return session

    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "123456789-mailkit-test.apps.googleusercontent.com")
    monkeypatch.setattr("mailkit.oauth_flow.start_oauth_session", fake_start)

    class Super:
        def start_account(self, account_id):
            raise AssertionError("must wait for oauth tokens")

    app = App(
        runtime=runtime,
        bus=None,
        supervisor=Super(),
        webhooks=None,
        token="t",
        started_at="now",
    )
    result = _add_account(app, {"address": "me@gmail.com", "auth": "oauth2", "open_browser": False})
    data = result["data"]
    assert started == ["me@gmail.com"]
    assert data["oauth_flow"]["authorize_url"] == "https://example.test/auth"
    assert data["id"] in runtime.config.accounts


def test_add_account_oauth_without_client_id_asks_once(tmp_path, monkeypatch):
    from mailkit.api.http import App
    from mailkit.api.routes import _add_account
    from mailkit.config import AppConfig, save_config
    from mailkit.errors import UsageError
    from mailkit.runtime import open_runtime

    for key in (
        "GOOGLE_OAUTH_CLIENT_ID",
        "MAILKIT_GMAIL_CLIENT_ID",
        "MAILKIT_OAUTH_CLIENT_ID",
        "MICROSOFT_OAUTH_CLIENT_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    save_config(AppConfig(), tmp_path)
    runtime = open_runtime(tmp_path)
    app = App(runtime=runtime, bus=None, supervisor=None, webhooks=None, token="t", started_at="now")
    try:
        _add_account(app, {"address": "me@gmail.com", "auth": "oauth2"})
        raise AssertionError("expected UsageError")
    except UsageError as exc:
        assert exc.details.get("need") == "client_id"

"""Synthetic fixtures only: no real unsubscribe/DNS/network requests."""

import importlib.util

import pytest


def unsubscribe():
    assert importlib.util.find_spec("mailkit.unsubscribe") is not None, "unsubscribe implementation missing"
    from mailkit import unsubscribe as module
    return module


def test_one_click_preview_is_header_only_stable_and_owner_approved():
    module = unsubscribe()
    message = parsed("List-Unsubscribe: <https://lists.example.org/u?id=1>\r\n"
                     "List-Unsubscribe-Post: List-Unsubscribe=One-Click")
    plan = module.preview(message)
    assert plan["method"] == "https_one_click"
    assert plan["target"] == "https://lists.example.org/u?id=1"
    assert plan["requires_owner_approval"] is True
    assert "not authenticated" in " ".join(plan["warnings"]).lower()
    assert len(plan["confirmation_token"]) == 64
    assert module.preview(dict(message, body_html="<a href='https://evil.example/u'>unsubscribe</a>")) == plan
    assert module.preview(message) == plan
    for key, value in (("id", "other"), ("account_id", "other"),
                       ("list_unsubscribe", "<https://lists.example.org/u?id=2>"),
                       ("list_unsubscribe_post", " List-Unsubscribe=One-Click")):
        assert module.preview(dict(message, **{key: value}))["confirmation_token"] != plan["confirmation_token"]

from mailkit.parser import parse_rfc822


def message_for(url, post="List-Unsubscribe=One-Click"):
    return dict(id="synthetic-message", account_id="work", list_unsubscribe=f"<{url}>",
                list_unsubscribe_post=post)


@pytest.mark.parametrize("url", [
    "http://lists.example.org/u", "javascript:alert(1)",
    "https://user:pass@lists.example.org/u", "https://lists.example.org/u#fragment",
    "https://lists.example.org/u#", "https://lists.example.org:444/u",
    "https://127.0.0.1/u", "https://[::1]/u", "https://[::ffff:127.0.0.1]/u",
    "https://169.254.169.254/u", "https://192.0.2.1/u", "https://224.0.0.1/u",
    "https://localhost/u", "https://localhost./u", "https://lists.example.org/u%0d%0aX:test",
    "https://lists.example.org\\@127.0.0.1/u", "https://lists.example.org/a b",
    "https://lists.example.org/u\tbad", "https://lists.example.org/%zz",
])
def test_preview_refuses_unsafe_urls(url):
    assert unsubscribe().preview(message_for(url))["method"] == "unavailable"


@pytest.mark.parametrize("header,post", [
    ("", ""), ("<https://lists.example.org/u>, <https://other.example.org/u>", "List-Unsubscribe=One-Click"),
    ("https://lists.example.org/u", "List-Unsubscribe=One-Click"),
    ("<https://lists.example.org/u>,junk", "List-Unsubscribe=One-Click"),
    ("<https://lists.example.org/u>\r\nX-Evil: injected", "List-Unsubscribe=One-Click"),
    ("<https://lists.example.org/u>", "List-Unsubscribe=One-Click, garbage"),
])
def test_ambiguous_or_malformed_headers_fail_closed(header, post):
    assert unsubscribe().preview(dict(id="m", account_id="a", list_unsubscribe=header,
                                     list_unsubscribe_post=post))["method"] == "unavailable"


def test_duplicate_headers_and_body_links_are_unavailable():
    module = unsubscribe()
    for header in ("List-Unsubscribe", "List-Unsubscribe-Post"):
        message = parsed("List-Unsubscribe: <https://lists.example.org/u>\r\n"
                         "List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n"
                         f"{header}: <https://other.example.org/u>")
        assert module.preview(message)["method"] == "unavailable"
    assert module.preview(dict(id="m", account_id="a", body_text="unsubscribe https://lists.example.org/u"))["method"] == "unavailable"


def test_folded_headers_work_without_losing_exact_token_binding():
    module = unsubscribe()
    folded = message_for("https://lists.example.org/u")
    folded["list_unsubscribe"] = "\r\n\t<https://lists.example.org/u>"
    plan = module.preview(folded)
    assert plan["method"] == "https_one_click"
    assert plan["target"] == "https://lists.example.org/u"
    assert plan["confirmation_token"] != module.preview(message_for(plan["target"]))["confirmation_token"]
    assert module.preview(message_for(plan["target"], post=""))["method"] == "manual"


def test_mailto_preview_decodes_rfc_query_without_sending():
    module = unsubscribe()
    plan = module.preview(message_for(
        "mailto:leave%2Btag%40example.org,other@example.org?subject=Please%20remove%20caf%C3%A9%2Blist&body=Stop%0D%0AThank%20you+literal", post=""))
    assert plan["method"] == "mailto"
    assert plan["to"] == ["leave+tag@example.org", "other@example.org"]
    assert plan["subject"] == "Please remove café+list"
    assert plan["body"] == "Stop\r\nThank you+literal"
    assert plan["requires_owner_approval"] is True
    assert module.preview(message_for("mailto:leave@example.org", post=""))["subject"] == ""


def test_one_click_preferred_over_mailto_but_mailto_over_manual():
    message = message_for("https://lists.example.org/u")
    message["list_unsubscribe"] += ",\r\n\t<mailto:leave@example.org?subject=remove>"
    assert unsubscribe().preview(message)["method"] == "https_one_click"
    assert unsubscribe().preview(dict(message, list_unsubscribe_post=""))["method"] == "mailto"


@pytest.mark.parametrize("url", [
    "mailto:leave@example.org?cc=other@example.org", "mailto:leave@example.org?bcc=other@example.org",
    "mailto:leave@example.org?to=other@example.org", "mailto:leave@example.org?subject=x&Subject=y",
    "mailto:leave@example.org?body=x&body=y", "mailto:leave@example.org?subject=x%0D%0ABcc:evil@example.org",
    "mailto:leave@example.org%0D%0ABcc:evil@example.org", "mailto:leave@example.org?subject=x%00",
    "mailto:leave@example.org?body=x%00", "mailto:leave@example.org?subject=%ff",
    "mailto:leave@example.org?subject=x&bad", "mailto://leave@example.org",
    "mailto:Name%20%3Cleave@example.org%3E", "mailto:leave@example.org#fragment",
    "mailto:leave@example.org,", "mailto:leave@example.org?subject=%zz",
])
def test_mailto_injection_and_ambiguity_refused(url):
    assert unsubscribe().preview(message_for(url, post=""))["method"] == "unavailable"


def test_execute_posts_exactly_once_to_pinned_ip_with_tls_hostname(monkeypatch):
    module = unsubscribe()
    assert hasattr(module, "execute"), "one-click executor missing"
    calls, sock, context = fake_transport(monkeypatch, module)
    plan = module.preview(message_for("https://lists.example.org/u?token=synthetic"))
    result = module.execute(plan)
    assert result == {"ok": True, "status": "request_accepted", "http_status": 204,
                      "subscription_removed": False}
    assert calls == [("resolve", "lists.example.org"), ("socket", module.socket.AF_INET, module.socket.SOCK_STREAM),
                     ("connect", ("93.184.216.34", 443)), ("tls", "lists.example.org", False),
                     ("handshake",), ("send",)]
    assert context.check_hostname is True
    assert context.verify_mode == module.ssl.CERT_REQUIRED
    assert sock.sent == (
        b"POST /u?token=synthetic HTTP/1.1\r\nHost: lists.example.org\r\n"
        b"Content-Type: application/x-www-form-urlencoded\r\nContent-Length: 26\r\n"
        b"Connection: close\r\n\r\nList-Unsubscribe=One-Click")
    assert sock.closed
    assert sock.response == b"X-Remaining: headers\r\n\r\nbody-not-read"
    assert all(0 < timeout <= module.IO_TIMEOUT for timeout in sock.timeouts)


def fake_transport(monkeypatch, module, response=b"HTTP/1.1 204 No Content\r\nX-Remaining: headers\r\n\r\nbody-not-read"):
    calls = []

    class Socket:
        def __init__(self):
            self.timeouts, self.sent, self.closed = [], b"", False
            self.response = response

        def settimeout(self, timeout):
            self.timeouts.append(timeout)

        def connect(self, destination):
            calls.append(("connect", destination))

        def do_handshake(self):
            calls.append(("handshake",))

        def sendall(self, data):
            calls.append(("send",))
            self.sent += data

        def recv(self, size):
            assert size == 1
            chunk, self.response = self.response[:size], self.response[size:]
            return chunk

        def close(self):
            self.closed = True

    class Context:
        check_hostname = True
        verify_mode = module.ssl.CERT_REQUIRED

        def wrap_socket(self, raw, *, server_hostname, do_handshake_on_connect):
            assert raw is sock
            calls.append(("tls", server_hostname, do_handshake_on_connect))
            return sock

    sock, context = Socket(), Context()

    def resolve(host, deadline):
        calls.append(("resolve", host))
        return ["93.184.216.34"]

    def make_socket(family, kind):
        calls.append(("socket", family, kind))
        return sock

    monkeypatch.setattr(module, "_resolve", resolve)
    monkeypatch.setattr(module.socket, "socket", make_socket)
    monkeypatch.setattr(module.ssl, "create_default_context", lambda: context)
    # No standard library convenience client may silently resolve, redirect or proxy.
    monkeypatch.setattr(module.socket, "getaddrinfo", lambda *a, **kw: pytest.fail("unexpected DNS re-resolution"))
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    return calls, sock, context


def test_dns_is_killable_bounded_subprocess_not_a_thread(monkeypatch):
    module = unsubscribe()
    assert hasattr(module, "_resolve"), "bounded resolver missing"
    import json
    from types import SimpleNamespace
    calls = []

    def run(command, **options):
        calls.append((command, options))
        return SimpleNamespace(stdout=json.dumps(["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]).encode())

    monkeypatch.setattr(module.subprocess, "run", run)
    result = module._resolve("lists.example.org", module.time.monotonic() + 10)
    assert len(result) == 2
    command, options = calls[0]
    assert command[:3] == [module.sys.executable, "-I", "-c"]
    assert command[-1] == "lists.example.org"
    assert "getaddrinfo" in command[3]
    assert 0 < options["timeout"] <= module.DNS_TIMEOUT
    assert options["check"] is True
    assert options["stdin"] == module.subprocess.DEVNULL
    assert options["stderr"] == module.subprocess.DEVNULL
    assert options.get("shell", False) is False
    assert module._resolve("93.184.216.34", module.time.monotonic() + 10) == ["93.184.216.34"]
    assert len(calls) == 1


@pytest.mark.parametrize("addresses", [
    ["127.0.0.1"], ["93.184.216.34", "10.0.0.1"], ["93.184.216.34", "169.254.169.254"],
    ["93.184.216.34", "::ffff:127.0.0.1"], ["93.184.216.34", "224.0.0.1"],
    ["93.184.216.34", "192.0.2.1"], ["::1"], ["fe80::1"], ["fc00::1"], [],
    ["93.184.216.34", "2002:7f00:1::"], ["93.184.216.34", "3fff::1"],
    ["93.184.216.34", "192.88.99.1"], ["93.184.216.34", "192.0.0.8"],
])
def test_all_dns_answers_must_be_global_before_any_connect(monkeypatch, addresses):
    module = unsubscribe()
    calls, sock, context = fake_transport(monkeypatch, module)
    monkeypatch.setattr(module, "_resolve", lambda *args: addresses)
    result = module.execute(module.preview(message_for("https://lists.example.org/u")))
    assert result["status"] == "refused"
    assert calls == []
    assert not sock.sent


@pytest.mark.parametrize("response,status,accepted", [
    (b"HTTP/1.1 200 OK\r\n", 200, True),
    (b"HTTP/1.1 202 Accepted\r\n", 202, True),
    (b"HTTP/1.1 302 Found\r\nLocation: https://127.0.0.1/u\r\n", 302, False),
    (b"HTTP/1.1 307 Temporary Redirect\r\n", 307, False),
    (b"HTTP/1.1 400 Bad Request\r\n", 400, False),
    (b"HTTP/1.1 429 Slow Down\r\n", 429, False),
    (b"HTTP/1.1 500 Error\r\n", 500, False),
])
def test_status_reporting_never_redirects_or_retries(monkeypatch, response, status, accepted):
    module = unsubscribe()
    calls, sock, context = fake_transport(monkeypatch, module, response)
    result = module.execute(module.preview(message_for("https://lists.example.org/u")))
    assert result["http_status"] == status
    assert result["ok"] is accepted
    assert result["subscription_removed"] is False
    assert calls.count(("send",)) == 1
    assert sum(call[0] == "resolve" for call in calls) == 1
    assert sock.closed


@pytest.mark.parametrize("phase,unknown", [("connect", False), ("do_handshake", False),
                                           ("sendall", True), ("recv", True)])
def test_errors_close_socket_without_retry(monkeypatch, phase, unknown):
    module = unsubscribe()
    calls, sock, context = fake_transport(monkeypatch, module)
    failures = []

    def fail(*args):
        failures.append(phase)
        raise module.ssl.SSLError("synthetic failure")

    monkeypatch.setattr(sock, phase, fail)
    result = module.execute(module.preview(message_for("https://lists.example.org/u")))
    assert result["ok"] is False
    assert result["status"] == ("outcome_unknown" if unknown else "refused")
    assert failures == [phase]
    assert sock.closed


@pytest.mark.parametrize("response", [b"", b"not HTTP\r\n", b"HTTP/1.1 20 OK\r\n", b"A" * 4097])
def test_malformed_status_line_has_unknown_outcome(monkeypatch, response):
    module = unsubscribe()
    calls, sock, context = fake_transport(monkeypatch, module, response)
    result = module.execute(module.preview(message_for("https://lists.example.org/u")))
    assert result["status"] == "outcome_unknown"
    assert sock.closed
    assert calls.count(("send",)) == 1


def test_trickling_status_cannot_extend_read_deadline(monkeypatch):
    module = unsubscribe()
    calls, sock, context = fake_transport(monkeypatch, module, b"HTTP/1.1 204 No Content\r\n")
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    recv = sock.recv

    def slow_recv(size):
        now[0] += 1
        return recv(size)

    monkeypatch.setattr(sock, "recv", slow_recv)
    result = module.execute(module.preview(message_for("https://lists.example.org/u")))
    assert result["status"] == "outcome_unknown"
    assert now[0] <= 100 + module.IO_TIMEOUT
    assert sock.closed


def test_manual_and_mailto_plans_cannot_execute(monkeypatch):
    module = unsubscribe()
    calls, sock, context = fake_transport(monkeypatch, module)
    for method in ("manual", "mailto", "unavailable", "other"):
        assert module.execute(dict(method=method, target="https://lists.example.org/u"))["status"] == "refused"
    assert calls == []


def test_executor_revalidates_target_and_tls_settings(monkeypatch):
    module = unsubscribe()
    calls, sock, context = fake_transport(monkeypatch, module)
    assert module.execute(dict(method="https_one_click", target="https://127.0.0.1/u"))["status"] == "refused"
    assert calls == []
    context.check_hostname = False
    assert module.execute(dict(method="https_one_click", target="https://lists.example.org/u"))["status"] == "refused"
    assert not any(call[0] == "connect" for call in calls)


def test_ipv6_public_pinning_keeps_hostname_for_tls(monkeypatch):
    module = unsubscribe()
    calls, sock, context = fake_transport(monkeypatch, module)
    address = "2606:2800:220:1:248:1893:25c8:1946"
    monkeypatch.setattr(module, "_resolve", lambda *args: [address])
    result = module.execute(module.preview(message_for("https://lists.example.org/u")))
    assert result["ok"] is True
    assert ("socket", module.socket.AF_INET6, module.socket.SOCK_STREAM) in calls
    assert ("connect", (address, 443)) in calls
    assert ("tls", "lists.example.org", False) in calls


def test_dns_timeout_kills_and_reaps_actual_inert_child(monkeypatch):
    module = unsubscribe()
    original_run, original_popen = module.subprocess.run, module.subprocess.Popen
    children = []

    def popen(*args, **kwargs):
        child = original_popen(*args, **kwargs)
        children.append(child)
        return child

    def run(command, **options):
        return original_run([module.sys.executable, "-I", "-c", "import time;time.sleep(60)"], **options)

    monkeypatch.setattr(module.subprocess, "Popen", popen)
    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module, "DNS_TIMEOUT", 0.05)
    start = module.time.monotonic()
    with pytest.raises(module.subprocess.TimeoutExpired):
        module._resolve("synthetic.example.org", start + 1)
    assert module.time.monotonic() - start < 1
    assert len(children) == 1
    assert children[0].returncode is not None
    assert children[0].stdout.closed


@pytest.mark.parametrize("url", [
    "https://[2002:7f00:1::]/u", "https://[3fff::1]/u",
    "https://192.0.0.8/u", "https://192.88.99.1/u", "https://lists.example.org:/u",
    "mailto:leave@example..org", "mailto:leave@-example.org", "mailto:leave@example-.org",
    "mailto:leave@example.org?subject=x%C2%85Bcc:evil@example.org",
    "mailto:leave@example.org?subject=x%E2%80%A8Bcc:evil@example.org",
])
def test_ambiguous_port_legacy_ip_classification_and_mailto_domains_fail_closed(url):
    assert unsubscribe().preview(message_for(url))["method"] == "unavailable"


@pytest.mark.parametrize("url", [
    "https://[2606:2800:220:1:248:1893:25c8:1946]suffix/u",
    "https://[2606:2800:220:1:248:1893:25c8:1946]:/u",
])
def test_malformed_ipv6_authorities_are_not_repaired(url):
    assert unsubscribe().preview(message_for(url))["method"] == "unavailable"


def test_frozen_resolver_refuses_without_respawning_app(monkeypatch):
    module = unsubscribe()
    monkeypatch.setattr(module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **kw: pytest.fail("must not relaunch frozen app"))
    with pytest.raises(ValueError, match="frozen"):
        module._resolve("lists.example.org", module.time.monotonic() + 10)


def test_dns_helper_actual_code_with_inert_answers(monkeypatch):
    module = unsubscribe()
    import json
    # Execute the actual fixed helper, but replace getaddrinfo before its code runs.
    script = "import socket; socket.getaddrinfo=lambda *a,**kw: [(2,1,6,'',('93.184.216.34',443))]\n" + module._DNS_SCRIPT
    result = module.subprocess.run([module.sys.executable, "-I", "-c", script, "synthetic.example.org"],
                                   check=True, capture_output=True, timeout=2)
    assert json.loads(result.stdout) == ["93.184.216.34"]


def parsed(headers):
    return parse_rfc822(
        ("From: sender@example.org\r\nMessage-ID: <synthetic@example.org>\r\n"
         + headers + "\r\n\r\nbody").encode(),
        account_id="work", provider_id="imap", mailbox="INBOX", uid=9,
    ).to_dict()


def test_parser_preserves_exact_headers_and_marks_duplicates():
    message = parsed("List-Unsubscribe: <https://lists.example.org/u?id=1>,\r\n"
                     "\t<mailto:leave@example.org>\r\n"
                     "List-Unsubscribe-Post: List-Unsubscribe=One-Click")
    assert message.get("list_unsubscribe") == (
        "<https://lists.example.org/u?id=1>,\r\n\t<mailto:leave@example.org>")
    assert message["list_unsubscribe_post"] == "List-Unsubscribe=One-Click"
    assert message["list_unsubscribe_ambiguous"] is False
    for header in ("List-Unsubscribe", "List-Unsubscribe-Post"):
        duplicate = parsed(f"{header}: same\r\n{header}: same")
        assert duplicate["list_unsubscribe_ambiguous"] is True
        key = header.lower().replace("-", "_")
        assert duplicate[key] == "same\n same"

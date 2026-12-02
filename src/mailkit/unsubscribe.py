"""Header-only unsubscribe plans. Callers must obtain explicit owner approval.

A confirmation token binds a cached message/plan; it is NOT authentication.
The service must rederive the plan from the original account-bound message.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import ssl
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit


DNS_TIMEOUT = 3.0
IO_TIMEOUT = 5.0
OVERALL_TIMEOUT = 15.0
_DOMAIN_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
# Keep Python 3.11's older IANA classification conservative too.
_SPECIAL_V4 = tuple(ipaddress.ip_network(value) for value in ("192.0.0.0/24", "192.88.99.0/24"))
_SPECIAL_V6 = tuple(ipaddress.ip_network(value) for value in ("2001::/23", "2002::/16", "3fff::/20"))
_GLOBAL_V6 = ipaddress.ip_network("2000::/3")
_DNS_SCRIPT = """import json,socket,sys
answers = socket.getaddrinfo(sys.argv[1], 443, type=socket.SOCK_STREAM)
if not answers or len(answers) > 64:
    raise ValueError('Invalid DNS answer count')
print(json.dumps([answer[4][0] for answer in answers]))
"""


def _remaining(deadline: float, maximum: float = IO_TIMEOUT) -> float:
    remaining = min(maximum, deadline - time.monotonic())
    if remaining <= 0:
        raise TimeoutError("Unsubscribe deadline exceeded")
    return remaining


def _resolve(host: str, deadline: float) -> list[str]:
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    # A frozen app executable is not a Python interpreter: refuse instead of respawning it.
    if getattr(sys, "frozen", False):
        raise ValueError("Bounded DNS resolver unavailable in frozen builds")
    result = subprocess.run(
        [sys.executable, "-I", "-c", _DNS_SCRIPT, host], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
        timeout=_remaining(deadline, DNS_TIMEOUT),
    )
    addresses = json.loads(result.stdout)
    if not isinstance(addresses, list) or not 0 < len(addresses) <= 64:
        raise ValueError("Invalid DNS answer count")
    return addresses


def _public_ip(value: str):
    address = ipaddress.ip_address(value)
    checked = getattr(address, "ipv4_mapped", None) or address
    if (not checked.is_global or checked.is_multicast or checked.is_reserved
            or checked.is_unspecified or checked.is_loopback or checked.is_link_local
            or (checked.version == 4 and any(checked in net for net in _SPECIAL_V4))
            or (checked.version == 6 and (checked not in _GLOBAL_V6
                                         or any(checked in net for net in _SPECIAL_V6)))):
        raise ValueError("Destination is not a global unicast address")
    return address


def _https_parts(target: str):
    if (not isinstance(target, str) or not target or len(target) > 8192
            or not target.isascii() or re.search(r"[\x00-\x20\x7f\\\\#]", target)
            or re.search(r"%(?![0-9a-fA-F]{2})", target)
            or re.search(r"[\x00-\x1f\x7f]", unquote(target))):
        raise ValueError("Unsafe HTTPS URL")
    parts = urlsplit(target)
    if (parts.scheme.lower() != "https" or not parts.hostname or "@" in parts.netloc
            or parts.port not in (None, 443) or "%" in parts.netloc or parts.netloc.endswith(":")):
        raise ValueError("Only credential-free HTTPS on port 443 is supported")
    host = parts.hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if (len(host) > 253 or "." not in host or host.endswith(".")
                or re.fullmatch(r"[0-9.]+", host)
                or any(not re.fullmatch(_DOMAIN_LABEL, label) for label in host.split("."))):
            raise ValueError("Invalid public hostname")
    else:
        _public_ip(host)
    return parts


def _unfold(value: str) -> str:
    if not isinstance(value, str) or len(value) > 16384:
        raise ValueError("Invalid unsubscribe header")
    value = re.sub(r"\r?\n[ \t]+", " ", value)
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f]", value):
        raise ValueError("Invalid unsubscribe header controls")
    return value.strip()


def _mailto(target: str) -> dict:
    if (len(target) > 8192 or not target.isascii() or "#" in target
            or re.search(r"[\x00-\x20\x7f]", target)
            or re.search(r"%(?![0-9a-fA-F]{2})", target)):
        raise ValueError("Invalid mailto URL")
    parts = urlsplit(target)
    if parts.scheme.lower() != "mailto" or parts.netloc:
        raise ValueError("Invalid mailto URL")
    recipients = unquote(parts.path, errors="strict").split(",")
    # Deliberately support plain ASCII addr-spec only, not display names or RFC comments.
    for recipient in recipients:
        if not re.fullmatch(r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
                            r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", recipient):
            raise ValueError("Invalid mailto recipient")
        domain = recipient.rsplit("@", 1)[1]
        if len(domain) > 253 or any(not re.fullmatch(_DOMAIN_LABEL, label) for label in domain.split(".")):
            raise ValueError("Invalid mailto domain")
    fields = {}
    for pair in parts.query.split("&") if parts.query else []:
        if "=" not in pair:
            raise ValueError("Invalid mailto query")
        name, value = (unquote(item, errors="strict") for item in pair.split("=", 1))
        name = name.lower()
        if name not in ("subject", "body") or name in fields:
            raise ValueError("Unsupported or duplicate mailto field")
        forbidden = r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]" if name == "body" else r"[\x00-\x1f\x7f]"
        if re.search(forbidden, value) or (name == "subject" and re.search(r"[\x85\u2028\u2029]", value)):
            raise ValueError("Invalid mailto field controls")
        fields[name] = value
    return {"method": "mailto", "target": target, "to": recipients,
            "subject": fields.get("subject", ""), "body": fields.get("body", "")}


def preview(message: dict) -> dict:
    """Build a side-effect-free plan, never search email bodies for links."""
    plan = {
        "method": "unavailable",
        "requires_owner_approval": True,
        "warnings": ["Unsubscribe headers are not authenticated; explicit owner approval is required."],
    }
    try:
        if message.get("list_unsubscribe_ambiguous"):
            raise ValueError("Duplicate unsubscribe headers")
        header = _unfold(message.get("list_unsubscribe", ""))
        post = _unfold(message.get("list_unsubscribe_post", ""))
        if post and post != "List-Unsubscribe=One-Click":
            raise ValueError("Unsupported or ambiguous List-Unsubscribe-Post")
        if not re.fullmatch(r"<[^<>]+>(?:[ \t]*,[ \t]*<[^<>]+>)*", header):
            raise ValueError("Missing or malformed List-Unsubscribe")
        targets = re.findall(r"<([^<>]+)>", header)
        choices = {}
        for target in targets:
            scheme = urlsplit(target).scheme.lower()
            if scheme in choices:
                raise ValueError("Ambiguous unsubscribe targets")
            if scheme == "https":
                _https_parts(target)
                choices[scheme] = {"method": "https_one_click" if post else "manual", "target": target}
            elif scheme == "mailto":
                choices[scheme] = _mailto(target)
            else:
                raise ValueError("Unsupported unsubscribe scheme")
        selected = "https" if post and "https" in choices else "mailto" if "mailto" in choices else "https"
        plan.update(choices[selected])
    except (ValueError, TypeError) as exc:
        plan["reason"] = str(exc)
    binding = {key: message.get(key, "") for key in (
        "id", "account_id", "list_unsubscribe", "list_unsubscribe_post", "list_unsubscribe_ambiguous")}
    binding["plan"] = plan
    plan["confirmation_token"] = hashlib.sha256(
        json.dumps(binding, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()
    return plan


def execute(plan: dict) -> dict:
    """One HTTPS POST only; caller must verify cached token and owner approval.

    Mailto is a draft-only operation owned by the caller, never SMTP here.
    A timeout after starting the POST has an unknown outcome: do not auto-retry.
    """
    deadline = time.monotonic() + OVERALL_TIMEOUT
    raw = tls = None
    sent = False
    try:
        if plan.get("method") != "https_one_click":
            raise ValueError("Only HTTPS one-click plans can execute")
        parts = _https_parts(plan.get("target"))
        addresses = _resolve(parts.hostname, deadline)
        if not addresses:
            raise ValueError("No DNS addresses")
        # Validate EVERY answer before opening a socket; never resolve again at connect.
        validated = [_public_ip(address) for address in addresses]
        address = validated[0]
        context = ssl.create_default_context()
        if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("TLS hostname and certificate verification required")
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        raw = socket.socket(family, socket.SOCK_STREAM)
        raw.settimeout(_remaining(deadline))
        raw.connect((str(address), 443))
        tls = context.wrap_socket(raw, server_hostname=parts.hostname, do_handshake_on_connect=False)
        tls.settimeout(_remaining(deadline))
        tls.do_handshake()
        path = parts.path or "/"
        if "?" in plan["target"]:
            path += "?" + parts.query
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        body = b"List-Unsubscribe=One-Click"
        request = (f"POST {path} HTTP/1.1\r\nHost: {host}\r\n"
                   "Content-Type: application/x-www-form-urlencoded\r\n"
                   f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode("ascii") + body
        tls.settimeout(_remaining(deadline))
        sent = True  # sendall can fail after a partial write.
        tls.sendall(request)
        # Read only a bounded status line, not response headers/body or redirect targets.
        read_deadline = min(deadline, time.monotonic() + IO_TIMEOUT)
        line = bytearray()
        while not line.endswith(b"\r\n"):
            if len(line) >= 4096:
                raise ValueError("Oversized HTTP status line")
            tls.settimeout(_remaining(read_deadline))
            chunk = tls.recv(1)
            if not chunk:
                raise ValueError("Missing HTTP status line")
            line.extend(chunk)
        match = re.fullmatch(rb"HTTP/1\.[01] ([0-9]{3})(?: [^\r\n]*)?\r\n", line)
        if not match:
            raise ValueError("Invalid HTTP status line")
        status = int(match[1])
        accepted = 200 <= status < 300
        return {"ok": accepted, "status": "request_accepted" if accepted else "request_rejected",
                "http_status": status, "subscription_removed": False}
    except (ValueError, TypeError, OSError, subprocess.SubprocessError):
        return {"ok": False, "status": "outcome_unknown" if sent else "refused",
                "error": "Unsubscribe request failed; no automatic retry was attempted.",
                "subscription_removed": False}
    finally:
        if tls is not None:
            tls.close()
        if raw is not None:
            raw.close()

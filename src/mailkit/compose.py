"""Build RFC 5322 messages for send and reply."""

from __future__ import annotations

from email.message import EmailMessage
from email.headerregistry import Address
from email.utils import formatdate, make_msgid, getaddresses
from typing import Iterable

from mailkit.errors import UsageError


def recipients(value) -> list[str]:
    """Normalize header-style recipients before they reach SMTP or IMAP."""
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, (list, tuple)):
        raise UsageError("Recipients must be an address or list of addresses")
    result = []
    for item in values:
        if not isinstance(item, str) or not item.strip() or any(ord(c) < 32 or ord(c) == 127 for c in item):
            raise UsageError("Invalid recipient address")
        try:
            parsed = getaddresses([item])
            if not parsed:
                raise ValueError("empty recipient")
            for _, addr in parsed:
                address = Address(addr_spec=addr)
                if not address.username or not address.domain:
                    raise ValueError("recipient needs local part and domain")
                result.append(address.addr_spec)
        except (ValueError, IndexError) as exc:
            raise UsageError("Invalid recipient address") from exc
    return list(dict.fromkeys(result))


def build_message(
    *,
    from_addr: str,
    to: Iterable[str],
    subject: str,
    body: str,
    html: str | None = None,
    cc: Iterable[str] | None = None,
    bcc: Iterable[str] | None = None,
    in_reply_to: str | None = None,
    references: Iterable[str] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    # Bcc belongs only in the SMTP envelope, never in the transmitted headers.
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    if in_reply_to:
        msg["In-Reply-To"] = _bracket(in_reply_to)
    if references:
        msg["References"] = " ".join(_bracket(r) for r in references)
    if extra_headers:
        for k, v in extra_headers.items():
            msg[k] = v
    if html:
        msg.set_content(body or "")
        msg.add_alternative(html, subtype="html")
    else:
        msg.set_content(body or "")
    return msg


def reply_subject(subject: str) -> str:
    s = subject or ""
    if s.lower().startswith("re:"):
        return s
    return f"Re: {s}"


def _bracket(value: str) -> str:
    value = value.strip()
    if value.startswith("<"):
        return value
    return f"<{value}>"

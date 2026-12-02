from pathlib import Path

from mailkit.parser import parse_flags, parse_rfc822

FIXTURE = Path(__file__).parent / "fixtures" / "sample.eml"


def test_parse_sample_eml():
    raw = FIXTURE.read_bytes()
    msg = parse_rfc822(
        raw,
        account_id="work",
        provider_id="imap",
        mailbox="INBOX",
        uid=17,
        uidvalidity=99,
        flags=["Seen", "Flagged"],
    )
    assert msg.account_id == "work"
    assert msg.mailbox == "INBOX"
    assert msg.uid == 17
    assert "Invoice INV-1042" in msg.subject
    assert msg.from_[0].address == "billing@vendor.example"
    assert msg.to[0].address == "ops@example.com"
    assert msg.flagged is True
    assert msg.unread is False
    assert msg.has_attachments is True
    assert "application/pdf" in msg.attachment_types
    assert msg.attachments[0].filename == "invoice-1042.pdf"
    assert "invoice" in (msg.body_text or "")
    assert msg.thread_id.startswith("thr_")
    assert msg.id.startswith("msg_")


def test_parse_html_only_message():
    raw = (
        b"From: a@b.com\r\nTo: c@d.com\r\nSubject: Hello\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<html><body><h1>Hi</h1><p>Invoice</p></body></html>\r\n"
    )
    msg = parse_rfc822(raw, account_id="work", provider_id="imap", mailbox="INBOX", uid=2)
    assert msg.body_html and "<h1>Hi</h1>" in msg.body_html
    assert "Invoice" in msg.snippet


def test_parse_flags_from_imap_meta():
    flags = parse_flags(b"1 (UID 17 FLAGS (\\Seen \\Flagged) RFC822.SIZE 120)")
    assert "Seen" in flags or "seen" in [f.lower() for f in flags]
    assert any(f.lower() == "flagged" for f in flags)

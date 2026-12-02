"""Provider discovery from well-known maps, SRV/MX records, and common hosts."""

from __future__ import annotations

import socket
import subprocess
from dataclasses import dataclass, field
from email.utils import parseaddr
from typing import Callable

from mailkit.errors import ConfigError

ResolveFn = Callable[[str], list[tuple[int, int, int, str]]]
MxFn = Callable[[str], list[tuple[int, str]]]


@dataclass
class Discovered:
    provider_id: str
    auth_hint: str
    imap_host: str
    imap_port: int = 993
    imap_tls: bool = True
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = True
    smtp_tls: bool = False
    oauth_auth_url: str = ""
    oauth_token_url: str = ""
    oauth_scopes: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    source: str = "well-known"

    def to_dict(self) -> dict:
        return {
            "provider_id": self.provider_id,
            "auth_hint": self.auth_hint,
            "imap": {"host": self.imap_host, "port": self.imap_port, "tls": self.imap_tls},
            "smtp": {
                "host": self.smtp_host,
                "port": self.smtp_port,
                "starttls": self.smtp_starttls,
                "tls": self.smtp_tls,
            },
            "oauth": {
                "auth_url": self.oauth_auth_url,
                "token_url": self.oauth_token_url,
                "scopes": self.oauth_scopes,
            },
            "notes": self.notes,
            "source": self.source,
        }


WELL_KNOWN: dict[str, Discovered] = {}


def _reg(*domains: str, **kwargs) -> None:
    spec = Discovered(**kwargs)
    for domain in domains:
        WELL_KNOWN[domain.lower()] = spec


_reg(
    "gmail.com",
    "googlemail.com",
    provider_id="gmail",
    auth_hint="oauth2",
    imap_host="imap.gmail.com",
    smtp_host="smtp.gmail.com",
    oauth_auth_url="https://accounts.google.com/o/oauth2/v2/auth",
    oauth_token_url="https://oauth2.googleapis.com/token",
    oauth_scopes=["https://mail.google.com/"],
    notes=["App passwords work if IMAP is enabled. OAuth2 XOAUTH2 is preferred."],
)
_reg(
    "outlook.com",
    "hotmail.com",
    "live.com",
    "msn.com",
    "office365.com",
    provider_id="graph",
    auth_hint="oauth2",
    imap_host="outlook.office365.com",
    smtp_host="smtp.office365.com",
    oauth_auth_url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
    oauth_token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
    oauth_scopes=[
        "https://outlook.office.com/IMAP.AccessAsUser.All",
        "https://outlook.office.com/SMTP.Send",
        "offline_access",
    ],
    notes=["Microsoft Graph is used when Graph credentials are configured; IMAP IDLE is the fallback."],
)
_reg(
    "yahoo.com",
    "ymail.com",
    "rocketmail.com",
    provider_id="yahoo",
    auth_hint="oauth2",
    imap_host="imap.mail.yahoo.com",
    smtp_host="smtp.mail.yahoo.com",
    oauth_auth_url="https://api.login.yahoo.com/oauth2/request_auth",
    oauth_token_url="https://api.login.yahoo.com/oauth2/get_token",
    oauth_scopes=["mail-r", "mail-w"],
    notes=["Yahoo OAuth opens in the browser. App password still works if you prefer."],
)
_reg(
    "aol.com",
    "aim.com",
    provider_id="yahoo",
    auth_hint="oauth2",
    imap_host="imap.aol.com",
    smtp_host="smtp.aol.com",
    oauth_auth_url="https://api.login.yahoo.com/oauth2/request_auth",
    oauth_token_url="https://api.login.yahoo.com/oauth2/get_token",
    oauth_scopes=["mail-r", "mail-w"],
    notes=["AOL uses Yahoo OAuth. Continue opens the browser to sign in."],
)
_reg(
    "icloud.com",
    "me.com",
    "mac.com",
    provider_id="imap",
    auth_hint="app_password",
    imap_host="imap.mail.me.com",
    smtp_host="smtp.mail.me.com",
)
_reg(
    "fastmail.com",
    "fastmail.fm",
    provider_id="imap",
    auth_hint="app_password",
    imap_host="imap.fastmail.com",
    smtp_host="smtp.fastmail.com",
)


def domain_of(address: str) -> str:
    _, email = parseaddr(address)
    if "@" not in email:
        raise ConfigError(f"Invalid email address: {address}")
    return email.split("@", 1)[1].lower()


def _srv_lookup(name: str, resolver: ResolveFn | None = None) -> list[tuple[int, int, int, str]]:
    if resolver:
        return resolver(name)
    try:
        import dns.resolver  # type: ignore

        answers = dns.resolver.resolve(name, "SRV")
        return [(r.priority, r.weight, r.port, str(r.target).rstrip(".")) for r in answers]
    except Exception:
        return _dns_srv_stdlib(name)


def _dns_srv_stdlib(name: str) -> list[tuple[int, int, int, str]]:
    try:
        records = socket.getaddrinfo(name, None)
        # getaddrinfo cannot fetch SRV; leave empty without dnspython.
        del records
    except Exception:
        pass
    return []


def host_resolves(host: str) -> bool:
    if not host:
        return False
    try:
        socket.getaddrinfo(host, None)
        return True
    except OSError:
        return False


def _parse_mx_text(out: str) -> list[tuple[int, str]]:
    rows: list[tuple[int, str]] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            rows.append((int(parts[0]), parts[-1].rstrip(".")))
    return sorted(rows)


def _mx_lookup_system(domain: str) -> list[tuple[int, str]]:
    try:
        out = subprocess.check_output(
            ["dig", "+short", "MX", domain],
            text=True,
            timeout=5,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return []
    return _parse_mx_text(out)


def _mx_lookup(domain: str, resolver: MxFn | None = None) -> list[tuple[int, str]]:
    if resolver:
        return resolver(domain)
    try:
        import dns.resolver  # type: ignore

        answers = dns.resolver.resolve(domain, "MX")
        rows = sorted((r.preference, str(r.exchange).rstrip(".")) for r in answers)
        if rows:
            return rows
    except Exception:
        pass
    return _mx_lookup_system(domain)


def _guess_hosts(domain: str) -> tuple[str, str]:
    return f"imap.{domain}", f"smtp.{domain}"


@dataclass(frozen=True)
class HostedMailbox:
    """Public IMAP/SMTP for registrar-hosted mail, keyed by MX."""

    id: str
    mx_needles: tuple[str, ...]
    imap_host: str
    smtp_host: str
    imap_port: int = 993
    smtp_port: int = 587
    smtp_starttls: bool = True
    smtp_tls: bool = False
    note: str = ""


# MX for these products is the registrar's mail cluster, not imap.{customer-domain}.
HOSTED_MAILBOXES: tuple[HostedMailbox, ...] = (
    HostedMailbox(
        "porkbun",
        ("fwd1.porkbun.com", "fwd2.porkbun.com", ".porkbun.com"),
        "imap.porkbun.com",
        "smtp.porkbun.com",
        note="Username is the full address. Use the mailbox password, not the Porkbun account password.",
    ),
    HostedMailbox(
        "namecheap",
        ("privateemail.com",),
        "mail.privateemail.com",
        "mail.privateemail.com",
        smtp_port=465,
        smtp_starttls=False,
        smtp_tls=True,
        note="Namecheap Private Email. Username is the full address.",
    ),
    HostedMailbox(
        "godaddy",
        ("secureserver.net", "godaddy.com"),
        "imap.secureserver.net",
        "smtpout.secureserver.net",
        smtp_port=465,
        smtp_starttls=False,
        smtp_tls=True,
        note="GoDaddy Workspace / Professional Email. Username is the full address.",
    ),
    HostedMailbox(
        "ionos",
        ("ionos.com", "1and1.com", "1and1.co.uk"),
        "imap.ionos.com",
        "smtp.ionos.com",
        note="IONOS hosted mail. Username is the full address.",
    ),
    HostedMailbox(
        "hostinger",
        ("hostinger.com",),
        "imap.hostinger.com",
        "smtp.hostinger.com",
        note="Hostinger hosted mail. Username is the full address.",
    ),
    HostedMailbox(
        "dreamhost",
        ("dreamhost.com",),
        "imap.dreamhost.com",
        "smtp.dreamhost.com",
        note="DreamHost hosted mail. Username is the full address.",
    ),
    HostedMailbox(
        "hover",
        ("hover.com", "hostedemail.com"),
        "mail.hostedemail.com",
        "mail.hostedemail.com",
        note="Hover / OpenSRS hosted mail. Username is the full address.",
    ),
)


def _hosted_from_mx(mx_hosts: str) -> HostedMailbox | None:
    for hosted in HOSTED_MAILBOXES:
        if any(needle in mx_hosts for needle in hosted.mx_needles):
            return hosted
    return None


def _from_hosted(hosted: HostedMailbox, domain: str) -> Discovered:
    notes = [f"MX for {domain} is {hosted.id} email hosting; using {hosted.imap_host}."]
    if hosted.note:
        notes.append(hosted.note)
    return Discovered(
        provider_id="imap",
        auth_hint="password",
        imap_host=hosted.imap_host,
        imap_port=hosted.imap_port,
        smtp_host=hosted.smtp_host,
        smtp_port=hosted.smtp_port,
        smtp_starttls=hosted.smtp_starttls,
        smtp_tls=hosted.smtp_tls,
        source="mx",
        notes=notes,
    )


def discover(
    address: str,
    *,
    srv_resolver: ResolveFn | None = None,
    mx_resolver: MxFn | None = None,
    probe: bool = False,
) -> Discovered:
    domain = domain_of(address)
    if domain in WELL_KNOWN:
        found = WELL_KNOWN[domain]
        return Discovered(**{**found.__dict__})
    # Microsoft 365 custom domains often use outlook MX.
    mx = _mx_lookup(domain, mx_resolver)
    mx_hosts = " ".join(h for _, h in mx).lower()
    if "google.com" in mx_hosts or "googlemail.com" in mx_hosts:
        spec = WELL_KNOWN["gmail.com"]
        out = Discovered(**{**spec.__dict__})
        out.source = "mx"
        out.notes = list(out.notes) + [f"MX for {domain} points at Google."]
        return out
    if "outlook.com" in mx_hosts or "protection.outlook.com" in mx_hosts:
        spec = WELL_KNOWN["outlook.com"]
        out = Discovered(**{**spec.__dict__})
        out.source = "mx"
        out.notes = list(out.notes) + [f"MX for {domain} points at Microsoft 365."]
        return out
    if "yahoodns.net" in mx_hosts or "yahoo.com" in mx_hosts:
        spec = WELL_KNOWN["yahoo.com"]
        out = Discovered(**{**spec.__dict__})
        out.source = "mx"
        return out
    hosted = _hosted_from_mx(mx_hosts)
    if hosted:
        return _from_hosted(hosted, domain)
    if "protonmail" in mx_hosts or "proton.me" in mx_hosts:
        return Discovered(
            provider_id="imap",
            auth_hint="password",
            imap_host="",
            source="mx",
            notes=[
                f"MX for {domain} points at Proton Mail. Standard IMAP is via Proton Bridge (127.0.0.1), "
                "not imap.{domain}."
            ],
        )

    srv_imap = _srv_lookup(f"_imaps._tcp.{domain}", srv_resolver)
    srv_sub = _srv_lookup(f"_submission._tcp.{domain}", srv_resolver)
    imap_host, smtp_host = _guess_hosts(domain)
    imap_port, smtp_port = 993, 587
    source = "guess"
    notes = [f"No well-known provider for {domain}; guessed imap.{domain} / smtp.{domain}."]
    if srv_imap:
        srv_imap.sort()
        _, _, imap_port, imap_host = srv_imap[0]
        source = "srv"
        notes = [f"Used SRV _imaps._tcp.{domain}."]
    if srv_sub:
        srv_sub.sort()
        _, _, smtp_port, smtp_host = srv_sub[0]
        source = "srv"
    if source == "guess" and not host_resolves(imap_host):
        return Discovered(
            provider_id="imap",
            auth_hint="password",
            imap_host="",
            source="none",
            notes=[
                f"No IMAP server found for {domain}. {imap_host} does not exist. "
                "If this domain only forwards mail, add the destination mailbox instead."
            ],
        )
    if probe:
        notes.append("Manual host/port/TLS settings can override discovery at any time.")
    return Discovered(
        provider_id="imap",
        auth_hint="password",
        imap_host=imap_host,
        imap_port=imap_port,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        source=source,
        notes=notes,
    )

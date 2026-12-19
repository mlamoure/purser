"""Purser's own certificate authority and the HTTPS port (#1332, decisions 361-363).

Native clients never use plain HTTP, whatever the network: a client cannot
tell the home network from a hotel's that hands out the same addresses. So
``purser serve`` also listens for HTTPS (``PURSER_HTTPS_PORT``), with a
server certificate signed by a small certificate authority of Purser's own.
The plain HTTP port is unchanged for browsers and agents (decision 117).

- **The authority** is created once, by the first start, and kept in the one
  ``certificate_authority`` row: its certificate (public) and its private key,
  Fernet-encrypted under ``PURSER_ENCRYPTION_KEY`` like every other secret.
  It never changes: clients pin it, so a new one would mean pairing every
  device again.
- **The server certificate** is signed from it in memory by each serving
  process and never stored, so its private key never reaches the database and
  several API replicas need no coordination. It names every address Purser
  knows it by (``certificate_names``) and is re-issued, with a fresh key and
  no one involved, when that list changes or before it expires
  (``Renewer``). The authority's key is decrypted only while signing.
- **The connection link** (``connect_link``) carries the HTTPS address and the
  authority's SHA-256 fingerprint. A client pins that authority for that
  server and trusts nothing else; renewals and address changes need no
  re-pairing. When ``PURSER_PUBLIC_URL`` is already https (a reverse proxy,
  Tailscale HTTPS, Caddy), the link says to use the system's trust instead.

There is no setting that turns certificate checks off, and none is
documented: a client that cannot verify the chain refuses the connection.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import socket
import ssl
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlencode, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from purser import audit, network
from purser.logging import get_logger
from purser.models import CertificateAuthority

if TYPE_CHECKING:
    from purser.config import Settings

log = get_logger(__name__)

# Clients pin the authority, so its lifetime is the pairing's: long.
AUTHORITY_VALIDITY = timedelta(days=20 * 365)
# The server certificate is short-lived and replaced well before it ends.
SERVER_VALIDITY = timedelta(days=90)
RENEW_BEFORE = timedelta(days=30)
# How often a serving process compares its certificate with the addresses it
# is known by and with the calendar.
CHECK_INTERVAL_SECONDS = 15 * 60
# Issued certificates start a little in the past, for clients whose clock is
# slightly behind.
BACKDATE = timedelta(minutes=5)

_CREATE_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('tls.certificate_authority', 0))"
_LOOPBACK = ("localhost", "127.0.0.1", "::1")
# One DNS label, as purser.network accepts them in PURSER_ALLOWED_HOSTS.
_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")

Trust = Literal["purser_ca", "system"]


# -- The authority -----------------------------------------------------------


@dataclass(frozen=True)
class Authority:
    """The authority as stored: its certificate, and its private key in PEM
    (decrypted from the row; held only while signing)."""

    certificate_pem: str
    private_key_pem: str = field(repr=False)

    @property
    def certificate(self) -> x509.Certificate:
        return x509.load_pem_x509_certificate(self.certificate_pem.encode())

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.certificate)


def fingerprint(certificate: x509.Certificate) -> str:
    """``sha256:`` and the lowercase hex SHA-256 of the certificate's DER
    encoding: what the connection link carries and a client compares with the
    authority in the chain the HTTPS port sends."""
    der = certificate.public_bytes(serialization.Encoding.DER)
    return "sha256:" + hashlib.sha256(der).hexdigest()


def _new_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _key_pem(key: ec.EllipticCurvePrivateKey) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _authority_certificate(key: ec.EllipticCurvePrivateKey, now: datetime) -> x509.Certificate:
    # A short random suffix tells two installations' authorities apart in any
    # certificate viewer; the fingerprint is what is compared.
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Purser"),
            x509.NameAttribute(
                NameOID.COMMON_NAME, f"Purser certificate authority {os.urandom(4).hex()}"
            ),
        ]
    )
    public = key.public_key()
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(public)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - BACKDATE)
        .not_valid_after(now + AUTHORITY_VALIDITY)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
        .sign(key, hashes.SHA256())
    )


def load_authority(session: Session) -> Authority | None:
    """The stored authority, or None before the first ``purser serve``."""
    row = session.get(CertificateAuthority, True)
    if row is None:
        return None
    return Authority(certificate_pem=row.certificate, private_key_pem=row.private_key)


def ensure_authority(session: Session, now: datetime | None = None) -> Authority:
    """The authority, created if this database has none yet. Two processes
    starting together create one: the creation runs under an advisory lock.
    Creating it is audited (``tls.authority_created``, with its fingerprint).
    The caller commits."""
    existing = load_authority(session)
    if existing is not None:
        return existing
    session.execute(text(_CREATE_LOCK))
    session.expire_all()
    existing = load_authority(session)
    if existing is not None:
        return existing
    key = _new_key()
    certificate = _authority_certificate(key, now or datetime.now(UTC))
    authority = Authority(
        certificate_pem=certificate.public_bytes(serialization.Encoding.PEM).decode(),
        private_key_pem=_key_pem(key),
    )
    session.add(
        CertificateAuthority(
            id=True,
            certificate=authority.certificate_pem,
            private_key=authority.private_key_pem,
        )
    )
    audit.record(
        session,
        actor_token_id=None,
        action="tls.authority_created",
        entity_type="system",
        after={"fingerprint": authority.fingerprint},
    )
    session.flush()
    return authority


# -- The names the server certificate carries --------------------------------


def _host(raw: str) -> str | None:
    """A host as a certificate names it: an IP address in canonical form, or
    a lowercase ASCII DNS name; None for anything else."""
    bare = raw.strip().strip("[]").lower().split("%", 1)[0]
    if not bare:
        return None
    try:
        return ip_address(bare).compressed
    except ValueError:
        pass
    try:
        ascii_name = bare.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    labels = ascii_name.rstrip(".").split(".")
    if all(_LABEL.fullmatch(label) for label in labels):
        return ".".join(labels)
    return None


def host_names() -> set[str]:
    """This machine's own name and the addresses it resolves to. Inside a
    container these are the container's; the Docker host's address on the
    home network reaches the certificate through PURSER_PUBLIC_URL and
    PURSER_ALLOWED_HOSTS, which the home-network setup sets."""
    found: set[str] = set()
    try:
        name = socket.gethostname()
    except OSError:
        return found
    if host := _host(name):
        found.add(host)
    try:
        infos = socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return found
    for *_, sockaddr in infos:
        try:
            address = ip_address(str(sockaddr[0]).split("%", 1)[0])
        except ValueError:
            continue
        if not (address.is_link_local or address.is_unspecified or address.is_multicast):
            found.add(address.compressed)
    return found


def certificate_names(
    settings: Settings, local: Callable[[], Iterable[str]] = host_names
) -> tuple[str, ...]:
    """Every address Purser knows it is reached by, sorted: the host of
    PURSER_PUBLIC_URL, each name in PURSER_ALLOWED_HOSTS, the loopback names
    and the machine's own (``host_names``)."""
    names: set[str] = set(_LOOPBACK)
    public = urlsplit(settings.public_url).hostname
    candidates = [public or "", *(network.host_of(e) for e in settings.allowed_hosts), *local()]
    for candidate in candidates:
        if host := _host(candidate):
            names.add(host)
    return tuple(sorted(names))


def _subject_alternative_names(names: Iterable[str]) -> x509.SubjectAlternativeName:
    general: list[x509.GeneralName] = []
    for name in names:
        try:
            address: IPv4Address | IPv6Address = ip_address(name)
        except ValueError:
            general.append(x509.DNSName(name))
        else:
            general.append(x509.IPAddress(address))
    return x509.SubjectAlternativeName(general)


# -- The server certificate --------------------------------------------------


@dataclass(frozen=True)
class ServerCertificate:
    """One issued server certificate: the chain the HTTPS port sends (the
    server certificate, then the authority) and its key, both PEM."""

    chain_pem: bytes
    key_pem: bytes = field(repr=False)
    names: tuple[str, ...]
    not_after: datetime


def issue_server_certificate(
    authority: Authority, names: tuple[str, ...], now: datetime | None = None
) -> ServerCertificate:
    """A new server certificate for ``names``, with a fresh key, signed by
    the authority. Valid for SERVER_VALIDITY."""
    now = now or datetime.now(UTC)
    ca_certificate = authority.certificate
    ca_key = serialization.load_pem_private_key(authority.private_key_pem.encode(), password=None)
    if not isinstance(ca_key, ec.EllipticCurvePrivateKey):
        raise TypeError("the certificate authority's key is not an EC key")
    key = _new_key()
    not_after = now + SERVER_VALIDITY
    certificate = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Purser"),
                    x509.NameAttribute(NameOID.COMMON_NAME, "Purser"),
                ]
            )
        )
        .issuer_name(ca_certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - BACKDATE)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(_subject_alternative_names(names), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    leaf = certificate.public_bytes(serialization.Encoding.PEM)
    chain = leaf + authority.certificate_pem.encode()
    return ServerCertificate(
        chain_pem=chain,
        key_pem=_key_pem(key).encode(),
        names=tuple(names),
        not_after=not_after,
    )


def needs_reissue(current: ServerCertificate, names: tuple[str, ...], now: datetime) -> bool:
    """Whether the certificate no longer names exactly ``names``, or ends
    within RENEW_BEFORE."""
    return tuple(names) != current.names or current.not_after - now <= RENEW_BEFORE


@contextmanager
def _pem_paths(chain: bytes, key: bytes) -> Iterator[tuple[str, str]]:
    """Paths OpenSSL can read the chain and key from (``load_cert_chain``
    takes files only). On Linux they are anonymous memory files, so the key
    never touches a disk; elsewhere a private temporary directory, removed at
    once."""
    if hasattr(os, "memfd_create"):
        fds = [os.memfd_create("purser-tls"), os.memfd_create("purser-tls")]
        try:
            for fd, data in zip(fds, (chain, key), strict=True):
                with os.fdopen(fd, "wb", closefd=False) as handle:
                    handle.write(data)
            yield f"/proc/self/fd/{fds[0]}", f"/proc/self/fd/{fds[1]}"
        finally:
            for fd in fds:
                os.close(fd)
        return
    with tempfile.TemporaryDirectory(prefix="purser-tls-") as directory:
        paths = [Path(directory) / "chain.pem", Path(directory) / "key.pem"]
        for path, data in zip(paths, (chain, key), strict=True):
            path.touch(mode=0o600)
            path.write_bytes(data)
        yield str(paths[0]), str(paths[1])


def load_into(context: ssl.SSLContext, certificate: ServerCertificate) -> None:
    """Put the certificate into a server context. Handshakes that start
    afterwards use it; connections already open keep theirs."""
    with _pem_paths(certificate.chain_pem, certificate.key_pem) as (chain, key):
        context.load_cert_chain(chain, key)


def server_context(certificate: ServerCertificate) -> ssl.SSLContext:
    """A context serving ``certificate``: TLS 1.3 only (only Purser's own
    native clients use this port, decision 362), no renegotiation, Python's
    secure defaults otherwise."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.options |= ssl.OP_NO_RENEGOTIATION
    load_into(context, certificate)
    return context


# -- Serving -----------------------------------------------------------------


class Renewer:
    """Keeps one serving process's certificate current. ``check`` re-issues
    it when the names Purser is known by changed or it ends within
    RENEW_BEFORE; ``run`` checks every CHECK_INTERVAL_SECONDS. A failed check
    is logged and the current certificate kept: it stays valid for weeks.

    ``context`` is what the HTTPS server listens with. It is never changed:
    its ``sni_callback`` (which OpenSSL calls for every handshake, with or
    without a server name) moves each connection onto the context of the
    current certificate, and a re-issue builds a new context and swaps one
    reference. A handshake sees the old certificate or the new one, never a
    context half way through loading."""

    def __init__(
        self,
        current: ServerCertificate,
        names: Callable[[], tuple[str, ...]],
        authority: Callable[[], Authority],
    ) -> None:
        self.current = current
        self._active = server_context(current)
        self.context = server_context(current)
        self.context.sni_callback = self._select
        self._names = names
        self._authority = authority

    def _select(self, connection: Any, _server_name: str | None, _base: ssl.SSLContext) -> None:
        connection.context = self._active

    def due(self, now: datetime | None = None) -> ServerCertificate | None:
        """A replacement certificate when one is due, else None. Signs, and
        reads the authority from the database, only when one is due."""
        now = now or datetime.now(UTC)
        names = self._names()
        if not needs_reissue(self.current, names, now):
            return None
        return issue_server_certificate(self._authority(), names, now)

    def install(
        self, certificate: ServerCertificate, context: ssl.SSLContext | None = None
    ) -> None:
        """Serve ``certificate`` from the next handshake on; connections
        already open keep theirs."""
        self._active = context or server_context(certificate)
        previous, self.current = self.current, certificate
        log.info(
            "https certificate re-issued",
            names=list(certificate.names),
            not_after=certificate.not_after.isoformat(),
            names_changed=previous.names != certificate.names,
        )

    def check(self, now: datetime | None = None) -> bool:
        replacement = self.due(now)
        if replacement is None:
            return False
        self.install(replacement)
        return True

    def _prepared(self) -> tuple[ServerCertificate, ssl.SSLContext] | None:
        replacement = self.due()
        return None if replacement is None else (replacement, server_context(replacement))

    async def run(self) -> None:
        while True:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            try:
                # Sign and load off the event loop; swap the reference on it.
                prepared = await asyncio.to_thread(self._prepared)
                if prepared is not None:
                    self.install(*prepared)
            except Exception:
                log.exception("https certificate check failed; the current certificate is kept")


def _stored_authority() -> Authority:
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        authority = ensure_authority(session)
        session.commit()
    return authority


HTTPS_SETTING = "PURSER_HTTPS_PORT"

HttpsState = Literal["serving", "off", "failed"]


@dataclass(frozen=True)
class HttpsStatus:
    """Whether this process serves its HTTPS port, and why not."""

    state: HttpsState
    reason: str | None = None


# Per process (#1350 review): what ``purser serve`` set up for the HTTPS
# port, so a failure is never hidden behind a link that names it. A process
# that ``purser serve`` did not start (a test client, a worker) serves none.
_status = HttpsStatus("off", "this process was not started by purser serve")


def https_status() -> HttpsStatus:
    return _status


def set_https_status(state: HttpsState, reason: str | None = None) -> None:
    global _status
    _status = HttpsStatus(state, reason)


def prepare(settings: Settings) -> Renewer | None:
    """What ``purser serve`` needs for its HTTPS port: the authority (created
    on the first start), a server certificate for the names Purser knows and
    the renewer that keeps it current. None when there is no HTTPS port to
    serve: turned off (``PURSER_HTTPS_PORT=0``), a copy started inert
    (decision 200), or a failure here, which is logged as an error and never
    stops the HTTP port that browsers and agents use."""
    if settings.https_port == 0:
        set_https_status("off", f"{HTTPS_SETTING}=0")
        log.info("https port off", reason=f"{HTTPS_SETTING}=0", consequence=NO_NATIVE_CLIENTS)
        return None
    if settings.inert:
        set_https_status("off", "this copy was started inert (PURSER_INERT)")
        log.info("https port off", reason="started inert", consequence=NO_NATIVE_CLIENTS)
        return None
    try:
        authority = _stored_authority()
        names = certificate_names(settings)
        certificate = issue_server_certificate(authority, names)
        renewer = Renewer(
            certificate, names=lambda: certificate_names(settings), authority=_stored_authority
        )
    except Exception as exc:
        set_https_status("failed", f"preparing its certificate failed: {type(exc).__name__}")
        log.error(
            "https port not served",
            setting=HTTPS_SETTING,
            port=settings.https_port,
            reason=f"{type(exc).__name__}: {exc}",
            consequence=NO_NATIVE_CLIENTS + "; the HTTP port serves as usual",
        )
        return None
    log.info(
        "https port ready",
        port=settings.https_port,
        authority=authority.fingerprint,
        names=list(names),
        not_after=certificate.not_after.isoformat(),
    )
    return renewer


NO_NATIVE_CLIENTS = "native Purser apps cannot connect"


# -- The connection link -----------------------------------------------------


class HttpsOff(Exception):
    """The HTTPS port is turned off, so there is nothing to pair with."""


@dataclass(frozen=True)
class ConnectLink:
    link: str
    url: str
    trust: Trust
    fingerprint: str | None


def https_url(settings: Settings) -> str:
    """The HTTPS port's address as clients reach it: PURSER_PUBLIC_URL's
    host, on the port the deployment publishes it on."""
    host = urlsplit(settings.public_url).hostname or "localhost"
    if ":" in host:
        host = f"[{host}]"
    port = settings.https_host_port or settings.https_port
    return f"https://{host}:{port}"


def stored_certificate(session: Session) -> str | None:
    """The authority's certificate (PEM); its private key is not read. None
    before the first ``purser serve``."""
    return session.scalar(select(CertificateAuthority.certificate))


def pem_fingerprint(pem: str) -> str:
    return fingerprint(x509.load_pem_x509_certificate(pem.encode()))


def stored_fingerprint(session: Session) -> str | None:
    """The authority's fingerprint, read from its certificate alone."""
    pem = stored_certificate(session)
    return None if pem is None else pem_fingerprint(pem)


def check_served(host: str, port: int, authority_pem: str, timeout: float = 5) -> str | None:
    """Connect to the HTTPS port as a pinned client would: trust only the
    stored authority and check the name ``localhost``, which every server
    certificate carries. None when the served chain verifies, else why not.
    For ``purser admin connect-link``, which runs in its own process and so
    cannot read the serving process's state."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=authority_pem)
    try:
        with (
            socket.create_connection((host, port), timeout=timeout) as raw,
            context.wrap_socket(raw, server_hostname="localhost"),
        ):
            return None
    except ssl.SSLCertVerificationError as exc:
        why = exc.verify_message
        return f"the port answers with a certificate this authority did not sign ({why})"
    except OSError as exc:  # ssl.SSLError included
        return f"no HTTPS answer at {host}:{port} ({exc})"


def connect_link(settings: Settings, authority_fingerprint: str | None) -> ConnectLink:
    """The "Connect a device" link. With PURSER_PUBLIC_URL already https, the
    public URL and ``trust=system``; otherwise the HTTPS port's address and
    the authority's fingerprint (``fp=sha256:...``), which the client pins.
    ``authority_fingerprint`` is None only before the first ``purser serve``.

    Raises ``HttpsOff`` when the link would name an HTTPS port turned off
    (``PURSER_HTTPS_PORT=0``), ``LookupError`` before the first start."""
    public = settings.public_url.rstrip("/")
    if urlsplit(public).scheme.lower() == "https":
        query = urlencode({"url": public, "trust": "system"}, safe=":/")
        return ConnectLink(f"purser://connect?{query}", public, "system", None)
    if settings.https_port == 0:
        raise HttpsOff(f"{HTTPS_SETTING}=0")
    if authority_fingerprint is None:
        raise LookupError("no certificate authority yet")
    url = https_url(settings)
    query = urlencode({"url": url, "fp": authority_fingerprint}, safe=":/")
    return ConnectLink(f"purser://connect?{query}", url, "purser_ca", authority_fingerprint)

"""Purser's own certificate authority and the HTTPS port (#1332, decisions 361-363).

The authority is created on the first start, once, with its key encrypted at
rest; the server certificate names the addresses Purser knows and is
re-issued before it expires and when they change; the connection link's
fingerprint is the authority in the chain the HTTPS port actually sends, and
pinning it is all a client needs, through renewals and address changes.
"""

import asyncio
import functools
import hashlib
import http.client
import json
import signal
import socket
import ssl
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from ipaddress import ip_address
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

import purser.config
import purser.db
from purser import crypto, servers, tls
from purser.admin import rotate_key
from purser.config import Settings
from purser.models import AuditLog
from tests.conftest import now


@pytest.fixture(autouse=True)
def https_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process-wide HTTPS state goes back to what it was after each test."""
    monkeypatch.setattr(tls, "_status", tls._status)


def _serving() -> None:
    tls.set_https_status("serving")


# get_unverified_chain is Python 3.13+ (the project runs 3.15; it allows 3.12).
needs_chain = pytest.mark.skipif(
    sys.version_info < (3, 13), reason="SSLSocket.get_unverified_chain needs Python 3.13"
)


def _no_authority(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM certificate_authority"))


def _authority(engine: Engine) -> tls.Authority:
    with purser.db.get_sessionmaker()() as session:
        authority = tls.ensure_authority(session)
        session.commit()
    return authority


def _settings(**values: Any) -> Settings:
    return Settings(**values)


def _sans(certificate: tls.ServerCertificate) -> set[str]:
    cert = x509.load_pem_x509_certificates(certificate.chain_pem)[0]
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return {*san.get_values_for_type(x509.DNSName)} | {
        a.compressed for a in san.get_values_for_type(x509.IPAddress)
    }


# -- The authority ------------------------------------------------------------


class TestAuthority:
    def test_first_start_creates_one_authority_and_audits_it(
        self, migrated_engine: Engine, db_session: Session
    ) -> None:
        _no_authority(migrated_engine)
        first = _authority(migrated_engine)
        again = _authority(migrated_engine)
        assert first == again
        with migrated_engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM certificate_authority")).scalar() == 1
        ca = first.certificate
        constraints = ca.extensions.get_extension_for_class(x509.BasicConstraints).value
        assert constraints.ca and constraints.path_length == 0
        usage = ca.extensions.get_extension_for_class(x509.KeyUsage).value
        assert usage.key_cert_sign and not usage.digital_signature
        assert ca.not_valid_after_utc - ca.not_valid_before_utc > timedelta(days=19 * 365)
        rows = list(
            db_session.execute(
                select(AuditLog).where(AuditLog.action == "tls.authority_created")
            ).scalars()
        )
        assert rows[-1].before_after == {
            "before": None,
            "after": {"fingerprint": first.fingerprint},
        }
        assert rows[-1].actor_token_id is None and rows[-1].entity_type == "system"

    def test_processes_starting_together_create_one_authority(
        self, migrated_engine: Engine
    ) -> None:
        _no_authority(migrated_engine)
        with ThreadPoolExecutor(4) as pool:
            made = list(pool.map(lambda _: _authority(migrated_engine).fingerprint, range(4)))
        assert len(set(made)) == 1
        with migrated_engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM certificate_authority")).scalar() == 1

    def test_the_private_key_is_encrypted_at_rest(self, migrated_engine: Engine) -> None:
        authority = _authority(migrated_engine)
        with migrated_engine.connect() as conn:
            row = conn.execute(
                text("SELECT certificate, private_key_enc FROM certificate_authority")
            ).one()
        stored = bytes(row.private_key_enc)
        assert b"PRIVATE KEY" not in stored
        assert authority.private_key_pem.encode() not in stored
        assert crypto.decrypt(stored) == authority.private_key_pem
        assert "PRIVATE KEY" not in row.certificate
        key = serialization.load_pem_private_key(authority.private_key_pem.encode(), None)
        assert key.public_key() == authority.certificate.public_key()

    def test_rotate_key_re_encrypts_it(self) -> None:
        assert ("certificate_authority", "private_key_enc", "id") in rotate_key.fernet_columns()

    def test_the_fingerprint_is_the_sha256_of_the_der(self, migrated_engine: Engine) -> None:
        authority = _authority(migrated_engine)
        der = authority.certificate.public_bytes(serialization.Encoding.DER)
        assert authority.fingerprint == "sha256:" + hashlib.sha256(der).hexdigest()


# -- The server certificate ---------------------------------------------------


class TestServerCertificate:
    def test_it_names_every_address_purser_knows(self) -> None:
        settings = _settings(
            public_url="http://192.168.1.20:8000",
            allowed_hosts="homeserver,homeserver.local,[fd00::20]:8000,192.168.1.21",
        )
        names = tls.certificate_names(settings, local=lambda: {"buildbox", "10.0.0.5"})
        assert set(names) == {
            "192.168.1.20",
            "homeserver",
            "homeserver.local",
            "fd00::20",
            "192.168.1.21",
            "buildbox",
            "10.0.0.5",
            "localhost",
            "127.0.0.1",
            "::1",
        }
        assert list(names) == sorted(names)

    def test_a_container_id_host_name_is_a_dns_name(self) -> None:
        names = tls.certificate_names(_settings(), local=lambda: {"0c3d8a90604d"})
        assert "0c3d8a90604d" in names
        sans = tls._subject_alternative_names(names)
        assert "0c3d8a90604d" in sans.get_values_for_type(x509.DNSName)

    def test_the_machines_own_names_are_found(self) -> None:
        found = tls.host_names()
        for name in found:
            try:
                address = ip_address(name)
            except ValueError:
                continue  # a host name, which may start with a digit (a container id)
            assert not address.is_link_local

    def test_issued_certificate_is_a_server_certificate_for_those_names(
        self, migrated_engine: Engine
    ) -> None:
        authority = _authority(migrated_engine)
        names = ("127.0.0.1", "homeserver", "localhost")
        issued = tls.issue_server_certificate(authority, names, now())
        assert _sans(issued) == set(names)
        leaf, ca = x509.load_pem_x509_certificates(issued.chain_pem)
        assert tls.fingerprint(ca) == authority.fingerprint
        leaf.verify_directly_issued_by(ca)
        assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        assert x509.oid.ExtendedKeyUsageOID.SERVER_AUTH in eku
        assert issued.not_after == now() + tls.SERVER_VALIDITY

    def test_reissued_before_it_expires(self, migrated_engine: Engine) -> None:
        authority = _authority(migrated_engine)
        names = ("localhost",)
        start = now()
        issued = tls.issue_server_certificate(authority, names, start)
        renewer = tls.Renewer(issued, names=lambda: names, authority=lambda: authority)
        quiet = start + tls.SERVER_VALIDITY - tls.RENEW_BEFORE - timedelta(days=1)
        assert not renewer.check(quiet)
        assert renewer.current is issued
        due = start + tls.SERVER_VALIDITY - tls.RENEW_BEFORE
        assert renewer.check(due)
        assert renewer.current.not_after == due + tls.SERVER_VALIDITY
        assert renewer.current.key_pem != issued.key_pem
        assert not renewer.check(due)

    def test_reissued_when_an_address_changes(self, migrated_engine: Engine) -> None:
        authority = _authority(migrated_engine)
        current = {"names": ("192.168.1.20", "localhost")}
        issued = tls.issue_server_certificate(authority, current["names"], now())
        renewer = tls.Renewer(issued, names=lambda: current["names"], authority=lambda: authority)
        assert not renewer.check(now())
        current["names"] = ("192.168.1.30", "localhost")
        assert renewer.check(now())
        assert _sans(renewer.current) == {"192.168.1.30", "localhost"}

    def test_a_failed_check_keeps_the_current_certificate(
        self, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        authority = _authority(migrated_engine)
        issued = tls.issue_server_certificate(authority, ("localhost",), now())

        def broken() -> tls.Authority:
            raise RuntimeError("database down")

        renewer = tls.Renewer(issued, names=lambda: ("other",), authority=broken)
        monkeypatch.setattr(tls, "CHECK_INTERVAL_SECONDS", 0)

        async def one_round() -> None:
            task = asyncio.create_task(renewer.run())
            await asyncio.sleep(0.2)
            task.cancel()

        asyncio.run(one_round())
        assert renewer.current is issued


# -- The connection link --------------------------------------------------------


class TestConnectLink:
    def test_the_link_carries_the_https_address_and_the_authority(
        self, migrated_engine: Engine
    ) -> None:
        authority = _authority(migrated_engine)
        out = tls.connect_link(
            _settings(public_url="http://192.168.1.20:8010", https_host_port=8453),
            authority.fingerprint,
        )
        assert out.url == "https://192.168.1.20:8453"
        assert out.trust == "purser_ca" and out.fingerprint == authority.fingerprint
        assert out.link == f"purser://connect?url=https://192.168.1.20:8453&fp={out.fingerprint}"

    def test_without_a_published_port_the_link_uses_the_https_port(
        self, migrated_engine: Engine
    ) -> None:
        out = tls.connect_link(
            _settings(public_url="http://[fd00::20]:8000"), _authority(migrated_engine).fingerprint
        )
        assert out.url == "https://[fd00::20]:8443"
        assert parse_qs(urlsplit(out.link).query)["url"] == ["https://[fd00::20]:8443"]

    def test_an_https_public_url_means_system_trust(self) -> None:
        out = tls.connect_link(_settings(public_url="https://purser.example.com/"), None)
        assert out.url == "https://purser.example.com"
        assert out.trust == "system" and out.fingerprint is None
        assert out.link == "purser://connect?url=https://purser.example.com&trust=system"


# -- The HTTPS port, served -----------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def served(
    migrated_engine: Engine,
) -> Iterator[Callable[..., tuple[int, int, tls.Renewer]]]:
    """Run ``purser serve``'s pair of servers on Purser's real app, in a
    thread, on free ports; yields a starter returning (http, https, renewer)."""
    stops: list[Callable[[], None]] = []

    def start(
        names: Callable[[], tuple[str, ...]] = lambda: ("127.0.0.1", "localhost"),
    ) -> tuple[int, int, tls.Renewer]:
        from purser.api.app import create_app

        authority = _authority(migrated_engine)
        issued = tls.issue_server_certificate(authority, names())
        renewer = tls.Renewer(issued, names=names, authority=lambda: authority)
        http_port, https_port = _free_port(), _free_port()
        http, https = servers.configs(
            renewer,
            https_port=https_port,
            app=functools.cache(create_app),
            factory=True,
            host="127.0.0.1",
            port=http_port,
            log_config=None,
        )
        running: list[uvicorn.Server] = []
        ready = threading.Event()

        def on_start(pair: list[uvicorn.Server]) -> None:
            running.extend(pair)
            ready.set()

        thread = threading.Thread(
            target=lambda: asyncio.run(servers.serve_pair(http, https, started=on_start)),
            daemon=True,
        )
        thread.start()
        assert ready.wait(30), "the servers did not start"

        def stop() -> None:
            for server in running:
                server.should_exit = True
            thread.join(15)

        stops.append(stop)
        return http_port, https_port, renewer

    yield start
    for stop in stops:
        stop()


def _chain(port: int) -> list[bytes]:
    """The DER certificates the HTTPS port sends, unverified."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with (
        socket.create_connection(("127.0.0.1", port), timeout=10) as raw,
        context.wrap_socket(raw, server_hostname="127.0.0.1") as tls_socket,
    ):
        # Python 3.13+ (the project runs 3.15; mypy checks against 3.12).
        chain: list[bytes] = tls_socket.get_unverified_chain()  # type: ignore[attr-defined]
        return chain


def _pinned_context(port: int, fingerprint: str) -> ssl.SSLContext:
    """What a client does with the link: find the certificate in the served
    chain whose fingerprint is the link's, and trust that one alone."""
    pinned = [
        der for der in _chain(port) if "sha256:" + hashlib.sha256(der).hexdigest() == fingerprint
    ]
    assert pinned, "the served chain does not carry the authority the link names"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(pinned[0]))
    return context


@contextmanager
def http_client(port: int) -> Iterator[http.client.HTTPConnection]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        yield conn
    finally:
        conn.close()


def _stored_fingerprint() -> str:
    with purser.db.get_sessionmaker()() as session:
        found = tls.stored_fingerprint(session)
    assert found is not None
    return found


def _get(port: int, path: str, context: ssl.SSLContext | None, host: str = "127.0.0.1") -> Any:
    if context is None:
        conn: http.client.HTTPConnection = http.client.HTTPConnection(host, port, timeout=10)
    else:
        conn = http.client.HTTPSConnection(host, port, timeout=10, context=context)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"null")
    finally:
        conn.close()


class TestServedPort:
    @needs_chain
    def test_both_ports_serve_the_app_and_the_link_pins_the_served_chain(
        self, served: Any, migrated_engine: Engine
    ) -> None:
        http_port, https_port, _ = served()
        link = tls.connect_link(
            _settings(public_url=f"http://127.0.0.1:{http_port}", https_host_port=https_port),
            _stored_fingerprint(),
        )
        assert link.url == f"https://127.0.0.1:{https_port}"
        assert _get(http_port, "/healthz", None)[0] == 200
        assert link.fingerprint is not None
        status, body = _get(https_port, "/healthz", _pinned_context(https_port, link.fingerprint))
        assert status == 200 and body["database"] == "ok"

    def test_a_client_without_the_pin_refuses(self, served: Any) -> None:
        _, https_port, _ = served()
        with pytest.raises(ssl.SSLCertVerificationError):
            _get(https_port, "/healthz", ssl.create_default_context())
        # Another authority, even one with Purser's name, is not this server's.
        other = tls.Authority(
            certificate_pem=tls._authority_certificate(tls._new_key(), now())
            .public_bytes(serialization.Encoding.PEM)
            .decode(),
            private_key_pem="",
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=other.certificate_pem)
        with pytest.raises(ssl.SSLCertVerificationError):
            _get(https_port, "/healthz", context)

    @needs_chain
    def test_a_name_the_certificate_lacks_is_refused(
        self, served: Any, migrated_engine: Engine
    ) -> None:
        _, https_port, _ = served(names=lambda: ("localhost",))
        fingerprint = _authority(migrated_engine).fingerprint
        with pytest.raises(ssl.SSLCertVerificationError):
            _get(https_port, "/healthz", _pinned_context(https_port, fingerprint))
        assert _get(https_port, "/healthz", _pinned_context(https_port, fingerprint), "localhost")

    @needs_chain
    def test_a_reissued_certificate_is_served_without_re_pairing(
        self, served: Any, migrated_engine: Engine
    ) -> None:
        names: dict[str, tuple[str, ...]] = {"now": ("localhost",)}
        _, https_port, renewer = served(names=lambda: names["now"])
        fingerprint = _authority(migrated_engine).fingerprint
        context = _pinned_context(https_port, fingerprint)
        names["now"] = ("127.0.0.1", "localhost")
        assert renewer.check()
        # The same pinned context now verifies the new address.
        assert _get(https_port, "/healthz", context)[0] == 200


# -- GET /connect -----------------------------------------------------------------


@pytest.fixture
def public_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    def set_url(url: str) -> None:
        monkeypatch.setenv("PURSER_PUBLIC_URL", url)
        purser.config.get_settings.cache_clear()

    yield set_url
    monkeypatch.delenv("PURSER_PUBLIC_URL", raising=False)
    purser.config.get_settings.cache_clear()


class TestConnectRoute:
    @pytest.fixture(autouse=True)
    def serving(self) -> None:
        _serving()

    def test_a_signed_in_person_reads_the_link(
        self, admin_client: TestClient, migrated_engine: Engine, public_url: Any
    ) -> None:
        public_url("http://192.168.1.20:8000")
        authority = _authority(migrated_engine)
        response = admin_client.get("/connect")
        assert response.status_code == 200, response.text
        assert response.json() == {
            "link": f"purser://connect?url=https://192.168.1.20:8443&fp={authority.fingerprint}",
            "url": "https://192.168.1.20:8443",
            "trust": "purser_ca",
            "fingerprint": authority.fingerprint,
        }

    def test_with_an_https_public_url_it_says_system_trust(
        self, admin_client: TestClient, public_url: Any
    ) -> None:
        public_url("https://purser.example.com")
        body = admin_client.get("/connect").json()
        assert body["trust"] == "system" and body["fingerprint"] is None

    def test_an_api_token_is_refused(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        _authority(migrated_engine)
        token = admin_client.post("/tokens", json={"name": "agent", "scopes": ["read"]}).json()
        response = admin_client.get(
            "/connect",
            headers={"Authorization": f"Bearer {token['token']}"},
        )
        assert response.status_code == 403
        assert "API token" in response.json()["detail"]

    def test_before_the_first_start_it_says_to_restart(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        _no_authority(migrated_engine)
        response = admin_client.get("/connect")
        assert response.status_code == 503
        assert "purser serve" in response.json()["detail"]

    def test_with_https_off_it_says_so(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch, public_url: Any
    ) -> None:
        monkeypatch.setenv("PURSER_HTTPS_PORT", "0")
        public_url("http://192.168.1.20:8000")
        response = admin_client.get("/connect")
        assert response.status_code == 503
        assert "PURSER_HTTPS_PORT=0" in response.json()["detail"]

    def test_a_port_not_served_is_reported_not_linked(
        self, admin_client: TestClient, migrated_engine: Engine, public_url: Any
    ) -> None:
        """#1350 review: a failed HTTPS port is never hidden behind a link."""
        public_url("http://192.168.1.20:8000")
        _authority(migrated_engine)
        tls.set_https_status("failed", "[Errno 98] Address already in use")
        response = admin_client.get("/connect")
        assert response.status_code == 503
        assert "Address already in use" in response.json()["detail"]
        # Behind the operator's https the port is not needed.
        public_url("https://purser.example.com")
        assert admin_client.get("/connect").json()["trust"] == "system"

    def test_signed_out_it_needs_credentials(self, client: TestClient, clean_db: None) -> None:
        assert client.get("/connect").status_code == 401


def _pair_configs(
    migrated_engine: Engine, https_port: int | None = None
) -> tuple[uvicorn.Config, uvicorn.Config, tls.Renewer]:
    authority = _authority(migrated_engine)
    issued = tls.issue_server_certificate(authority, ("127.0.0.1", "localhost"))
    renewer = tls.Renewer(
        issued, names=lambda: ("127.0.0.1", "localhost"), authority=lambda: authority
    )
    http, https = servers.configs(
        renewer,
        https_port=https_port or _free_port(),
        app=lambda: _hello,
        factory=True,
        host="127.0.0.1",
        port=_free_port(),
        log_config=None,
        lifespan="off",
    )
    return http, https, renewer


class TestServing:
    def test_sigterm_stops_both_ports_https_first_and_is_handed_back(
        self, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Like uvicorn alone: a SIGTERM shuts both servers down gracefully,
        the HTTPS one first (the HTTP one owns the app's lifespan), the
        handlers in place before are restored, and the signal is returned for
        ``purser serve`` to raise again once it has cleaned up."""
        http, https, _ = _pair_configs(migrated_engine)
        order: list[tuple[int, bool]] = []
        shutdown = servers._Server.shutdown
        pair: list[uvicorn.Server] = []

        async def recorded(self: uvicorn.Server, sockets: Any = None) -> None:
            # Whether HTTP still accepts new connections at this point.
            order.append((self.config.port, any(s.is_serving() for s in pair[0].servers)))
            await shutdown(self, sockets)

        def on_start(started: list[uvicorn.Server]) -> None:
            pair.extend(started)
            assert tls.https_status().state == "serving"
            signal.raise_signal(signal.SIGTERM)

        monkeypatch.setattr(servers._Server, "shutdown", recorded)
        before = signal.getsignal(signal.SIGTERM)
        caught = asyncio.run(servers.serve_pair(http, https, started=on_start))
        assert caught == [signal.SIGTERM]
        assert signal.getsignal(signal.SIGTERM) == before
        # HTTPS drains first, with HTTP already taking no new connection.
        assert order == [(https.port, False), (http.port, False)]
        assert tls.https_status().state == "off"

    def test_an_https_port_that_cannot_bind_leaves_http_serving(
        self, migrated_engine: Engine
    ) -> None:
        """uvicorn ends the process on a bind error; the HTTPS port's must
        not take the HTTP port down with it (#1350 review)."""
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            http, https, _ = _pair_configs(migrated_engine, https_port=taken.getsockname()[1])
            running: list[uvicorn.Server] = []
            ready = threading.Event()

            def on_start(pair: list[uvicorn.Server]) -> None:
                running.extend(pair)
                ready.set()

            thread = threading.Thread(
                target=lambda: asyncio.run(servers.serve_pair(http, https, started=on_start)),
                daemon=True,
            )
            thread.start()
            try:
                assert ready.wait(30), "HTTP did not start"
                assert not running[1].started
                status_now = tls.https_status()
                assert status_now.state == "failed"
                assert "Address already in use" in (status_now.reason or ""), status_now
                with http_client(http.port) as conn:
                    conn.request("GET", "/")
                    assert conn.getresponse().status == 200
                assert thread.is_alive(), "the process stopped with the HTTPS port"
            finally:
                for server in running:
                    server.should_exit = True
                thread.join(15)
        assert not thread.is_alive()

    def test_without_https_http_serves_alone(self, migrated_engine: Engine) -> None:
        http, _, _ = _pair_configs(migrated_engine)
        started: list[int] = []

        def check(pair: list[uvicorn.Server]) -> None:
            started.append(len(pair))
            signal.raise_signal(signal.SIGTERM)

        assert asyncio.run(servers.serve_pair(http, None, started=check)) == [signal.SIGTERM]
        assert started == [1]

    @needs_chain
    def test_only_tls_1_3_is_offered(self, served: Any, migrated_engine: Engine) -> None:
        _, https_port, _ = served()
        context = _pinned_context(https_port, _stored_fingerprint())
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        with pytest.raises(ssl.SSLError):
            _get(https_port, "/healthz", context)


class TestPrepare:
    def test_port_zero_turns_https_off(self) -> None:
        assert tls.prepare(_settings(https_port=0)) is None
        assert tls.https_status() == tls.HttpsStatus("off", "PURSER_HTTPS_PORT=0")

    def test_an_inert_copy_serves_no_https(self) -> None:
        assert tls.prepare(_settings(inert=True)) is None

    def test_a_failure_is_logged_and_never_fatal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken() -> tls.Authority:
            raise RuntimeError("cannot decrypt")

        monkeypatch.setattr(tls, "_stored_authority", broken)
        assert tls.prepare(_settings()) is None
        assert tls.https_status().state == "failed"

    def test_prepared_when_on(self, migrated_engine: Engine) -> None:
        renewer = tls.prepare(_settings(public_url="http://192.168.1.20:8000"))
        assert renewer is not None and "192.168.1.20" in renewer.current.names
        assert renewer.context.minimum_version == ssl.TLSVersion.TLSv1_3
        assert renewer.context.options & ssl.OP_NO_RENEGOTIATION

    def test_the_https_port_cannot_be_the_http_port(self) -> None:
        with pytest.raises(ValueError, match="PURSER_HTTPS_PORT and PURSER_PORT are both 8000"):
            _settings(port=8000, https_port=8000)
        assert _settings(port=8000, https_port=0).https_port == 0

    def test_the_link_says_https_is_off(self) -> None:
        with pytest.raises(tls.HttpsOff):
            tls.connect_link(_settings(https_port=0), "sha256:" + "0" * 64)
        # Behind the operator's https, the port is not needed at all.
        out = tls.connect_link(_settings(https_port=0, public_url="https://p.example.com"), None)
        assert out.trust == "system"


class TestConnectLinkCommand:
    def test_checks_the_served_chain_then_prints_the_link_and_a_qr_code(
        self,
        served: Any,
        migrated_engine: Engine,
        public_url: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from typer.testing import CliRunner

        from purser import cli

        _, https_port, _ = served()
        monkeypatch.setenv("PURSER_HTTPS_PORT", str(https_port))
        monkeypatch.setenv("PURSER_HTTPS_HOST_PORT", "8443")
        public_url("http://192.168.1.20:8000")
        fingerprint = _authority(migrated_engine).fingerprint
        result = CliRunner().invoke(cli.app, ["admin", "connect-link"])
        assert result.exit_code == 0, result.output
        assert f"Link:        purser://connect?url=https://192.168.1.20:8443&fp={fingerprint}" in (
            result.output
        )
        assert f"Fingerprint: {fingerprint}" in result.output
        assert "Checked: the HTTPS port on this machine serves" in result.output
        assert "\u2588" in result.output  # the QR code's blocks
        assert "--invert" in result.output
        inverted = CliRunner().invoke(cli.app, ["admin", "connect-link", "--invert"])
        assert inverted.exit_code == 0 and inverted.output != result.output
        plain = CliRunner().invoke(cli.app, ["admin", "connect-link", "--no-qr"])
        assert "\u2580" not in plain.output and "\u2588" not in plain.output

    def test_says_why_when_the_port_is_not_served(
        self, migrated_engine: Engine, public_url: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from typer.testing import CliRunner

        from purser import cli

        _authority(migrated_engine)
        monkeypatch.setenv("PURSER_HTTPS_PORT", str(_free_port()))
        public_url("http://192.168.1.20:8000")
        result = CliRunner().invoke(cli.app, ["admin", "connect-link"])
        assert result.exit_code == 1
        assert "no HTTPS answer at 127.0.0.1" in result.output
        assert "Link:" not in result.output

    def test_another_authority_is_refused(self, served: Any) -> None:
        _, https_port, _ = served()
        other = (
            tls._authority_certificate(tls._new_key(), now())
            .public_bytes(serialization.Encoding.PEM)
            .decode()
        )
        problem = tls.check_served("127.0.0.1", https_port, other)
        assert problem is not None and "did not sign" in problem

    def test_before_the_first_start_it_says_so(self, migrated_engine: Engine) -> None:
        from typer.testing import CliRunner

        from purser import cli

        _no_authority(migrated_engine)
        result = CliRunner().invoke(cli.app, ["admin", "connect-link"])
        assert result.exit_code == 1
        assert "start `purser serve` once" in result.output


async def _hello(scope: dict[str, Any], receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})

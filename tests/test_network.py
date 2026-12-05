"""PURSER_ALLOWED_HOSTS: the machine's other names (#633, decision 132).

Entries are exact names, because the MCP Host guard they feed exists to stop
DNS rebinding; a malformed list stops startup with a message that names the
entry. The guards themselves are tested in test_mcp_host_allowlist.py and
test_request_hardening.py.
"""

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from purser import network
from purser.config import Settings


class TestParse:
    def test_a_home_list_is_normalized(self) -> None:
        assert network.parse_allowed_hosts(" 192.0.2.10, HomeServer ,homeserver.local,") == (
            "192.0.2.10",
            "homeserver",
            "homeserver.local",
        )

    def test_repeats_and_blank_entries_are_dropped(self) -> None:
        assert network.parse_allowed_hosts("a,,A, a ,") == ("a",)
        assert network.parse_allowed_hosts("") == ()
        assert network.parse_allowed_hosts(" , ") == ()

    def test_a_port_is_kept(self) -> None:
        assert network.parse_allowed_hosts("homeserver:8010") == ("homeserver:8010",)

    def test_ipv6_is_bracketed(self) -> None:
        assert network.parse_allowed_hosts("[FE80::0:1]:8000,2001:db8::5") == (
            "[fe80::1]:8000",
            "[2001:db8::5]",
        )

    @pytest.mark.parametrize(
        ("raw", "why"),
        [
            ("*.local", "wildcard"),
            ("homeserver*", "wildcard"),
            ("home?erver", "wildcard"),
            ("http://homeserver", "leave out http://"),
            ("homeserver/mcp", "leave out http://"),
            ("user@homeserver", "leave out http://"),
            ("homeserver:0", "port"),
            ("homeserver:99999", "port"),
            ("homeserver:http", "port"),
            ("192.0.2.300", "not a valid IPv4"),
            ("home server", "not a host name"),
            ("-homeserver", "not a host name"),
            ("homeserver..local", "not a host name"),
            ("[homeserver]", "not a host name"),
            ("[::g]", "not a valid IPv6"),
            ("fe80::zz", "not a valid IPv6"),
        ],
    )
    def test_a_malformed_entry_is_refused_by_name(self, raw: str, why: str) -> None:
        with pytest.raises(ValueError) as caught:
            network.parse_allowed_hosts(f"homeserver,{raw}")
        message = str(caught.value)
        assert message.startswith("PURSER_ALLOWED_HOSTS:")
        assert repr(raw.lower()) in message
        assert why in message
        assert network.EXAMPLE in message


class TestDerived:
    def test_origins_take_the_public_port_unless_pinned(self) -> None:
        origins = network.allowed_origins(
            "http://192.0.2.10:8000", ("homeserver", "192.0.2.11:8010", "[fe80::1]")
        )
        assert origins == {
            "http://homeserver:8000",
            "https://homeserver:8000",
            "http://192.0.2.11:8010",
            "https://192.0.2.11:8010",
            "http://[fe80::1]:8000",
            "https://[fe80::1]:8000",
        }

    def test_default_ports_are_left_out(self) -> None:
        assert network.allowed_origins("https://purser.example.com", ("alias.example.com",)) == {
            "http://alias.example.com:443",
            "https://alias.example.com",
        }
        assert network.normalize_origin("HTTP://Box:80/") == "http://box"
        assert network.normalize_origin("null") == "null"

    @pytest.mark.parametrize(
        ("host", "accepted"),
        [
            ("192.0.2.10:8000", True),
            ("homeserver", True),
            ("HOMESERVER.LOCAL:9999", True),  # the guard compares names, not ports
            ("localhost:8000", True),
            ("127.0.0.1", True),
            ("[::1]:8000", True),
            ("otherbox:8000", False),
            ("homeserver.local.example.net", False),
            ("", False),
        ],
    )
    def test_accepts_matches_the_guard(self, host: str, accepted: bool) -> None:
        names = ("homeserver", "homeserver.local")
        assert network.accepts(host, "http://192.0.2.10:8000", names) is accepted


class TestStartup:
    def test_settings_parse_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PURSER_ALLOWED_HOSTS", "192.0.2.10,homeserver,homeserver.local")
        assert Settings().allowed_hosts == ("192.0.2.10", "homeserver", "homeserver.local")

    def test_unset_and_empty_mean_no_extra_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("PURSER_ALLOWED_HOSTS", raising=False)
        assert Settings().allowed_hosts == ()
        # Compose passes ${PURSER_ALLOWED_HOSTS:-}: an empty value.
        monkeypatch.setenv("PURSER_ALLOWED_HOSTS", "")
        assert Settings().allowed_hosts == ()

    def test_settings_refuse_a_wildcard(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PURSER_ALLOWED_HOSTS", "*.local")
        with pytest.raises(ValidationError, match="wildcard"):
            Settings()

    def test_a_role_command_stops_with_one_clear_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No traceback: an `error:` line naming the variable and the entry,
        before the encryption key, the database or the port is touched."""
        from purser import cli
        from purser.config import get_settings

        monkeypatch.setenv("PURSER_ALLOWED_HOSTS", "homeserver,http://homeserver.local")
        get_settings.cache_clear()
        try:
            result = CliRunner().invoke(cli.app, ["serve"])
        finally:
            monkeypatch.delenv("PURSER_ALLOWED_HOSTS")
            get_settings.cache_clear()
        assert result.exit_code == 1
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "error: PURSER_ALLOWED_HOSTS: 'http://homeserver.local'" in result.output
        assert "Traceback" not in result.output


class TestReachMode:
    """#632: how the install is reached, from what the deployment reports."""

    @pytest.mark.parametrize(
        ("public_url", "bind", "mode"),
        [
            ("http://localhost:8000", "127.0.0.1", "this_machine"),
            ("http://localhost:8000", "localhost", "this_machine"),
            ("http://localhost:8000", "::1", "this_machine"),
            ("http://192.0.2.10:8000", "0.0.0.0", "home_network"),
            ("http://192.0.2.10:8000", "192.0.2.10", "home_network"),
            ("http://192.0.2.10:8000", "[::]", "home_network"),
            # A proxy terminates TLS: Purser itself serves plain HTTP only.
            ("https://purser.example.com", "127.0.0.1", "reverse_proxy"),
            ("https://purser.example.com", None, "reverse_proxy"),
            # Nothing reported, or nothing readable: say so, never guess.
            ("http://localhost:8000", None, "unknown"),
            ("http://192.0.2.10:8000", "", "unknown"),
            ("http://192.0.2.10:8000", "eth0", "unknown"),
        ],
    )
    def test_modes(self, public_url: str, bind: str | None, mode: str) -> None:
        assert network.reach_mode(public_url, bind) == mode

    def test_a_local_public_url(self) -> None:
        assert network.public_url_is_local("http://localhost:8000")
        assert network.public_url_is_local("http://127.0.0.1:8010")
        assert not network.public_url_is_local("http://192.0.2.10:8000")

    def test_the_guide_link_follows_the_docs_setting(self) -> None:
        assert network.guide_url(None) == (
            network.DOCS_SITE + "/how-to/docker-compose/#reach-purser-from-other-machines"
        )
        assert network.guide_url("https://docs.example.com/purser/") == (
            "https://docs.example.com/purser/how-to/docker-compose/#reach-purser-from-other-machines"
        )
        assert network.proxy_guide_url("https://docs.example.com/purser/") == (
            "https://docs.example.com/purser/how-to/reverse-proxy/"
        )

    @pytest.mark.parametrize(
        ("bind", "where"),
        [
            ("127.0.0.1", "this_machine"),
            ("0.0.0.0", "home_network"),
            (None, "unknown"),
            ("eth0", "unknown"),
        ],
    )
    def test_where_the_port_is_published_ignores_the_public_url(
        self, bind: str | None, where: str
    ) -> None:
        """#771: with a proxy in front the mode is reverse_proxy, and the
        port's own reach is still worth reporting."""
        assert network.port_reach(bind) == where


class TestTrustedProxies:
    """#784: FORWARDED_ALLOW_IPS, uvicorn's own variable, is the only switch;
    unset or blank trusts no proxy."""

    @pytest.mark.parametrize("value", [None, "", "  "])
    def test_unset_or_blank_trusts_no_proxy(
        self, monkeypatch: pytest.MonkeyPatch, value: str | None
    ) -> None:
        if value is None:
            monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
        else:
            monkeypatch.setenv("FORWARDED_ALLOW_IPS", value)
        assert network.trusted_proxies() is None

    def test_a_value_is_passed_on_as_written(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", " 172.30.80.1,10.0.0.0/8 ")
        assert network.trusted_proxies() == "172.30.80.1,10.0.0.0/8"


class TestTrustsEveryone:
    """#784 review: values that believe every address are allowed, and said."""

    @pytest.mark.parametrize("value", ["*", " * ", "0.0.0.0/0", "::/0", "172.30.80.1, ::/0"])
    def test_every_address(self, value: str) -> None:
        assert network.trusts_everyone(value)

    @pytest.mark.parametrize(
        "value", [None, "172.30.80.1", "10.0.0.0/8", "127.0.0.1,::1", "not-an-address"]
    )
    def test_a_list_of_proxies(self, value: str | None) -> None:
        assert not network.trusts_everyone(value)


class TestForwardedSent:
    """Only X-Forwarded-For and X-Forwarded-Proto count: those are what
    FORWARDED_ALLOW_IPS changes."""

    def test_either_header(self) -> None:
        assert network.forwarded_sent("198.51.100.7", None)
        assert network.forwarded_sent(None, "https")

    def test_none_or_blank(self) -> None:
        assert not network.forwarded_sent(None, None)
        assert not network.forwarded_sent(" ", "")


class TestProxyReport:
    """#771: what one request shows of a reverse proxy. uvicorn replaces the
    client address from X-Forwarded-For only for a trusted peer, so a client
    address found in the header means the header was applied. With no
    trusted proxy at all (#784) nothing was applied."""

    @pytest.fixture(autouse=True)
    def some_proxy_trusted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", "172.30.80.10")

    def test_with_no_trusted_proxy_the_header_was_not_applied(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Even when the client address appears in it: a browser on the
        proxy's machine (both 127.0.0.1) is still the proxy talking."""
        monkeypatch.delenv("FORWARDED_ALLOW_IPS")
        for forwarded_for, client in (("198.51.100.7", "127.0.0.1"), ("127.0.0.1", "127.0.0.1")):
            report = network.proxy_report(forwarded_for, "https", None, client)
            assert report == network.ProxyReport(forwarded=True, trusted=False, address=client)

    def test_no_forwarded_headers_is_a_direct_request(self) -> None:
        report = network.proxy_report(None, None, None, "192.0.2.50")
        assert report == network.ProxyReport(forwarded=False, trusted=None, address=None)

    @pytest.mark.parametrize(
        ("forwarded_for", "client"),
        [
            ("198.51.100.7", "198.51.100.7"),
            ("198.51.100.7, 172.30.80.1", "198.51.100.7"),
            ("198.51.100.7:51234", "198.51.100.7"),
            ("[2001:db8::7]:51234", "2001:db8::7"),
            ("2001:DB8:0::7", "2001:db8::7"),
        ],
    )
    def test_a_client_address_from_the_header_means_it_was_trusted(
        self, forwarded_for: str, client: str
    ) -> None:
        report = network.proxy_report(forwarded_for, "https", None, client)
        assert report == network.ProxyReport(forwarded=True, trusted=True, address=None)

    def test_a_peer_off_the_list_is_untrusted_even_when_the_header_names_it(self) -> None:
        """#784 review: the list names 172.30.80.1, the proxy really connects
        from 127.0.0.1 and the admin browses on that machine, so the header
        carries 127.0.0.1 too. The peer's own check decides, not the match."""
        report = network.proxy_report("127.0.0.1", "https", None, "127.0.0.1", False)
        assert report == network.ProxyReport(forwarded=True, trusted=False, address="127.0.0.1")
        report = network.proxy_report("198.51.100.7", "https", None, "198.51.100.7", True)
        assert report == network.ProxyReport(forwarded=True, trusted=True, address=None)

    def test_a_client_address_not_in_the_header_is_the_proxy_itself(self) -> None:
        report = network.proxy_report("198.51.100.7", "https", None, "172.30.80.1")
        assert report == network.ProxyReport(forwarded=True, trusted=False, address="172.30.80.1")

    @pytest.mark.parametrize(
        ("forwarded_for", "proto", "forwarded"),
        [
            (None, "https", None),
            (None, None, "for=198.51.100.7;proto=https"),
            (" , ", "https", None),
        ],
    )
    def test_without_a_client_address_to_compare_it_does_not_guess(
        self, forwarded_for: str | None, proto: str | None, forwarded: str | None
    ) -> None:
        report = network.proxy_report(forwarded_for, proto, forwarded, "172.30.80.1")
        assert report == network.ProxyReport(forwarded=True, trusted=None, address=None)

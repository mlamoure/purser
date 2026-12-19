"""The names Purser answers to (#633, decision 132) and how it is reached (#632, #771).

``PURSER_PUBLIC_URL`` is the one address Purser gives out: connection steps,
links and the OIDC callback use it. ``PURSER_ALLOWED_HOSTS`` lists the other
names the same machine is reached by on a home network (its IP address, its
short host name, ``<name>.local``): the MCP endpoint's Host/Origin guard and
the admin's cross-site check accept them as well, but nothing links to them.

Every entry is an exact host name or IP address, optionally with ``:port``.
Wildcards are refused: the Host guard exists to stop DNS rebinding, in which
a page on an attacker's name is pointed at this machine, and a pattern would
let such a name through. This module only parses and derives; the guards
themselves are FastMCP's (``purser/mcp/mount.py``) and ``admin.auth``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from typing import Literal
from urllib.parse import urlsplit

SETTING = "PURSER_ALLOWED_HOSTS"
EXAMPLE = "192.168.1.20,homeserver,homeserver.local"

# One DNS label. Underscores are tolerated: some home routers hand them out,
# and browsers send them.
_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_BRACKETED = re.compile(r"\[([0-9a-f:.]+)\](?::([0-9]+))?")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _refuse(entry: str, why: str) -> ValueError:
    return ValueError(
        f"{SETTING}: {entry!r} {why}. List exact host names or IP addresses separated "
        f"by commas, for example {EXAMPLE}."
    )


def _port(entry: str, text: str) -> int:
    if not text.isdigit() or not 0 < int(text) < 65536:
        raise _refuse(entry, "has a port that is not a number from 1 to 65535")
    return int(text)


def _name(entry: str, text: str) -> str:
    """A host name or an IPv4 address, lowercased; refuses anything else."""
    if len(text) > 253 or not all(_LABEL.fullmatch(label) for label in text.split(".")):
        raise _refuse(entry, "is not a host name or IP address")
    if all(label.isdigit() for label in text.split(".")):
        try:
            return str(IPv4Address(text))
        except ValueError:
            raise _refuse(entry, "is not a valid IPv4 address") from None
    return text


def parse_entry(raw: str) -> tuple[str, int | None]:
    """One entry as (host, port): an IPv6 address comes back in brackets, the
    way it appears in a Host header and an origin."""
    entry = raw.strip().lower()
    if any(c in entry for c in "*?"):
        raise _refuse(entry, "is a wildcard, and only exact names keep the DNS-rebinding check")
    if "/" in entry or "@" in entry:
        raise _refuse(entry, "is not a bare host name (leave out http:// and any path)")
    if bracketed := _BRACKETED.fullmatch(entry):
        try:
            address = IPv6Address(bracketed.group(1))
        except ValueError:
            raise _refuse(entry, "is not a valid IPv6 address") from None
        port = _port(entry, bracketed.group(2)) if bracketed.group(2) else None
        return f"[{address.compressed}]", port
    if entry.count(":") > 1:
        try:
            return f"[{IPv6Address(entry).compressed}]", None
        except ValueError:
            why = "is not a valid IPv6 address (write it as [address]:port)"
            raise _refuse(entry, why) from None
    host, colon, port_text = entry.partition(":")
    return _name(entry, host), (_port(entry, port_text) if colon else None)


def parse_allowed_hosts(raw: str) -> tuple[str, ...]:
    """The setting's entries, normalized and without repeats: ``host`` or
    ``host:port``. Blank entries (a trailing comma) are skipped; anything
    else that is not an exact name raises ``ValueError`` naming the entry."""
    out: dict[str, None] = {}
    for item in raw.split(","):
        if not item.strip():
            continue
        host, port = parse_entry(item)
        out[f"{host}:{port}" if port else host] = None
    return tuple(out)


def host_of(netloc: str) -> str:
    """The host part of a Host header or entry, lowercased, without its port
    (IPv6 keeps its brackets). Never raises: a malformed value comes back as
    written, and simply matches nothing."""
    text = netloc.strip().lower()
    if text.startswith("["):
        end = text.find("]")
        return text[: end + 1] if end != -1 else text
    if text.count(":") == 1:
        return text.rsplit(":", 1)[0]
    return text


def is_loopback(host: str) -> bool:
    """Whether a host (no port; IPv6 bracketed or bare) names this machine."""
    bare = host.strip("[]").lower()
    if bare == "localhost":
        return True
    try:
        return ip_address(bare).is_loopback
    except ValueError:
        return False


def normalize_origin(url: str) -> str:
    """``scheme://host[:port]``, lowercased, the default port left out, so
    two spellings of one origin compare equal. A value that is not an origin
    (``null``, garbage) comes back lowercased and matches nothing real."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return url.strip().lower()
    scheme = parts.scheme.lower()
    if not scheme or not parts.hostname:
        return url.strip().lower()
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    if port is None or port == _DEFAULT_PORTS.get(scheme):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def public_port(public_url: str) -> int:
    """The port PURSER_PUBLIC_URL names, or its scheme's default."""
    parts = urlsplit(public_url)
    return parts.port or _DEFAULT_PORTS.get(parts.scheme.lower(), 80)


def allowed_origins(public_url: str, entries: tuple[str, ...]) -> set[str]:
    """The browser origins of the allowed names: each on the port written
    with it, else on PURSER_PUBLIC_URL's port, by http or https (Purser
    serves one of them on that port; nothing else can serve the other)."""
    default = public_port(public_url)
    origins: set[str] = set()
    for entry in entries:
        host, port = parse_entry(entry)
        for scheme in ("http", "https"):
            origins.add(normalize_origin(f"{scheme}://{host}:{port or default}"))
    return origins


def accepted_hosts(public_url: str, entries: tuple[str, ...]) -> set[str]:
    """The host names (no ports) agents may address: PURSER_PUBLIC_URL's host
    and the allowed names. Loopback names are accepted separately."""
    hosts = {host_of(entry) for entry in entries}
    public = urlsplit(public_url).hostname
    if public:
        hosts.add(f"[{public.lower()}]" if ":" in public else public.lower())
    return hosts


def accepts(host_header: str, public_url: str, entries: tuple[str, ...]) -> bool:
    """Whether an agent addressing ``host_header`` gets past the MCP Host
    guard: the public host, an allowed name or a loopback name, on any port,
    as FastMCP's guard compares them."""
    host = host_of(host_header)
    return is_loopback(host) or host in accepted_hosts(public_url, entries)


# -- How the install is reached (#632) -------------------------------------

Reach = Literal["this_machine", "home_network", "reverse_proxy", "unknown"]
PortReach = Literal["this_machine", "home_network", "unknown"]


def port_reach(bind_address: str | None) -> PortReach:
    """Where Purser's own port is published, from what the deployment says.

    - ``unknown``: the deployment does not report the address it publishes
      Purser's port on (Compose passes PURSER_BIND_ADDRESS; a custom
      deployment may not), or reports something unreadable. Never guessed.
    - ``this_machine``: the port is published on a loopback address.
    - ``home_network``: on any other address (``0.0.0.0``, a LAN address).

    The app runs inside a container and cannot see the host's port
    publishing itself, which is why the deployment has to say."""
    bind = (bind_address or "").strip()
    if not bind:
        return "unknown"
    if bind.lower() == "localhost":
        return "this_machine"
    try:
        address = ip_address(bind.strip("[]"))
    except ValueError:
        return "unknown"
    return "this_machine" if address.is_loopback else "home_network"


def reach_mode(public_url: str, bind_address: str | None) -> Reach:
    """How people and agents reach this Purser, from what the deployment says.

    ``reverse_proxy``: PURSER_PUBLIC_URL is https. Purser serves browsers and
    agents plain HTTP only (its own HTTPS port is for native clients, #1332),
    so something in front of it terminates TLS; who can reach that
    address is the proxy's business. Otherwise where the port is published
    (``port_reach``): ``this_machine``, ``home_network`` or ``unknown``."""
    if urlsplit(public_url).scheme.lower() == "https":
        return "reverse_proxy"
    return port_reach(bind_address)


# -- Which proxy's forwarded headers are believed (#784, decision 163) -------

TRUST_SETTING = "FORWARDED_ALLOW_IPS"


def trusted_proxies() -> str | None:
    """The proxies whose forwarded headers Purser applies, as the operator
    wrote them in ``FORWARDED_ALLOW_IPS`` (uvicorn's own variable and syntax:
    addresses, networks, ``*``); ``None`` when it is unset or blank.

    Read from the process environment, as uvicorn reads it, so a value set
    for uvicorn means the same here. ``None`` means no proxy is trusted:
    uvicorn's own default, which believes ``X-Forwarded-For`` from 127.0.0.1
    and ::1, let a caller on loopback choose its own throttle key with each
    request (#784)."""
    value = os.environ.get(TRUST_SETTING, "").strip()
    return value or None


def trusts_everyone(value: str | None) -> bool:
    """Whether a ``FORWARDED_ALLOW_IPS`` value believes every address: ``*``
    (uvicorn's "trust everything"), or a network of prefix length 0
    (``0.0.0.0/0``, ``::/0``). Any client can then choose the address the
    sign-in and setup-code throttles count and the audit log records, which
    is the #784 hole. Allowed, since a person may mean it, but said."""
    if value is None:
        return False
    if value.strip() == "*":
        return True
    for entry in value.split(","):
        try:
            if ip_network(entry.strip(), strict=False).prefixlen == 0:
                return True
        except ValueError:
            continue
    return False


def forwarded_sent(forwarded_for: str | None, forwarded_proto: str | None) -> bool:
    """Whether a request carried ``X-Forwarded-For`` or ``X-Forwarded-Proto``,
    the two headers ``FORWARDED_ALLOW_IPS`` decides about. The RFC 7239
    ``Forwarded`` header is left out: it is never applied, so setting the
    variable would not change what Purser sees."""
    return bool((forwarded_for or "").strip() or (forwarded_proto or "").strip())


# -- A reverse proxy in front, as one request shows it (#771) ----------------


@dataclass(frozen=True)
class ProxyReport:
    """What one request says about a proxy in front of Purser.

    ``forwarded``: the request carried a proxy's forwarded headers.
    ``trusted``: whether the server applied them (only for a peer listed in
    FORWARDED_ALLOW_IPS, and for none while it is unset, #784); ``None``
    when the request does not tell.
    ``address``: the address the proxy connected from when its headers were
    not applied, which is the value FORWARDED_ALLOW_IPS needs."""

    forwarded: bool
    trusted: bool | None
    address: str | None


def _forwarded_host(entry: str) -> str:
    """One X-Forwarded-For entry without its port, lowercased: ``1.2.3.4:5``,
    ``[::1]:5`` and a bare IPv6 address all come back as the address."""
    text = entry.strip().strip('"').lower()
    if text.startswith("["):
        return text[1 : text.find("]")] if "]" in text else text[1:]
    if text.count(":") == 1:
        return text.split(":", 1)[0]
    return text


def _same_address(a: str, b: str) -> bool:
    try:
        return ip_address(a) == ip_address(b)
    except ValueError:
        return a == b


def proxy_report(
    forwarded_for: str | None,
    forwarded_proto: str | None,
    forwarded: str | None,
    client_host: str | None,
    peer_trusted: bool | None = None,
) -> ProxyReport:
    """Read one request's forwarded headers against the client address the
    server settled on.

    ``peer_trusted`` is what ``ForwardedHeaders`` recorded before applying
    anything: whether the connecting peer is on the FORWARDED_ALLOW_IPS list
    (False whenever the list is unset, #784). When it is known it decides,
    because a client address found in X-Forwarded-For proves nothing: a
    browser on the proxy's own machine puts the peer's own address there.
    Without it (a caller outside the app), a client address that appears in
    the header is read as applied and one that does not as the proxy itself.
    A proxy that sends no X-Forwarded-For leaves nothing to compare."""
    entries = [_forwarded_host(e) for e in (forwarded_for or "").split(",") if e.strip()]
    seen = bool(entries or (forwarded_proto or "").strip() or (forwarded or "").strip())
    if not seen:
        return ProxyReport(forwarded=False, trusted=None, address=None)
    client = (client_host or "").strip().lower()
    if not entries or not client:
        return ProxyReport(forwarded=True, trusted=None, address=None)
    if peer_trusted is None and trusted_proxies() is None:
        peer_trusted = False
    if peer_trusted is not None:
        # Not applied, so the client address is the peer's own.
        return ProxyReport(
            forwarded=True,
            trusted=peer_trusted,
            address=None if peer_trusted else client,
        )
    if any(_same_address(client, entry) for entry in entries):
        return ProxyReport(forwarded=True, trusted=True, address=None)
    return ProxyReport(forwarded=True, trusted=False, address=client)


def public_url_is_local(public_url: str) -> bool:
    """Whether PURSER_PUBLIC_URL names this machine only (localhost): agents
    on other machines are then refused unless they use an allowed name."""
    host = urlsplit(public_url).hostname or ""
    return is_loopback(host)


# The published docs site; PURSER_DOCS_URL points at another copy.
DOCS_SITE = "https://mlamoure.github.io/purser"
GUIDE_SECTION = "/how-to/docker-compose/#reach-purser-from-other-machines"


PROXY_GUIDE = "/how-to/reverse-proxy/"
FORGOT_PASSWORD = "/how-to/forgot-password/"
# The SPA page where a reset code is redeemed (#785).
RESET_PAGE = "/reset-password"


def guide_url(docs_url: str | None) -> str:
    """The how-to section on reaching Purser from other machines, on the
    configured docs site."""
    return f"{(docs_url or DOCS_SITE).rstrip('/')}{GUIDE_SECTION}"


def proxy_guide_url(docs_url: str | None) -> str:
    """The reverse proxy how-to, on the configured docs site."""
    return f"{(docs_url or DOCS_SITE).rstrip('/')}{PROXY_GUIDE}"


def forgot_password_url(docs_url: str | None) -> str:
    """The "Forgot your password" how-to, on the configured docs site (#785)."""
    return f"{(docs_url or DOCS_SITE).rstrip('/')}{FORGOT_PASSWORD}"


def reset_page_url(public_url: str) -> str:
    """Purser's own page where a reset code and a new password are entered."""
    return f"{public_url.rstrip('/')}{RESET_PAGE}"


# -- Where MCP event webhooks may go (#721, decision 150) --------------------

CALLBACK_SETTING = "PURSER_EVENT_CALLBACK_ORIGINS"
CALLBACK_EXAMPLE = "https://agent-gateway.example.com,https://192.168.1.30:8443"


def parse_callback_origin(raw: str) -> str:
    """One allowed callback origin, normalized to ``https://host[:port]``
    (the default port left out, so two spellings compare equal). Refuses
    anything that is not exactly an https origin: no path, query, fragment,
    credentials or wildcard. ``ValueError`` names the entry."""
    entry = raw.strip()
    try:
        parts = urlsplit(entry)
        port = parts.port
    except ValueError:
        raise ValueError(f"{CALLBACK_SETTING}: {entry!r} has an invalid port") from None
    why = None
    if parts.scheme.lower() != "https":
        why = "is not an https origin (MCP event webhooks are delivered over https only)"
    elif not parts.hostname:
        why = "names no host"
    elif any(c in entry for c in "*?"):
        why = "is a wildcard; list exact origins"
    elif parts.username is not None or parts.password is not None:
        why = "carries credentials"
    elif parts.path not in ("", "/") or parts.query or parts.fragment:
        why = "has a path, query or fragment; list the origin only (scheme, host and port)"
    if why is not None:
        raise ValueError(
            f"{CALLBACK_SETTING}: {entry!r} {why}. List https origins separated by commas, "
            f"for example {CALLBACK_EXAMPLE}."
        )
    del port  # validated above; normalize_origin re-reads it
    return normalize_origin(entry.rstrip("/"))


def parse_callback_origins(raw: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """The setting's origins, normalized and without repeats. Accepts the
    environment's comma-separated string or a list (the runtime setting)."""
    items = raw.split(",") if isinstance(raw, str) else [str(item) for item in raw]
    out: dict[str, None] = {}
    for item in items:
        if item.strip():
            out[parse_callback_origin(item)] = None
    return tuple(out)


def callback_origin(url: str) -> str | None:
    """The origin a callback URL delivers to, or None when the URL is not an
    absolute https URL without credentials or a fragment (spec: a callback
    must be https)."""
    try:
        parts = urlsplit(url.strip())
        parts.port  # noqa: B018 - raises on a malformed port
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None or parts.fragment:
        return None
    return normalize_origin(url)

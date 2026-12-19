"""What a native client does with Purser's "Connect a device" link (#1332).

The drills use it to check the HTTPS port as a client would: read the link,
connect, find the certificate in the served chain whose SHA-256 is the
link's fingerprint, trust that authority alone, check the server's name, and
make a request. A client with no pin (the system's trust) must be refused.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import socket
import ssl
from typing import Any
from urllib.parse import urlsplit


def _chain(address: tuple[str, int], server_name: str) -> list[bytes]:
    unverified = ssl.create_default_context()
    unverified.check_hostname = False
    unverified.verify_mode = ssl.CERT_NONE
    with (
        socket.create_connection(address, timeout=10) as raw,
        unverified.wrap_socket(raw, server_hostname=server_name) as tls,
    ):
        return list(tls.get_unverified_chain())  # Python 3.13+


def _get(address: tuple[str, int], server_name: str, context: ssl.SSLContext, path: str) -> Any:
    conn = http.client.HTTPSConnection(server_name, address[1], timeout=10, context=context)
    # Connect to `address` (a port-forward, say) while the TLS name stays the
    # one the link names.
    conn.sock = context.wrap_socket(
        socket.create_connection(address, timeout=10), server_hostname=server_name
    )
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"GET {path} over HTTPS answered {response.status}")
        return json.loads(response.read())
    finally:
        conn.close()


def pinned_get(
    link: dict[str, Any], via: tuple[str, int] | None = None, path: str = "/healthz"
) -> Any:
    """GET ``path`` on the link's HTTPS address, trusting only the authority
    the link pins. ``via`` sends the connection elsewhere (a port-forward)
    while the name checked stays the link's host."""
    url = urlsplit(link["url"])
    server_name = url.hostname or ""
    address = via or (server_name, url.port or 443)
    if link["trust"] != "purser_ca" or not str(link.get("fingerprint", "")).startswith("sha256:"):
        raise RuntimeError(f"the link pins no certificate authority: {link}")
    if f"fp={link['fingerprint']}" not in link["link"] or not link["link"].startswith(
        "purser://connect?"
    ):
        raise RuntimeError(f"the link does not carry its fingerprint: {link['link']}")
    pinned = [
        der
        for der in _chain(address, server_name)
        if "sha256:" + hashlib.sha256(der).hexdigest() == link["fingerprint"]
    ]
    if not pinned:
        raise RuntimeError("the served chain does not carry the authority the link names")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(pinned[0]))
    return _get(address, server_name, context, path)


def unpinned_refused(link: dict[str, Any], via: tuple[str, int] | None = None) -> bool:
    """Whether a client using only the system's trust is refused, as it must
    be on Purser's own certificate."""
    url = urlsplit(link["url"])
    server_name = url.hostname or ""
    address = via or (server_name, url.port or 443)
    try:
        _get(address, server_name, ssl.create_default_context(), "/healthz")
    except ssl.SSLCertVerificationError:
        return True
    return False

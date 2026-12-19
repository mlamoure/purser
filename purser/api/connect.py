"""Connect a device (#1332, decision 363): the link a native client pairs with."""

from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from purser import tls
from purser.admin.auth import SESSION_ONLY, ReadToken
from purser.api.disclosure import NOTHING, disclose
from purser.config import get_settings
from purser.db import DbSession
from purser.live.topics import not_live

router = APIRouter(tags=["devices"])


class ConnectLinkOut(BaseModel):
    link: str = Field(
        description="The purser://connect link, also shown as a QR code: "
        "`url` and either `fp` (the certificate authority to pin) or `trust=system`."
    )
    url: str = Field(description="The HTTPS address a native client connects to.")
    trust: Literal["purser_ca", "system"] = Field(
        description="`purser_ca`: the client trusts only the certificate authority whose "
        "fingerprint is `fingerprint`. `system`: PURSER_PUBLIC_URL is already https, and the "
        "client checks the certificate against the system's trusted authorities."
    )
    fingerprint: str | None = Field(
        description="`sha256:` and the hex SHA-256 of Purser's certificate authority "
        "(its DER encoding); null with `trust` `system`."
    )


@router.get("/connect", dependencies=[disclose(NOTHING)])
# Not live (#1331): the answer is the state of the process serving this
# request (its HTTPS port), which no change event announces.
@not_live("depends on the request")
def connect_link(token: ReadToken, session: DbSession) -> ConnectLinkOut:
    """The "Connect a device" link for a native Purser client: Purser's HTTPS
    address and the fingerprint of Purser's own certificate authority, which
    the client pins for this server (or, when PURSER_PUBLIC_URL is already
    https, an instruction to use the system's trust). Pairing is a person's
    act, done from Purser's own page, so an API token is refused: the link
    reaches a device from the person's screen, never through an agent. It
    carries no secret; signing in still happens on the device. 503, with the
    reason, while this process does not serve its HTTPS port (turned off, an
    inert copy, or a failure at start)."""
    if token.kind != "session":
        raise HTTPException(status.HTTP_403_FORBIDDEN, SESSION_ONLY)
    try:
        out = tls.connect_link(get_settings(), tls.stored_fingerprint(session))
    except tls.HttpsOff:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "HTTPS for the Purser apps is turned off on this Purser (PURSER_HTTPS_PORT=0), so "
            "there is nothing to connect a device to. Set it to a port, for example 8443, and "
            "restart Purser.",
        ) from None
    except LookupError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Purser has not created its certificate authority yet: it does so when "
            "`purser serve` starts. Restart Purser and try again.",
        ) from None
    status_now = tls.https_status()
    if out.trust == "purser_ca" and status_now.state != "serving":
        # Never a link to a port that is not there (#1350 review).
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Purser is not serving HTTPS for the Purser apps: {status_now.reason}. "
            "Purser's log says more (`https port not served`); fix it and restart Purser.",
        )
    return ConnectLinkOut(link=out.link, url=out.url, trust=out.trust, fingerprint=out.fingerprint)

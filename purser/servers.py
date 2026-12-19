"""``purser serve``'s two listeners (#1332, decision 362).

One app, one event loop, two uvicorn servers: plain HTTP on PURSER_PORT,
unchanged for browsers and agents, and HTTPS on PURSER_HTTPS_PORT for native
clients, with the certificate ``purser.tls`` issues. Sharing the app keeps
one process state (the live socket's listener, the sign-in throttles) for
both ports, so a change made over one is seen live over the other.

The app's lifespan (the MCP session manager, the live listener) runs once, in
the HTTP server; the HTTPS server starts only after it has, so no request on
either port meets a half-started app, and stops before it. Signals are handled
here rather than by each server: SIGINT or SIGTERM stops both, and is
re-raised once both have shut down, as uvicorn does for one server. The HTTPS
port fails soft: a bind error or any other failure there is logged and HTTP
keeps serving. PURSER_HTTPS_PORT=0 turns it off.

Several processes (#1435, decision 376): with PURSER_SERVE_PROCESSES above 1,
``purser serve`` binds both ports once and ``supervise`` starts that many
child processes, each serving both listening sockets with its own app, event
loop and server certificate; the kernel hands each new connection to a child
that is free to accept it. Each child is the single-process ``run`` above on
pre-bound sockets.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from multiprocessing.connection import wait
from types import FrameType
from typing import Any

import uvicorn

from purser.logging import get_logger
from purser.tls import (
    HTTPS_SETTING,
    NO_NATIVE_CLIENTS,
    Renewer,
    https_status,
    set_https_status,
)

log = get_logger(__name__)

_SIGNALS = (signal.SIGINT, signal.SIGTERM)


class _Server(uvicorn.Server):
    """A uvicorn server that leaves signals to ``serve_pair``."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def configs(
    renewer: Renewer, *, https_port: int, **options: Any
) -> tuple[uvicorn.Config, uvicorn.Config]:
    """The two servers' configurations from uvicorn's options for the HTTP
    one. ``options["app"]`` must give the same app to both: a factory that
    returns one instance (``functools.cache``, with ``factory=True``), so
    each server builds it inside the event loop as ``uvicorn.run`` did. The
    HTTPS server serves the renewer's context and leaves the lifespan to the
    HTTP one."""
    http = uvicorn.Config(**options)
    https = uvicorn.Config(
        **{
            **options,
            "port": https_port,
            "lifespan": "off",
            "ssl_context_factory": lambda _config, _default: renewer.context,
        }
    )
    return http, https


def _https_failed(port: int, reason: str) -> None:
    set_https_status("failed", reason)
    log.error(
        "https port not served",
        setting=HTTPS_SETTING,
        port=port,
        reason=reason,
        consequence=NO_NATIVE_CLIENTS + "; the HTTP port serves as usual",
        fix=f"free the port, or set {HTTPS_SETTING} to another (0 turns it off), and restart",
    )


def _bind(host: str, port: int) -> socket.socket:
    """The HTTPS port's listening socket, bound here rather than by uvicorn:
    uvicorn ends the process on a bind error, and the error itself (address
    in use, say) is what the log should name (#1350 review)."""
    family, kind, proto, _, address = socket.getaddrinfo(
        host or None, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
    )[0]
    sock = socket.socket(family, kind, proto)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(address)
    except OSError:
        sock.close()
        raise
    return sock


async def _serve_https(server: uvicorn.Server, sock: socket.socket) -> None:
    """The HTTPS server on its bound socket, failing soft: nothing about the
    HTTPS port may take the HTTP port that browsers and agents use down with
    it. uvicorn's ``sys.exit`` on a startup failure is caught here."""
    port = server.config.port
    try:
        await server.serve(sockets=[sock])
    except (Exception, SystemExit) as exc:
        _https_failed(port, f"{type(exc).__name__}: {exc}")
    finally:
        sock.close()


def _stop_accepting(server: uvicorn.Server) -> None:
    """Close a server's listening sockets now; its open connections, and its
    lifespan, are shut down later as usual."""
    for listener in getattr(server, "servers", []):
        listener.close()


async def serve_pair(
    http: uvicorn.Config,
    https: uvicorn.Config | None,
    renewer: Renewer | None = None,
    *,
    started: Callable[[list[uvicorn.Server]], None] | None = None,
    http_socket: socket.socket | None = None,
    https_socket: socket.socket | None = None,
) -> list[int]:
    """Serve until a signal arrives or the HTTP server stops; the signals
    caught, for the caller to re-raise after cleaning up. ``https`` None
    serves HTTP alone. The HTTPS server starts after the HTTP one (which runs
    the lifespan) and stops before it, so no request on it meets an app
    starting up or shutting down. A failure of the HTTPS server is logged
    and leaves HTTP serving. ``started`` is called with the servers once
    they listen (a test stops them through it). ``http_socket`` and
    ``https_socket`` are listening sockets a parent process bound for
    several serve processes (``supervise``); without them each server binds
    its own port."""
    servers = [_Server(http)] + ([_Server(https)] if https is not None else [])
    caught: list[int] = []
    stopping = False

    def handle(sig: int, frame: FrameType | None) -> None:
        nonlocal stopping
        caught.append(sig)
        if stopping:  # a second signal: hurry, as uvicorn does
            for server in servers:
                server.handle_exit(sig, frame)
        stopping = True

    originals = {}
    if threading.current_thread() is threading.main_thread():
        originals = {sig: signal.signal(sig, handle) for sig in _SIGNALS}
    http_task = asyncio.create_task(
        servers[0].serve(sockets=[http_socket] if http_socket is not None else None)
    )
    https_task: asyncio.Task[None] | None = None
    renew_task: asyncio.Task[None] | None = None
    try:
        while not servers[0].started and not http_task.done():
            await asyncio.sleep(0.05)
        if https is not None and servers[0].started and not stopping:
            try:
                sock = https_socket if https_socket is not None else _bind(https.host, https.port)
            except OSError as exc:
                _https_failed(https.port, str(exc))
            else:
                https_task = asyncio.create_task(_serve_https(servers[1], sock))
                while not servers[1].started and not https_task.done():
                    await asyncio.sleep(0.05)
                if servers[1].started:
                    set_https_status("serving")
                    if renewer is not None:
                        renew_task = asyncio.create_task(renewer.run())
        if started is not None and servers[0].started:
            started(list(servers))
        while not stopping and not http_task.done():
            await asyncio.sleep(0.1)
    finally:
        # HTTP takes no new connection from here, while HTTPS drains: the
        # HTTP server owns the lifespan, so it shuts down last.
        _stop_accepting(servers[0])
        if renew_task is not None:
            renew_task.cancel()
            await asyncio.gather(renew_task, return_exceptions=True)
        if https_task is not None:
            servers[1].should_exit = True
            await https_task
            if https_status().state == "serving":
                set_https_status("off", "purser serve stopped")
        servers[0].should_exit = True
        try:
            await http_task
        finally:
            for sig, original in originals.items():
                signal.signal(sig, original)
    return caught


def run(
    renewer: Renewer | None,
    *,
    https_port: int,
    http_socket: socket.socket | None = None,
    https_socket: socket.socket | None = None,
    **options: Any,
) -> list[int]:
    """Run the servers to the end in a new event loop (uvicorn's choice of
    loop, uvloop where installed); the signals that stopped them. ``options``
    are uvicorn's, as ``uvicorn.run`` took them, for the HTTP server. Without
    a renewer (HTTPS off, inert, or not prepared) HTTP is served alone, and
    a pre-bound HTTPS socket is closed."""
    if renewer is None:
        http, https = uvicorn.Config(**options), None
        if https_socket is not None:
            https_socket.close()
            https_socket = None
    else:
        http, https = configs(renewer, https_port=https_port, **options)
    return asyncio.run(
        serve_pair(http, https, renewer, http_socket=http_socket, https_socket=https_socket),
        loop_factory=http.get_loop_factory(),
    )


def bind_ports(
    host: str, port: int, https_port: int
) -> tuple[socket.socket, socket.socket | None, str | None]:
    """The listening sockets several serve processes share (decision 376):
    the HTTP port, bound as uvicorn binds it (a failure ends the process, as
    it does with one process), and the HTTPS port unless it is off (0). The
    HTTPS port fails soft as ever: a bind error is logged here and returned
    as the reason, for each child to report as its HTTPS status."""
    # The app is not used: the Config only binds the port.
    http = uvicorn.Config(app="purser.api.app:create_app", host=host, port=port).bind_socket()
    if https_port == 0:
        return http, None, None
    try:
        https = _bind(host, https_port)
    except OSError as exc:
        _https_failed(https_port, str(exc))
        return http, None, str(exc)
    return http, https, None


# How long a stopping parent waits for its children to finish their requests
# before it ends them. Docker's own stop timeout (10 s) usually comes first.
STOP_SECONDS = 30.0


def child_started(parent: int) -> None:
    """What every serve child does first: no core file and no reading of its
    memory by other processes of its user, as the parent (``PR_SET_DUMPABLE``
    is reset when a process starts a new program), and on Linux a SIGTERM
    when the parent dies, so a child never outlives it holding the ports.
    Its own process group, so a terminal's Ctrl-C reaches only the parent,
    which stops the children once."""
    if sys.platform.startswith("linux"):
        import ctypes

        libc = ctypes.CDLL(None)
        libc.prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE 0
        libc.prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG
        if os.getppid() != parent:  # the parent died before the line above
            os.kill(os.getpid(), signal.SIGTERM)
    os.setpgrp()


def supervise(count: int, target: Callable[..., None], *args: Any) -> list[int]:
    """Run ``target(index, parent_pid, *args)`` in ``count`` new processes (spawned, so
    each starts clean: no database connection, thread or lock copied from
    this one) until a signal arrives or one of them ends; the signals
    caught, for the caller to re-raise. A signal is passed on to every
    child, which finishes its requests and stops. A child that ends by
    itself stops the others and ends the parent with an error, so the
    container's restart policy starts them all again rather than serving
    with fewer processes than were asked for."""
    context = multiprocessing.get_context("spawn")
    children = [
        context.Process(
            target=target, args=(index, os.getpid(), *args), name=f"purser-serve-{index}"
        )
        for index in range(count)
    ]
    caught: list[int] = []

    def handle(sig: int, _frame: FrameType | None) -> None:
        caught.append(sig)

    originals = {sig: signal.signal(sig, handle) for sig in _SIGNALS}
    ended: multiprocessing.process.BaseProcess | None = None
    try:
        for child in children:
            child.start()
        log.info("serve processes started", count=count, pids=[c.pid for c in children])
        while not caught and ended is None:
            wait([child.sentinel for child in children], timeout=0.5)
            ended = next((child for child in children if not child.is_alive()), None)
    finally:
        sig = caught[0] if caught else signal.SIGTERM
        for child in children:
            if child.pid is not None and child.is_alive():
                os.kill(child.pid, sig)
        for child in children:
            if child.pid is not None:
                child.join(STOP_SECONDS)
                if child.is_alive():
                    child.kill()
                    child.join()
        for number, original in originals.items():
            signal.signal(number, original)
    if ended is not None and not caught:
        log.error(
            "a serve process ended; stopping the others",
            pid=ended.pid,
            exit_code=ended.exitcode,
            consequence="purser serve exits so that it is restarted with every process",
        )
        raise SystemExit(1)
    return caught


def reraise(caught: list[int]) -> None:
    """What uvicorn does after a graceful shutdown on a signal: deliver it
    again to the handler that was there before, so the process ends the way
    the signal asks."""
    for sig in reversed(caught):
        signal.raise_signal(sig)

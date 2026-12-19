"""Structured JSON logging via structlog.

A database error is never logged with the words of PostgreSQL that can
quote a row (#1013): its DETAIL (``Failing row contains (...)``, a duplicate
key), its CONTEXT and HINT, and the primary message of a data exception (a
value a cast refused), which can be a trade's figures or a bank's own ids.
``database_error_text`` renders such an error by what names it (its class,
SQLSTATE, constraint, table and column and the statement, whose values the
engine already hides), the traceback's frames, and PostgreSQL's primary
message only for the SQLSTATE classes whose primary message names objects,
never values (``_MESSAGE_CLASSES``), so "the database is down", "wrong
password" and "the column is missing" still read as what they are; every
structlog line and every stdlib line (uvicorn's, the scheduler's) that
carries one is written that way.
"""

import logging
import sys
import traceback
from typing import Any, TextIO

import structlog

# The longest statement a logged database error keeps.
_STATEMENT_CHARS = 2000

# SQLSTATE classes whose PRIMARY message a log keeps: it names an object (a
# constraint, a column, a relation, a role, a database, a file) or a state,
# never a row's values. 08 connection, 23 integrity (the row is in DETAIL),
# 28 authorization, 3D invalid catalog, 40 rollback (deadlock,
# serialization), 42 syntax and access (undefined table or column), 53 to 58
# resources, limits, prerequisite state, operator intervention, system and
# I/O. Class 22 (data exceptions: ``invalid input syntax for type uuid:
# "..."``) quotes the value and is not here, nor is P0 (a trigger's own
# RAISE, whose words are the function's) or any class not listed.
_MESSAGE_CLASSES = frozenset({"08", "23", "28", "3D", "40", "42", "53", "54", "55", "57", "58"})
# The longest message a logged database error keeps (its first line).
_MESSAGE_CHARS = 300


def _chain(exc: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and all(current is not seen for seen in out):
        out.append(current)
        current = current.__cause__ or current.__context__
    return out


def _is_database_error(exc: BaseException) -> bool:
    import psycopg
    from sqlalchemy.exc import DBAPIError

    return isinstance(exc, (DBAPIError, psycopg.Error))


def _kept_message(orig: object) -> str | None:
    """The words of a driver error a log may keep, or None: PostgreSQL's
    primary message when the SQLSTATE's class is in ``_MESSAGE_CLASSES``;
    with no SQLSTATE at all, the driver's own text for an
    ``OperationalError`` (a connection it could not make or lost: host,
    port, user and database, never the password). The first line only, at
    most ``_MESSAGE_CHARS``."""
    import psycopg

    sqlstate = getattr(orig, "sqlstate", None)
    if sqlstate:
        if str(sqlstate)[:2] not in _MESSAGE_CLASSES:
            return None
        words = getattr(getattr(orig, "diag", None), "message_primary", None)
    elif isinstance(orig, psycopg.OperationalError):
        words = str(orig)
    else:
        return None
    if not isinstance(words, str) or not words.strip():
        return None
    return words.strip().splitlines()[0][:_MESSAGE_CHARS]


def database_error_text(exc: BaseException) -> str | None:
    """``exc`` as a log may show it when it is, or was raised from, a
    database error: the traceback's frames, each exception of the chain by
    its class only, and for the database error its SQLSTATE, constraint,
    table and column, the statement (bound values hidden) and, where it
    cannot quote a row, its message (``_kept_message``). Never PostgreSQL's
    DETAIL, HINT or CONTEXT, and never the message of a data exception or
    of a class not listed. None when no database error is in the chain."""
    from sqlalchemy.exc import DBAPIError

    chain = _chain(exc)
    if not any(_is_database_error(e) for e in chain):
        return None
    lines = ["Traceback (most recent call last):\n"]
    lines += traceback.format_tb(exc.__traceback__)
    for e in chain:
        if not _is_database_error(e):
            lines.append(f"{type(e).__module__}.{type(e).__qualname__} (message left out)\n")
            continue
        orig = e.orig if isinstance(e, DBAPIError) else e
        diag = getattr(orig, "diag", None)
        facts = {
            "sqlstate": getattr(orig, "sqlstate", None),
            "constraint": getattr(diag, "constraint_name", None),
            "table": getattr(diag, "table_name", None),
            "column": getattr(diag, "column_name", None),
        }
        named = ", ".join(f"{k}={v}" for k, v in facts.items() if v)
        message = _kept_message(orig)
        lines.append(
            f"{type(e).__module__}.{type(e).__qualname__}"
            f" ({type(orig).__name__}{': ' + named if named else ''}; "
            + (
                f"message: {message})\n"
                if message is not None
                else "the database's message is left out of the log)\n"
            )
        )
        statement = getattr(e, "statement", None)
        if isinstance(statement, str) and statement:
            lines.append(f"[SQL: {statement[:_STATEMENT_CHARS]}]\n")
    return "".join(lines)


def _exception_of(exc_info: Any) -> BaseException | None:
    if isinstance(exc_info, BaseException):
        return exc_info
    if isinstance(exc_info, tuple) and len(exc_info) == 3:
        return exc_info[1] if isinstance(exc_info[1], BaseException) else None
    if exc_info:
        return sys.exc_info()[1]
    return None


def scrub_database_errors(_logger: Any, _method: str, event_dict: Any) -> Any:
    """structlog processor, before ``format_exc_info``: a line carrying a
    database error gets ``database_error_text`` as its ``exception``."""
    exc = _exception_of(event_dict.get("exc_info"))
    text = database_error_text(exc) if exc is not None else None
    if text is not None:
        event_dict.pop("exc_info", None)
        event_dict["exception"] = text.rstrip("\n")
    return event_dict


class DatabaseErrorFilter(logging.Filter):
    """The same for a stdlib record (a handler filter): the formatter then
    writes ``database_error_text`` in place of the traceback it would format."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = _exception_of(record.exc_info) if record.exc_info else None
        text = database_error_text(exc) if exc is not None else None
        if text is not None:
            record.exc_text = text.rstrip("\n")
        return True


# Where log lines go (#1223): stdout for the long-running `serve` and `worker`
# (container log collectors read it, and some platforms mark stderr lines as
# errors), stderr for a one-shot CLI command, whose stdout is its answer. The
# stream is looked up when each line is written: a process that swaps
# sys.stdout or sys.stderr (a test runner, a CLI under a test) never leaves a
# logger writing to a stream since closed, and a logger structlog has cached
# follows the latest configure_logging.
_to_stderr = False


def _stream() -> TextIO:
    return sys.stderr if _to_stderr else sys.stdout


class _PrintLogger(structlog.PrintLogger):
    """structlog's PrintLogger, printing to ``_stream()`` of the moment."""

    def msg(self, message: str) -> None:
        with self._lock:
            print(message, file=_stream(), flush=True)

    log = debug = info = warn = warning = msg
    fatal = failure = err = error = critical = exception = msg


class _StreamHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """The stdlib side of the same: writes to ``_stream()`` of the moment."""

    @property
    def stream(self) -> TextIO:
        return _stream()

    @stream.setter
    def stream(self, _value: object) -> None:
        pass


def configure_logging(level: str = "INFO", *, stderr: bool = False) -> None:
    """Configure structlog and the stdlib root logger. ``stderr`` sends the
    lines to stderr (one-shot CLI commands); the default is stdout (``serve``,
    ``worker`` and the app)."""
    global _to_stderr
    _to_stderr = stderr
    # Installs the handler only on a root logger with none (basicConfig's rule).
    logging.basicConfig(
        format="%(message)s",
        handlers=[_StreamHandler()],
        level=getattr(logging, level.upper(), logging.INFO),
    )
    # SimpleFIN access URLs embed credentials as userinfo; httpx logs the full
    # request URL at INFO and httpcore at DEBUG (guardrail 7). Pinned to
    # WARNING regardless of the configured level — even a DEBUG run must not
    # write access secrets to the container logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # WebSocket transport traces can include Authorization and auth frames.
    uvicorn_protocol = logging.getLogger("uvicorn.error")
    uvicorn_protocol.setLevel(max(logging.INFO, uvicorn_protocol.getEffectiveLevel()))
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, DatabaseErrorFilter) for f in handler.filters):
            handler.addFilter(DatabaseErrorFilter())
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            scrub_database_errors,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        # No fixed stream: each line goes to _stream() of the moment (above).
        logger_factory=lambda *_args: _PrintLogger(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)  # type: ignore[no-any-return]

"""Read a Quicken for Mac data file in a separate process under kernel
limits (#878): the outer layer around the readers' own guards.

The data file is hostile input (anyone with an upload token chooses its
schema and its values). The readers refuse what they will not run
(``purser.core.quicken_mac``). This module bounds what a read can cost the
server if a hole in those refusals is ever found: memory, CPU, disk, time
and the size of the answer. It is a resource limit, **not a sandbox**: the
child runs as the same user on the same network, and code running in it
could still reach what that user can (``purser serve``, ``purser worker``
and ``purser import-quicken`` mark themselves non-dumpable as they start,
so their ``/proc`` entries, with the encryption key in the environment, are
closed to the child; nothing else is).

* **A fresh process per read.** ``subprocess`` starts the interpreter anew
  (``fork`` then ``exec`` at once, never a copy of the server running), in
  its own session and process group, with no descriptor of the server's
  (``close_fds``: no Postgres connection), an environment of ``PATH``,
  ``LANG``/``LC_ALL``, ``TMPDIR`` only (no encryption key, no database URL,
  no ``PURSER_*`` setting), ``-I`` (no ``PYTHON*`` variable, no user site),
  ``-B`` (no compiled file written),
  stdin closed, and the file's path and the read's options as its only
  arguments.
* **Kernel limits, set before the file is touched:** the child's first act
  is ``setrlimit``: address space (``PURSER_QUICKEN_READER_MAX_MEMORY_BYTES``;
  SQLite keeps its scratch space in memory, so it counts too), CPU seconds,
  the largest file it may write (none for an upload; the command's private
  copy of a file with a log is the one thing it writes), no new process,
  64 open files, no core file. The parent kills the whole process group at
  a wall-clock deadline of a minute plus two seconds per MiB of the file,
  at most ``PURSER_QUICKEN_READER_MAX_SECONDS``.
* **A bounded answer:** read as it arrives, never more than a cap derived
  from the file's size and the memory setting (past it the child is killed
  and the read refused), then decoded strictly against the dataclasses'
  types and the reader's own value bounds (``purser.core.quicken_wire``):
  JSON, never pickle, so nothing the child sends can run code in the
  server.
* **One read at a time per server process**; a second waits up to
  ``_QUEUE_SECONDS`` and is then refused in words.

Whatever the child does (dies, is killed at a limit, overruns the deadline,
returns something malformed or too large, cannot be started) the caller
gets a :class:`QuickenFileError`: a 422 (503 for ``unavailable``) in words
over REST, one ``error:`` line from the command, nothing written. The
readers' in-process ``read`` functions remain for the child itself and for
unit tests; no route or command calls them (``tests/test_quicken_reader.py``
checks).

This module's top level imports the standard library only: it is also the
child's entry point, which sets its limits before anything else loads.
"""

import contextlib
import ctypes
import io
import json
import os
import resource
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from purser.core.quicken_mac import QuickenFile
    from purser.core.quicken_mac_investments import InvestmentFile

# The two readers the child can run.
_REGISTER = "register"
_INVESTMENTS = "investments"
# Error codes the child may report; anything else is refused as damaged.
_CODES = frozenset(
    {"not_found", "not_quicken", "not_a_database", "unsupported_schema", "in_use", "damaged"}
)
_MESSAGE_LIMIT = 2000
# The answer's size: a genuine one is about five times the file; past this
# the child is killed and the read refused. Never more than the memory the
# child itself may use.
_ANSWER_BASE_BYTES = 8 * 1024**2
_ANSWER_BYTES_PER_FILE_BYTE = 12
_READ_CHUNK = 1024**2
# What the child may write: an upload nothing; the command's private copy
# of a file with a log, those files (and SQLite's index of the log).
_COPY_MARGIN_BYTES = 1024**2
# How long a read waits for another one to finish before it is refused.
_QUEUE_SECONDS = 30.0
_READS = threading.Lock()
# The wall-clock deadline: a minute plus two seconds per MiB of the file,
# capped by the setting.
_DEADLINE_BASE_SECONDS = 60.0
_DEADLINE_SECONDS_PER_MIB = 2.0
# The child's entry: a fixed program, given the directory that holds the
# ``purser`` package so it imports the same code whether installed,
# editable or a plain copy. Tests may point it at another entry.
_ROOT = str(Path(__file__).resolve().parents[1])
_PROGRAM = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from purser.quicken_reader import child_main; raise SystemExit(child_main(sys.argv[1:]))"
)
# -I: no PYTHON* variable, no user site; -B: no compiled files written (the
# child may write no file at all, and -I ignores PYTHONDONTWRITEBYTECODE).
_CHILD_COMMAND = [sys.executable, "-I", "-B", "-c", _PROGRAM, _ROOT]


def read_register(path: Path, *, standalone: bool = False) -> "QuickenFile":
    """``quicken_mac.read``, in a child process under kernel limits."""
    from purser.core import quicken_wire
    from purser.core.quicken_mac import QuickenFile

    result: QuickenFile = _read(
        _REGISTER, path, standalone, lambda data: quicken_wire.decode(data, QuickenFile)
    )
    return result


def read_investments(path: Path, *, standalone: bool = False) -> "InvestmentFile":
    """``quicken_mac_investments.read``, in a child process under kernel
    limits."""
    from purser.core import quicken_wire
    from purser.core.quicken_mac_investments import InvestmentFile

    result: InvestmentFile = _read(
        _INVESTMENTS, path, standalone, lambda data: quicken_wire.decode(data, InvestmentFile)
    )
    return result


def _sizes(path: Path) -> list[int]:
    """The sizes of the file and of the log and index beside it."""
    out = []
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            out.append(path.with_name(path.name + suffix).stat().st_size)
    return out


def _deadline(path: Path, cap: int) -> float:
    size = sum(_sizes(path)[:2])
    return min(float(cap), _DEADLINE_BASE_SECONDS + _DEADLINE_SECONDS_PER_MIB * size / 1024**2)


def not_dumpable() -> bool:
    """Close this process's ``/proc`` entry (its environment, with the
    encryption key and the database URL, and its memory) to other processes
    of the same user, a reader's child included. ``purser serve``, ``purser
    worker`` and ``purser import-quicken`` call it as they start, and every
    read again before its child starts. False when it could not be done (not
    Linux, or ``prctl`` refused); the caller logs that."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        return int(ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0)) == 0  # PR_SET_DUMPABLE
    except (OSError, AttributeError):
        return False


def _printable(text: str) -> str:
    """A message for a person or a terminal: control characters (a newline,
    an escape sequence) shown escaped, never acted on."""
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in text)


def _read(kind: str, path: Path, standalone: bool, decode: Any) -> Any:
    from purser.config import get_settings
    from purser.core import quicken_wire
    from purser.core.quicken_mac import QuickenFileError, resolve_path

    settings = get_settings()
    path = resolve_path(path)
    memory = settings.quicken_reader_max_memory_bytes
    deadline = _deadline(path, settings.quicken_reader_max_seconds)
    sizes = _sizes(path)
    answer_cap = min(memory, _ANSWER_BASE_BYTES + _ANSWER_BYTES_PER_FILE_BYTE * sum(sizes[:2]))
    writable = 0 if standalone else max(sizes, default=0) + _COPY_MARGIN_BYTES
    not_dumpable()
    if not _READS.acquire(timeout=_QUEUE_SECONDS):
        raise QuickenFileError(
            "in_use",
            f"{path} cannot be read now: another Quicken data file is being read on this server. "
            "Try again when it has finished",
        )
    try:
        output, outcome = _run(
            [
                kind,
                str(path),
                "1" if standalone else "0",
                str(memory),
                str(int(deadline) + 1),
                str(writable),
            ],
            deadline,
            answer_cap,
        )
    except OSError as exc:  # no process could be started (the process limit, no memory)
        raise QuickenFileError(
            "unavailable",
            f"{path} cannot be read now: the server could not start the process that reads "
            "Quicken files. Try again later",
        ) from exc
    finally:
        _READS.release()
    if outcome == "deadline":
        raise _too_large(
            path, "it took longer to read than Purser allows", "PURSER_QUICKEN_READER_MAX_SECONDS"
        )
    if outcome == "answer":
        if answer_cap == memory:
            raise _too_large(
                path,
                "the reader's answer was larger than Purser allows",
                "PURSER_QUICKEN_READER_MAX_MEMORY_BYTES",
            )
        raise QuickenFileError(
            "too_large",
            f"{path} cannot be read: the reader's answer was larger than Purser accepts for a "
            f"file of its size ({_ANSWER_BYTES_PER_FILE_BYTE} times the file plus "
            f"{_ANSWER_BASE_BYTES // 1024**2} MiB; no setting changes this). Export the "
            "registers from Quicken as CSV and import that instead",
        )
    if outcome != 0:
        # Killed at a kernel limit (memory, CPU, file size) or died.
        raise _too_large(
            path,
            "reading it needed more memory or time than Purser allows",
            "PURSER_QUICKEN_READER_MAX_MEMORY_BYTES or PURSER_QUICKEN_READER_MAX_SECONDS",
        )
    try:
        answer = quicken_wire.loads(output)
        output = bytearray()  # the text is not kept beside the decoded result
        if not isinstance(answer, dict) or len(answer) != 1:
            raise quicken_wire.WireError("not an answer")
        if "error" in answer:
            error = answer["error"]
            if not (
                isinstance(error, dict)
                and set(error) == {"code", "message"}
                and error["code"] in _CODES
                and isinstance(error["message"], str)
            ):
                raise quicken_wire.WireError("not an error")
            raise QuickenFileError(error["code"], _printable(error["message"][:_MESSAGE_LIMIT]))
        if "too_large" in answer:
            raise _too_large(
                path,
                "reading it needed more memory than Purser allows",
                "PURSER_QUICKEN_READER_MAX_MEMORY_BYTES",
            )
        return decode(answer.pop("result"))
    except (quicken_wire.WireError, KeyError, TypeError, ValueError) as exc:
        raise QuickenFileError(
            "damaged", f"{path} cannot be read: the reader's answer was not one Purser accepts"
        ) from exc


def _too_large(path: Path, why: str, setting: str) -> Exception:
    from purser.core.quicken_mac import QuickenFileError

    return QuickenFileError(
        "too_large",
        f"{path} cannot be read: {why} ({setting}). A Quicken file needs about 30 times its "
        "size in memory while it is read; the server's operator can raise the limit, or export "
        "the registers from Quicken as CSV and import that instead",
    )


def _run(arguments: list[str], deadline: float, cap: int) -> tuple[bytearray, int | str]:
    """Run the child; its answer and its exit code, or ``"deadline"`` /
    ``"answer"`` when it was killed at the deadline or for an answer past
    ``cap``. The child's whole process group never outlives this call, and
    nothing here waits on a pipe after the kill."""
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": tempfile.gettempdir(),
    }
    process = subprocess.Popen(
        [*_CHILD_COMMAND, *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=environment,
        cwd="/",
        close_fds=True,
        start_new_session=True,
    )
    assert process.stdout is not None
    output = bytearray()
    outcome: int | str | None = None
    ends = time.monotonic() + deadline
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                left = ends - time.monotonic()
                if left <= 0:
                    outcome = "deadline"
                    break
                if not selector.select(timeout=left):
                    continue
                chunk = os.read(process.stdout.fileno(), _READ_CHUNK)
                if not chunk:
                    break  # the answer is complete
                output += chunk
                if len(output) > cap:
                    outcome = "answer"
                    break
        if outcome is None:
            try:
                outcome = process.wait(timeout=max(0.0, ends - time.monotonic()))
            except subprocess.TimeoutExpired:
                outcome = "deadline"
    finally:
        _kill_group(process)
    if not isinstance(outcome, int):
        output = bytearray()
    return output, outcome


def _kill_group(process: "subprocess.Popen[bytes]") -> None:
    """Kill the child and anything it started (its process group), close
    the pipe and reap it, without waiting on the pipe."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    if process.stdout is not None:
        process.stdout.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)


# ---------------------------------------------------------------------------
# The child
# ---------------------------------------------------------------------------


def child_main(argv: list[str]) -> int:
    """The child's whole life: limits first, then the read, then one JSON
    answer on stdout. Only ``kind path standalone memory cpu writable``
    arrive."""
    kind, path, standalone, memory, cpu, writable = argv
    _limit(int(memory), int(cpu), int(writable))
    out = sys.stdout.buffer
    try:
        answer = _child_read(kind, Path(path), standalone == "1")
    except MemoryError:
        answer = {"too_large": True}
    except Exception as exc:  # every failure is one answer
        from purser.core.quicken_mac import QuickenFileError

        if isinstance(exc, QuickenFileError):
            answer = {"error": {"code": exc.code, "message": str(exc)}}
        else:
            answer = {
                "error": {
                    "code": "damaged",
                    "message": f"{path} cannot be read: it holds something Purser could not read",
                }
            }
    # Written as it is encoded: the whole text is never held beside the answer.
    stream = io.TextIOWrapper(out, encoding="utf-8", write_through=False)
    try:
        json.dump(answer, stream, ensure_ascii=False, separators=(",", ":"))
        stream.flush()
    except MemoryError:
        return 1
    return 0


def _limit(memory: int, cpu: int, writable: int) -> None:
    """Kernel limits on this process, before the file is opened: address
    space, CPU seconds (the soft value stops it with SIGXCPU, the hard one
    with SIGKILL), the largest file it may write (SIGXFSZ past it), no new
    process (``RLIMIT_NPROC`` counts the user's processes, so 0 forbids any
    fork; root is exempt, the process group kill still applies), 64 open
    files and no core file. Lowering a limit never needs a privilege."""
    for which, value in (
        (resource.RLIMIT_AS, memory),
        (resource.RLIMIT_CPU, cpu),
        (resource.RLIMIT_FSIZE, writable),
        (resource.RLIMIT_NPROC, 0),
        (resource.RLIMIT_NOFILE, 64),
        (resource.RLIMIT_CORE, 0),
    ):
        hard = value + 5 if which == resource.RLIMIT_CPU else value
        # A platform without one (RLIMIT_AS on macOS) keeps the others.
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(which, (value, hard))
    # Python ignores SIGXFSZ; the kernel's default (stop the process) is wanted.
    signal.signal(signal.SIGXCPU, signal.SIG_DFL)
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)


def _child_read(kind: str, path: Path, standalone: bool) -> dict[str, Any]:
    from purser.core import quicken_wire

    if kind == _REGISTER:
        from purser.core import quicken_mac

        register = quicken_mac.read(path, standalone=standalone)
        return {"result": quicken_wire.encode(register, quicken_mac.QuickenFile)}
    if kind == _INVESTMENTS:
        from purser.core import quicken_mac_investments

        investments = quicken_mac_investments.read(path, standalone=standalone)
        return {"result": quicken_wire.encode(investments, quicken_mac_investments.InvestmentFile)}
    raise ValueError(kind)

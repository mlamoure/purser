"""The Quicken data file is read in a child process under kernel limits
(#878, ``purser.quicken_reader``): the outer layer around the readers' own
guards. Here the guards are switched off in the child (a view in the file
then runs), and the three review rounds' worst file shapes must still cost
the server nothing: the child is
stopped at its limit and the route answers a 422 in words within the
deadline while the server goes on answering other requests.

Every file is built here from synthetic data."""

import json
import os
import re
import resource
import signal
import subprocess
import sys
import textwrap
import threading
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import quicken_reader
from purser.config import get_settings
from purser.core import quicken_mac, quicken_mac_investments, quicken_wire
from purser.core.quicken_mac import QuickenFileError
from tests import quicken_dataset as dataset
from tests.quicken_store import QuickenStore
from tests.quicken_store import stamp as store_stamp
from tests.test_quicken_import import post
from tests.test_quicken_mac import (
    DAY,
    DISGUISES,
    disguise,
    index_on_catalog,
)

UNGUARDED = [sys.executable, "-B", str(Path(__file__).with_name("quicken_unguarded_child.py"))]
PROBE = [sys.executable, "-B", str(Path(__file__).with_name("quicken_probe_child.py"))]


def probe(path: Path) -> dict[str, Any]:
    """What the probe child reports about itself (its answer's message)."""
    with pytest.raises(QuickenFileError) as caught:
        quicken_reader.read_register(path, standalone=True)
    report: dict[str, Any] = json.loads(str(caught.value))
    return report


# A view body that runs without end and holds every row it makes (a
# recursive UNION keeps them to drop repeats): costly on any SQLite, once
# nothing stops a view from running.
ENDLESS = (
    'CREATE VIEW "Z_METADATA" AS WITH RECURSIVE c(x, pad) AS '
    "(SELECT 1, zeroblob(10000) UNION SELECT x + 1, pad FROM c) "
    "SELECT count(*) AS Z_PLIST FROM c;"
)


def worst_files(tmp_path: Path) -> dict[str, Path]:
    """The three review rounds' worst file shapes, a view standing in for
    Z_METADATA: as it is (R1), with its catalog row disguised (S1), and
    hidden behind an index on the catalog (T1)."""
    out: dict[str, Path] = {}
    for name in ("R1", "S1", "T1"):
        directory = tmp_path / name
        directory.mkdir()
        store = QuickenStore(directory / "data")
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-10.00", payee="Synthetic A")
        if name != "T1":
            store.db.executescript("DROP TABLE Z_METADATA; " + ENDLESS)
        path = store.close()
        if name == "S1":
            disguise(path, DISGUISES["type-in-capitals"].format(name="Z_METADATA"))
        if name == "T1":
            index_on_catalog(path, "Z_METADATA", ENDLESS, shown=True)
        out[name] = path
    return out


@pytest.fixture
def unguarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The child without its guards, under a 256 MiB limit."""
    monkeypatch.setattr(quicken_reader, "_CHILD_COMMAND", [*UNGUARDED, quicken_reader._ROOT])
    monkeypatch.setattr(get_settings(), "quicken_reader_max_memory_bytes", 256 * 1024**2)


class TestTheOuterLayer:
    def test_with_the_checks_off_the_worst_files_stop_at_the_memory_limit(
        self, tmp_path: Path, unguarded: None
    ) -> None:
        for name, path in worst_files(tmp_path).items():
            for read in (quicken_reader.read_register, quicken_reader.read_investments):
                started = time.monotonic()
                with pytest.raises(QuickenFileError) as caught:
                    read(path, standalone=True)
                took = time.monotonic() - started
                assert took < 20, (name, read.__name__, took)
                assert caught.value.code == "too_large", (name, str(caught.value))
                # Only the child's own address-space limit gives this answer
                # (a MemoryError it reports); a kill from outside, or the
                # deadline, gives another sentence.
                assert "reading it needed more memory than Purser allows" in str(caught.value)

    def test_the_route_answers_in_words_and_the_server_keeps_serving(
        self, admin_client: TestClient, tmp_path: Path, unguarded: None
    ) -> None:
        """The upload is refused with a 422 naming the setting, within the
        deadline, while another request is answered promptly."""
        path = worst_files(tmp_path)["T1"]
        answer: dict[str, Any] = {}

        def upload() -> None:
            started = time.monotonic()
            answer["response"] = post(admin_client, path, {"account_map": {}}, preview=True)
            answer["took"] = time.monotonic() - started

        worker = threading.Thread(target=upload)
        worker.start()
        probe = TestClient(admin_client.app)
        slowest, probes = 0.0, 0
        while worker.is_alive() or probes == 0:
            started = time.monotonic()
            assert probe.get("/healthz").status_code == 200
            slowest = max(slowest, time.monotonic() - started)
            probes += 1
            time.sleep(0.1)
        worker.join()
        response = answer["response"]
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "too_large"
        assert "needed more memory than Purser allows" in detail["message"]
        assert str(tmp_path) not in response.text
        assert answer["took"] < 20
        assert slowest < 2.0

    def test_with_the_checks_off_the_child_writes_no_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unguarded: None
    ) -> None:
        """SQLite's scratch space moved back to a file in the guards-off
        child: the file-size limit stops it at its first write, long before
        the deadline, instead of letting it fill the temporary directory."""
        monkeypatch.setattr(
            quicken_reader, "_CHILD_COMMAND", [*UNGUARDED, "--temp-file", quicken_reader._ROOT]
        )
        monkeypatch.setattr(get_settings(), "quicken_reader_max_memory_bytes", 2 * 1024**3)
        monkeypatch.setattr(quicken_reader, "_deadline", lambda *args: 20.0)
        outcomes: list[object] = []
        run = quicken_reader._run

        def recording(*args: Any) -> Any:
            output, outcome = run(*args)
            outcomes.append(outcome)
            return output, outcome

        monkeypatch.setattr(quicken_reader, "_run", recording)
        started = time.monotonic()
        with pytest.raises(QuickenFileError) as caught:
            quicken_reader.read_register(worst_files(tmp_path)["R1"], standalone=True)
        assert time.monotonic() - started < 10
        assert caught.value.code == "too_large"
        assert outcomes == [-signal.SIGXFSZ]

    def test_what_the_child_is(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """By its behaviour: another process, in its own process group, its
        kernel limits set, no inherited descriptor or setting, no fork (for a
        user other than root) and no reading of the server's /proc entry
        (closed by the parent; root may read any)."""
        path = dataset.build_store(tmp_path / "data")
        monkeypatch.setattr(quicken_reader, "_CHILD_COMMAND", [*PROBE, quicken_reader._ROOT])
        facts = probe(path)
        assert facts["pid"] != os.getpid() and facts["ppid"] == os.getpid()
        assert facts["pgid"] == facts["pid"] == facts["sid"]
        memory = get_settings().quicken_reader_max_memory_bytes
        assert facts["limits"] == {
            "RLIMIT_AS": memory,
            "RLIMIT_CPU": int(quicken_reader._deadline(path, 10**9)) + 1,
            "RLIMIT_FSIZE": 0,
            "RLIMIT_NPROC": 0,
            "RLIMIT_NOFILE": 64,
            "RLIMIT_CORE": 0,
        }
        # stdin and stderr /dev/null, stdout the answer's pipe; nothing of the
        # server's (no socket: no Postgres connection, no listener).
        descriptors = facts["descriptors"]
        assert descriptors["0"] == descriptors["2"] == "/dev/null"
        assert descriptors["1"].startswith("pipe:")
        assert not any(target.startswith("socket:") for target in descriptors.values())
        assert set(facts["environment"]) <= {
            "PATH",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "TMPDIR",
            "PYTHONDONTWRITEBYTECODE",
        }
        if facts["uid"] != 0:
            assert facts["forked"] == "BlockingIOError"
            assert facts["parent_environment"] == "PermissionError"

    def test_a_process_the_child_leaves_behind_is_killed_with_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A child that starts a process holding the answer's pipe, and exits:
        the whole group is killed at the deadline, nothing waits on the pipe,
        and the next read is not kept waiting."""
        path = dataset.build_store(tmp_path / "data")
        marker = f"purser-test-leftover-{os.getpid()}"
        program = (
            "import os, sys, time\n"
            "if os.fork() == 0:\n"
            f"    sys.argv[0] = {marker!r}; time.sleep(120)\n"
            "os._exit(0)"
        )
        monkeypatch.setattr(
            quicken_reader, "_CHILD_COMMAND", [sys.executable, "-c", program, marker]
        )
        monkeypatch.setattr(quicken_reader, "_deadline", lambda *args: 2.0)
        started = time.monotonic()
        with pytest.raises(QuickenFileError):
            quicken_reader.read_register(path)
        assert time.monotonic() - started < 10
        time.sleep(0.5)
        assert not any(
            marker.encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
            for pid in os.listdir("/proc")
            if pid.isdigit() and Path(f"/proc/{pid}/cmdline").exists()
        )
        monkeypatch.undo()
        assert quicken_reader.read_register(path) == quicken_mac.read(path)  # the lock is free

    def test_an_answer_past_its_cap_is_cut_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A child that writes without end: read only up to the cap for a
        file of its size, then killed and refused."""
        path = dataset.build_store(tmp_path / "data")
        program = "import sys\nwhile True: sys.stdout.buffer.write(b'[' * 65536)"
        monkeypatch.setattr(quicken_reader, "_CHILD_COMMAND", [sys.executable, "-c", program])
        started = time.monotonic()
        with pytest.raises(QuickenFileError) as caught:
            quicken_reader.read_register(path)
        assert time.monotonic() - started < 10
        assert caught.value.code == "too_large"
        assert "answer was larger than Purser accepts" in str(caught.value)
        # The size formula bound, not the memory setting: the message says so.
        assert "no setting changes this" in str(caught.value)
        assert "PURSER_QUICKEN_READER_MAX_MEMORY_BYTES" not in str(caught.value)

    def test_no_child_can_start(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The process limit reached: a refusal in words, ``unavailable``
        (503 over REST), never an in-process read."""
        path = dataset.build_store(tmp_path / "data")

        def no_process(*args: Any, **kwargs: Any) -> Any:
            raise BlockingIOError(11, "Resource temporarily unavailable")

        monkeypatch.setattr(quicken_reader.subprocess, "Popen", no_process)
        monkeypatch.setattr(quicken_mac, "read", lambda *a, **k: pytest.fail("read in process"))
        with pytest.raises(QuickenFileError) as caught:
            quicken_reader.read_register(path)
        assert caught.value.code == "unavailable"
        assert "could not start the process that reads Quicken files" in str(caught.value)
        assert quicken_reader._READS.acquire(blocking=False)
        quicken_reader._READS.release()

    def test_a_child_past_the_deadline_is_killed_and_reaped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = dataset.build_store(tmp_path / "data")
        monkeypatch.setattr(
            quicken_reader,
            "_CHILD_COMMAND",
            [
                sys.executable,
                "-c",
                "import os, sys, time; print(os.getpid(), flush=True); time.sleep(120)",
            ],
        )
        monkeypatch.setattr(quicken_reader, "_deadline", lambda *args: 2.0)
        started = time.monotonic()
        with pytest.raises(QuickenFileError) as caught:
            quicken_reader.read_register(path)
        assert time.monotonic() - started < 10
        assert caught.value.code == "too_large"
        assert "PURSER_QUICKEN_READER_MAX_SECONDS" in str(caught.value)
        assert no_children_left()

    def test_the_kernel_stops_a_child_at_its_cpu_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A child that spins: the CPU limit it set before anything else
        stops it, not its own code."""
        path = dataset.build_store(tmp_path / "data")
        program = (
            "import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from purser.quicken_reader import _limit; _limit(1024**3, 1, 0)\n"
            "while True: pass"
        )
        monkeypatch.setattr(
            quicken_reader, "_CHILD_COMMAND", [sys.executable, "-c", program, quicken_reader._ROOT]
        )
        started = time.monotonic()
        with pytest.raises(QuickenFileError) as caught:
            quicken_reader.read_register(path)
        assert time.monotonic() - started < 20
        assert caught.value.code == "too_large"
        assert no_children_left()

    @pytest.mark.parametrize(
        "answer",
        [
            b"not json",
            b'{"result": {"accounts": "x"}}',
            b'{"result": {}}',
            b'{"error": {"code": "anything", "message": "x"}}',
            b'{"result": 1.5}',
            b'{"result": NaN}',
            b'{"a": 1, "b": 2}',
        ],
    )
    def test_an_answer_that_is_not_the_readers_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: bytes
    ) -> None:
        path = dataset.build_store(tmp_path / "data")
        monkeypatch.setattr(
            quicken_reader,
            "_CHILD_COMMAND",
            [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({answer!r})"],
        )
        with pytest.raises(QuickenFileError) as caught:
            quicken_reader.read_register(path)
        assert caught.value.code == "damaged"
        assert "the reader's answer was not one Purser accepts" in str(caught.value)


class TestTheResult:
    def test_the_child_reads_the_same_as_the_reader(self, tmp_path: Path) -> None:
        path = dataset.build_store(tmp_path / "data")
        assert quicken_reader.read_register(path) == quicken_mac.read(path)

    def test_the_investment_history_reads_the_same(self, tmp_path: Path) -> None:
        from tests.test_quicken_investments import History

        path = History(tmp_path).path
        assert quicken_reader.read_investments(path) == quicken_mac_investments.read(path)

    @pytest.mark.parametrize(
        ("kind", "data"),
        [
            (Decimal, "1E-999999999"),
            (Decimal, "1E+25"),
            (Decimal, "NaN"),
            (Decimal, "0E+999999999"),
            (date, "0001-01-01"),
            (date, "9999-12-31"),
            (str, "lone \ud800 surrogate"),
            (str, "x" * (quicken_wire.TEXT_LIMIT + 1)),
            (list[int], [1] * (quicken_wire.ARRAY_LIMIT + 1)),
        ],
    )
    def test_the_parent_reapplies_the_readers_bounds(self, kind: Any, data: Any) -> None:
        """A child could hand over a value the reader would never produce;
        the parent refuses it rather than import it or fail later."""
        with pytest.raises(quicken_wire.WireError):
            quicken_wire.decode(data, kind)

    @pytest.mark.parametrize(
        "text",
        [
            # Share counts the reader passes through unrounded: ``repr`` of a
            # stored float (a fractional reinvestment, float noise left by a
            # sale), more digits than any quantized amount.
            str(quicken_mac_investments.to_decimal(0.03 / 500.0)),
            str(quicken_mac_investments.to_decimal(2.220446049250313e-16)),
            "0.00",
            "0E-6",
            "-999999999999.99",
        ],
    )
    def test_a_decimal_the_reader_writes_is_accepted(self, text: str) -> None:
        assert quicken_wire.decode(text, Decimal) == Decimal(text)

    def test_an_answer_nested_deeper_than_the_form_is_refused_cheaply(self) -> None:
        """Nine megabytes of brackets inside the cap: the parser, on a thread
        with a bounded stack, stops at once with little memory, whatever the
        process's stack limit; a valid text nested deeper than the form is
        refused by the decoder."""
        started = time.monotonic()
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        with pytest.raises(quicken_wire.WireError):
            quicken_wire.loads(b"[" * 9_000_000)
        assert time.monotonic() - started < 5
        assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before < 200 * 1024  # KiB
        deep = quicken_wire.loads(b'{"result":' + b"[" * 100 + b"]" * 100 + b"}")
        with pytest.raises(quicken_wire.WireError):
            quicken_wire.decode(deep["result"], quicken_mac.QuickenFile)
        assert quicken_wire.loads(b'{"a": "[[[[ in a string"}') == {"a": "[[[[ in a string"}

    def test_the_wire_costs_little_per_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Encoding and decoding resolve each dataclass's types once, not per
        object (once they did, and the round trip of a 100,000-row file cost
        eight times the read): counted exactly, on a 20,000-row file. Not
        timed: in a long single-process run the round trip's allocations pay
        for collections over the whole suite's heap, which no ratio to the
        read survives."""
        store = QuickenStore(tmp_path / "data")
        account = store.add_account("Example Checking")
        stamp_day = store_stamp(DAY)
        store.db.executemany(
            "INSERT INTO ZTRANSACTION (Z_PK, Z_ENT, ZACCOUNT, ZENTEREDDATE, ZAMOUNT, "
            "ZRECONCILESTATUS) VALUES (?, 31, ?, ?, 1, 2)",
            ((n, account, stamp_day) for n in range(1, 20_001)),
        )
        store.db.executemany(
            "INSERT INTO ZCASHFLOWTRANSACTIONENTRY (Z_PK, Z_ENT, ZPARENT, ZQUICKENID, "
            "ZSEQUENCENUMBER, ZAMOUNT) VALUES (?, 7, ?, ?, 0, 1)",
            ((n, n, n) for n in range(1, 20_001)),
        )
        path = store.close()
        source = quicken_mac.read(path)
        resolved: list[object] = []
        hints = quicken_wire.typing.get_type_hints

        def counting(kind: Any) -> Any:
            resolved.append(kind)
            return hints(kind)

        quicken_wire._encoder.cache_clear()
        quicken_wire._decoder.cache_clear()
        monkeypatch.setattr(quicken_wire.typing, "get_type_hints", counting)
        text = json.dumps(quicken_wire.encode(source, quicken_mac.QuickenFile)).encode()
        decoded = quicken_wire.decode(quicken_wire.loads(text), quicken_mac.QuickenFile)
        assert decoded == source
        # Four dataclasses (file, account, transaction, line), each side once.
        assert len(resolved) <= 8, len(resolved)

    def test_the_wire_form_round_trips_and_refuses_what_is_not_its_types(
        self, tmp_path: Path
    ) -> None:
        source = quicken_mac.read(dataset.build_store(tmp_path / "data"))
        data = quicken_wire.encode(source, quicken_mac.QuickenFile)
        assert quicken_wire.decode(data, quicken_mac.QuickenFile) == source
        for bad in (
            {**data, "extra": 1},
            {**data, "model_version": 3},
            {**data, "stats": [["accounts", True]]},
        ):
            with pytest.raises(quicken_wire.WireError):
                quicken_wire.decode(bad, quicken_mac.QuickenFile)


class TestTheServerProcess:
    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux's")
    @pytest.mark.parametrize("command", ["serve", "worker", "import-quicken"])
    def test_a_fresh_process_is_non_dumpable_before_any_import(self, command: str) -> None:
        """``purser serve``, ``purser worker`` and ``purser import-quicken``
        close their /proc entry as they start (before migrations, long
        before any file is read), not only before their first child."""
        program = textwrap.dedent(
            """
            import ctypes, sys
            from typer.testing import CliRunner
            from purser import cli

            def stop():
                state = ctypes.CDLL(None).prctl(3, 0, 0, 0, 0)  # PR_GET_DUMPABLE
                sys.__stdout__.write(f"dumpable={state}\\n")
                sys.__stdout__.flush()
                raise SystemExit(0)

            cli._require_encryption_key = lambda: None
            cli._run_migrations_checked = stop
            arguments = [sys.argv[1]] + (["data"] if sys.argv[1] == "import-quicken" else [])
            CliRunner().invoke(cli.app, arguments)
            """
        )
        done = subprocess.run(
            [sys.executable, "-c", program, command],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=quicken_reader._ROOT,
            check=False,
        )
        assert "dumpable=0" in done.stdout, (done.stdout, done.stderr[-2000:])

    def test_the_child_writes_no_compiled_file(self) -> None:
        """``-I`` ignores PYTHONDONTWRITEBYTECODE, so the child's command
        carries ``-B``: on a tree it may write, no .pyc meets its file-size
        limit."""
        interpreter = quicken_reader._CHILD_COMMAND[:3]
        done = subprocess.run(
            [
                *interpreter,
                "-c",
                "import sys; print(sys.flags.dont_write_bytecode, sys.flags.isolated)",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        assert done.stdout.split() == ["1", "1"]


class TestNoOtherWayIn:
    def test_no_route_or_command_reads_the_file_in_process(self) -> None:
        """The readers' in-process ``read`` serves the child and unit tests
        only: every route and command goes through ``purser.quicken_reader``."""
        root = Path(quicken_reader.__file__).resolve().parent
        calls = re.compile(r"\b(quicken_mac|quicken_mac_investments|quicken)\.read\(")
        found = sorted(
            str(path.relative_to(root.parent))
            for path in root.rglob("*.py")
            if calls.search(path.read_text(encoding="utf-8"))
        )
        assert found == ["purser/quicken_reader.py"]


def no_children_left() -> bool:
    """No child of this process is left running or unreaped."""
    try:
        children = Path(f"/proc/{os.getpid()}/task/{os.getpid()}/children").read_text().split()
    except OSError:
        return True
    for child in children:
        try:
            stat = Path(f"/proc/{child}/stat").read_text()
        except OSError:
            continue
        if "quicken" in Path(f"/proc/{child}/cmdline").read_bytes().decode(errors="replace"):
            return False
        if stat.split(") ", 1)[1].startswith("Z"):
            return False
    return True

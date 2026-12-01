"""Test only (#878): the real child entry (``child_main``, which sets the
kernel limits first), with its read replaced by a report of what the child
is: its process id, its parent, its process group, the limits it runs
under, its open descriptors, its environment, and whether it can read its
parent's /proc entry or start a process. The report comes back as the
error message of the child's answer. Run by the tests in place of the real
child; no code in ``purser/`` names this file."""

import json
import os
import resource
import sys

sys.path.insert(0, sys.argv.pop(1))

from purser import quicken_reader
from purser.core.quicken_mac import QuickenFileError


def report(_kind: str, _path: object, _standalone: bool) -> dict[str, object]:
    try:
        with open(f"/proc/{os.getppid()}/environ", "rb") as handle:
            parent_environment: object = len(handle.read())
    except OSError as exc:
        parent_environment = type(exc).__name__
    try:
        child = os.fork()
        if child == 0:
            os._exit(0)
        os.waitpid(child, 0)
        forked: object = True
    except OSError as exc:
        forked = type(exc).__name__
    limits = {
        name: resource.getrlimit(getattr(resource, name))[0]
        for name in (
            "RLIMIT_AS",
            "RLIMIT_CPU",
            "RLIMIT_FSIZE",
            "RLIMIT_NPROC",
            "RLIMIT_NOFILE",
            "RLIMIT_CORE",
        )
    }
    facts = {
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "pgid": os.getpgid(0),
        "sid": os.getsid(0),
        "uid": os.getuid(),
        "limits": limits,
        "descriptors": {
            fd: os.readlink(f"/proc/self/fd/{fd}")
            for fd in os.listdir("/proc/self/fd")
            if os.path.exists(f"/proc/self/fd/{fd}")
        },
        "environment": sorted(os.environ),
        "parent_environment": parent_environment,
        "forked": forked,
    }
    raise QuickenFileError("damaged", json.dumps(facts))


quicken_reader._child_read = report  # type: ignore[assignment]
raise SystemExit(quicken_reader.child_main(sys.argv[1:]))

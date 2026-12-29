#!/usr/bin/env python3
"""Decide which backend tests a release run executes, and run them.

The release workflow (.github/workflows/container-release.yml) runs the backend
suite in GROUPS groups per architecture, side by side. After a run in which
something failed, the next one can be a re-test. Its pull request says so in two
lines of its description:

    Retest-of: <id of the full run it follows>
    Retest-cause: <what made it fail>

A re-test executes, per architecture: every test that failed in that run, three
times each; any group of that run that did not finish; and every test file that
changed since, or uses something that did. It is refused, and the whole suite
runs, unless the only changes since that run are test files and documentation:
the application, its dependencies, migrations, shared fixtures and this script
always need the whole suite.

    release_tests.py plan            print the jobs to run (used by the workflow)
    release_tests.py run             run the job in $JOB and write result.json
    release_tests.py weigh JUNIT     rewrite the file weights from a timed run

Standard library only: `plan` runs before anything is installed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WEIGHTS = ROOT / "tests" / "weights.json"
WORKFLOW = ".github/workflows/container-release.yml"
GROUPS = 8
RUNNERS = {"amd64": "ubuntu-24.04", "arm64": "ubuntu-24.04-arm"}
REPEATS = 3
# One worker per CPU of a runner, each with its own Postgres. The tests of a
# re-test's repeats run one at a time instead.
WORKERS = 4
DEFAULT_WEIGHT = 5.0
TEST_FILE = re.compile(r"tests/(?:.+/)?test_\w+\.py")
# The search index is generated from the docs pages (CI fails when it is not),
# so every change to a page changes it too.
DOCS_INDEX = "purser/mcp/docs_index.json"
DOCUMENTATION = re.compile(rf"docs/.+|[A-Z_]+\.md|{re.escape(DOCS_INDEX)}")
READS_DOCS_INDEX = re.compile(r"docs_index|docsearch|search_docs")


class NoRetest(Exception):
    """Why the whole suite has to run."""


def test_files(root: Path = ROOT) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in (root / "tests").rglob("test_*.py"))


def split(files: Iterable[str], weights: Mapping[str, float], groups: int) -> list[list[str]]:
    """Every file in exactly one group, the groups about equally long."""
    out: list[list[str]] = [[] for _ in range(groups)]
    load = [0.0] * groups
    for name in sorted(files, key=lambda f: (-weights.get(f, DEFAULT_WEIGHT), f)):
        i = load.index(min(load))
        out[i].append(name)
        load[i] += weights.get(name, DEFAULT_WEIGHT)
    return [sorted(group) for group in out]


def full(files: Iterable[str], weights: Mapping[str, float]) -> list[dict[str, Any]]:
    return [
        {"arch": arch, "runner": runner, "group": str(i), "files": group, "repeat": []}
        for arch, runner in RUNNERS.items()
        for i, group in enumerate(split(files, weights, GROUPS), 1)
        if group
    ]


def affected(changed: Iterable[str], sources: Mapping[str, str]) -> set[str]:
    """The changed test files, the test files that import one of them (at any
    distance), and, when documentation changed, those that read it. A file that
    only shares a helper with a reader of the documentation is not affected."""
    changed = list(changed)
    readers: set[str] = set()
    if any(DOCUMENTATION.fullmatch(c) for c in changed):
        readers |= {f for f, text in sources.items() if "docs/" in text or ".md" in text}
        readers |= {f for f, text in sources.items() if '"docs"' in text}
    if DOCS_INDEX in changed:
        readers |= {f for f, text in sources.items() if READS_DOCS_INDEX.search(text)}
    found = {c for c in changed if c in sources}
    while found:
        stems = "|".join(sorted(re.escape(Path(f).stem) for f in found))
        uses = re.compile(rf"\b(?:{stems})\b")
        more = {f for f, text in sources.items() if f not in found and uses.search(text)}
        if not more:
            break
        found |= more
    return found | readers


def retest(
    changes: Iterable[tuple[str, str]],
    results: Mapping[tuple[str, str], Mapping[str, Any]],
    base_jobs: Iterable[Mapping[str, Any]],
    sources: Mapping[str, str],
) -> list[dict[str, Any]]:
    """The jobs of a re-test. ``changes`` are git's (status, path) pairs since
    the run being followed, ``results`` its result.json files by (arch, group)."""
    changes = list(changes)
    for status, path in changes:
        if TEST_FILE.fullmatch(path):
            if status == "D":
                raise NoRetest(f"{path} was deleted")
        elif not DOCUMENTATION.fullmatch(path):
            raise NoRetest(f"{path} changed")
    files = affected((path for _, path in changes), sources)
    jobs = []
    for arch, runner in RUNNERS.items():
        repeat: set[str] = set()
        for job in base_jobs:
            if job["arch"] != arch:
                continue
            result = results.get((arch, job["group"]))
            if result is None or not result["complete"]:
                # It never said what failed, so all of it runs again.
                jobs.append({**job, "repeat": []})
            else:
                repeat |= set(result["failed"])
        if repeat or files:
            jobs.append(
                {
                    "arch": arch,
                    "runner": runner,
                    "group": "retest",
                    "files": sorted(files),
                    "repeat": sorted(repeat),
                }
            )
    return jobs


def _output(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True, cwd=ROOT).stdout


def _follow(
    run_id: str, repo: str
) -> tuple[list[tuple[str, str]], dict[tuple[str, str], Any], Any]:
    run = json.loads(_output("gh", "api", f"repos/{repo}/actions/runs/{run_id}"))
    if (
        run["path"].split("@")[0] != WORKFLOW
        or run["head_repository"]["full_name"] != repo
        or run["event"] not in ("pull_request", "workflow_dispatch")
        or run["status"] != "completed"
    ):
        raise NoRetest(f"run {run_id} is not a finished release run of this repository")
    with tempfile.TemporaryDirectory() as tmp:
        try:
            _output("gh", "run", "download", run_id, "-R", repo, "-p", "tests-*", "-D", tmp)
            plan = json.loads((Path(tmp) / "tests-plan" / "plan.json").read_text())
        except (subprocess.CalledProcessError, OSError) as error:
            raise NoRetest(f"run {run_id} left no results") from error
        if plan["mode"] != "full":
            raise NoRetest(f"run {run_id} was itself a re-test; name the full run")
        results = {}
        for path in Path(tmp).glob("tests-*/result.json"):
            result = json.loads(path.read_text())
            results[result["arch"], result["group"]] = result
    _output("git", "fetch", "-q", "--depth=1", "origin", run["head_sha"])
    fields = _output("git", "diff", "--no-renames", "--name-status", "-z", run["head_sha"], "HEAD")
    parts = fields.split("\0")[:-1]
    return list(zip(parts[::2], parts[1::2], strict=True)), results, plan["jobs"]


def plan() -> None:
    body = os.environ.get("BODY", "").replace("\r", "")
    follows = re.search(r"^Retest-of: *(\d+) *$", body, re.M)
    cause = re.search(r"^Retest-cause: *(\S.*)$", body, re.M)
    files = test_files()
    mode, note = "full", "the whole suite"
    jobs = full(files, json.loads(WEIGHTS.read_text()))
    if follows:
        try:
            if not cause:
                raise NoRetest("the description has no Retest-cause line")
            sources = {f: (ROOT / f).read_text() for f in files}
            jobs = retest(*_follow(follows[1], os.environ["REPO"]), sources)
            mode, note = "retest", f"a re-test of run {follows[1]}. Cause: {cause[1]}"
        except NoRetest as why:
            note = f"the whole suite, not a re-test: {why}"
    Path("plan.json").write_text(json.dumps({"mode": mode, "note": note, "jobs": jobs}, indent=1))
    lines = [f"Backend tests: {note}", ""]
    for job in jobs:
        what = f"{len(job['files'])} files"
        if job["repeat"]:
            what += f", and {REPEATS} times: " + ", ".join(job["repeat"])
        lines.append(f"- {job['arch']} {job['group']}: {what}")
    print("\n".join(lines))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            out.write("\n".join(lines) + "\n")
    if output := os.environ.get("GITHUB_OUTPUT"):
        # The matrix names jobs only; each job reads its own part of plan.json.
        rows = [{k: job[k] for k in ("arch", "runner", "group")} for job in jobs]
        with open(output, "a") as out:
            out.write(f"jobs={json.dumps(rows)}\ncount={len(rows)}\n")


def _pytest(arguments: list[str]) -> tuple[int, list[str]]:
    cache = ROOT / ".pytest_cache" / "v" / "cache" / "lastfailed"
    cache.unlink(missing_ok=True)
    code = subprocess.run([sys.executable, "-m", "pytest", "-q", *arguments], cwd=ROOT).returncode
    failed = sorted(json.loads(cache.read_text())) if cache.exists() else []
    return code, failed


def _existing(nodes: list[str]) -> list[str]:
    """Drop the tests a changed file no longer has; its other tests all run."""
    files = sorted({n.split("::")[0] for n in nodes})
    listed = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *files],
        cwd=ROOT,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    return [n for n in nodes if n in set(listed)]


def run() -> int:
    arch, group = os.environ["ARCH"], os.environ["GROUP"]
    jobs = json.loads(Path("plan.json").read_text())["jobs"]
    [job] = [j for j in jobs if (j["arch"], j["group"]) == (arch, group)]
    codes: list[int] = []
    failed: set[str] = set()
    changed = [n for n in job["repeat"] if n.split("::")[0] in job["files"]]
    repeat = [n for n in job["repeat"] if n not in changed]
    if changed:
        repeat += _existing(changed)
    parallel = ["-n", str(WORKERS), "--dist", "worksteal", *job["files"]] if job["files"] else []
    for arguments in [parallel] + [repeat] * REPEATS:
        if arguments:
            code, names = _pytest(arguments)
            codes.append(code)
            failed |= set(names)
    # 0 passed, 1 some tests failed; anything else ended before the last test.
    complete = bool(codes) and all(c in (0, 1) for c in codes) and (1 not in codes or bool(failed))
    result = {"arch": arch, "group": group, "complete": complete, "failed": sorted(failed)}
    Path("result.json").write_text(json.dumps(result, indent=1))
    return max(codes, default=1)


def weigh(junit: str) -> None:
    seconds: dict[str, float] = {}
    files = test_files()
    modules = {f.removesuffix(".py").replace("/", "."): f for f in files}
    for case in ET.parse(junit).iter("testcase"):
        name = case.get("classname", "")
        while name and name not in modules:  # a test class adds its name
            name = name.rpartition(".")[0]
        if name:
            seconds[modules[name]] = seconds.get(modules[name], 0.0) + float(case.get("time", 0))
    WEIGHTS.write_text(
        json.dumps({f: round(seconds.get(f, 0.0) + 0.1, 1) for f in files}, indent=0) + "\n"
    )


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["plan"]:
            plan()
        case ["run"]:
            sys.exit(run())
        case ["weigh", path]:
            weigh(path)
        case _:
            sys.exit(__doc__)

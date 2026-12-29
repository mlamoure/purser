"""scripts/release_tests.py: the split of the release suite and its re-tests (#1658)."""

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("release_tests", ROOT / "scripts/release_tests.py")
assert _spec and _spec.loader
release_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_tests)

SOURCES = {
    "tests/test_a.py": "",
    "tests/test_b.py": "from tests.test_a import helper",
    "tests/test_c.py": "from tests.test_b import other",
    "tests/test_d.py": 'PAGE = ROOT / "docs/src/page.md"',
}
BASE = [
    {"arch": arch, "runner": runner, "group": group, "files": files, "repeat": []}
    for arch, runner in release_tests.RUNNERS.items()
    for group, files in (("1", ["tests/test_a.py", "tests/test_b.py"]), ("2", ["tests/test_c.py"]))
]


def _results(**failed: list[str]) -> dict[tuple[str, str], dict[str, Any]]:
    """Every group of BASE finished; ``failed`` by "<arch>_<group>"."""
    return {
        (j["arch"], j["group"]): {
            "complete": True,
            "failed": failed.get(f"{j['arch']}_{j['group']}", []),
        }
        for j in BASE
    }


def _rows(jobs: list[dict[str, Any]]) -> list[tuple[str, str, list[str], list[str]]]:
    return [(j["arch"], j["group"], j["files"], j["repeat"]) for j in jobs]


def test_every_test_file_runs_in_exactly_one_group_per_architecture() -> None:
    files = release_tests.test_files()
    jobs = release_tests.full(files, json.loads(release_tests.WEIGHTS.read_text()))
    for arch in release_tests.RUNNERS:
        run = [f for j in jobs if j["arch"] == arch for f in j["files"]]
        assert sorted(run) == files


def test_the_groups_are_about_equally_long() -> None:
    weights = json.loads(release_tests.WEIGHTS.read_text())
    groups = release_tests.split(release_tests.test_files(), weights, release_tests.GROUPS)
    loads = [sum(weights.get(f, release_tests.DEFAULT_WEIGHT) for f in g) for g in groups]
    assert max(loads) < 1.25 * sum(loads) / len(loads), loads


def test_a_retest_runs_what_failed_on_the_architecture_it_failed_on() -> None:
    jobs = release_tests.retest([], _results(arm64_1=["tests/test_a.py::test_x"]), BASE, SOURCES)
    assert _rows(jobs) == [("arm64", "retest", [], ["tests/test_a.py::test_x"])]


def test_a_corrected_test_file_runs_with_everything_that_uses_it() -> None:
    jobs = release_tests.retest(
        [("M", "tests/test_a.py")], _results(arm64_1=["tests/test_a.py::test_x"]), BASE, SOURCES
    )
    used = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    assert _rows(jobs) == [
        ("amd64", "retest", used, []),
        ("arm64", "retest", used, ["tests/test_a.py::test_x"]),
    ]


def test_changed_documentation_runs_the_tests_that_read_it() -> None:
    jobs = release_tests.retest([("M", "docs/package-lock.json")], _results(), BASE, SOURCES)
    assert [j["files"] for j in jobs] == [["tests/test_d.py"]] * 2


def test_a_file_that_shares_a_helper_with_a_docs_reader_does_not_run() -> None:
    sources = {
        "tests/test_reader.py": 'PAGE = "docs/src/page.md"',
        "tests/test_neighbour.py": "from tests.test_reader import helper",
    }
    assert release_tests.affected(["docs/src/page.md"], sources) == {"tests/test_reader.py"}
    assert release_tests.affected(["tests/test_reader.py"], sources) == set(sources)


def test_the_generated_docs_index_is_documentation() -> None:
    sources = {**SOURCES, "tests/test_e.py": "from purser.mcp import docsearch"}
    changes = [("M", "docs/src/page.md"), ("M", "purser/mcp/docs_index.json")]
    jobs = release_tests.retest(changes, _results(), BASE, sources)
    assert [j["files"] for j in jobs] == [["tests/test_d.py", "tests/test_e.py"]] * 2


@pytest.mark.parametrize("result", [None, {"complete": False, "failed": ["tests/test_c.py::x"]}])
def test_a_group_that_did_not_finish_runs_whole(result: dict[str, Any] | None) -> None:
    results: dict[tuple[str, str], Any] = _results()
    results["amd64", "2"] = result
    if result is None:
        del results["amd64", "2"]
    assert _rows(release_tests.retest([], results, BASE, SOURCES)) == [
        ("amd64", "2", ["tests/test_c.py"], [])
    ]


def test_nothing_runs_again_when_no_backend_test_failed() -> None:
    assert release_tests.retest([], _results(), BASE, SOURCES) == []


@pytest.mark.parametrize(
    ("status", "path"),
    [
        ("M", "purser/ledger/accounts.py"),
        ("A", "migrations/versions/0151_new.py"),
        ("M", "uv.lock"),
        ("M", "pyproject.toml"),
        ("M", "tests/conftest.py"),
        ("M", "tests/people.py"),
        ("M", "tests/weights.json"),
        ("M", "tests/fixtures/register_default_answer.json"),
        ("M", "scripts/release_tests.py"),
        ("M", ".github/workflows/container-release.yml"),
        ("D", "tests/test_a.py"),
    ],
)
def test_any_other_change_needs_the_whole_suite(status: str, path: str) -> None:
    with pytest.raises(release_tests.NoRetest, match=path):
        release_tests.retest([(status, path)], _results(), BASE, SOURCES)


def _plan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str, follow: Any) -> Any:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BODY", body)
    monkeypatch.setenv("REPO", "example/purser")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(release_tests, "_follow", follow)
    release_tests.plan()
    return json.loads((tmp_path / "plan.json").read_text())


def test_the_description_asks_for_a_retest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    results = _results(arm64_1=["tests/test_loans.py::test_x"])
    plan = _plan(
        monkeypatch,
        tmp_path,
        "Candidate.\r\nRetest-of: 123\r\nRetest-cause: one read was timed\r\n",
        lambda run, repo: ([], results, BASE),
    )
    assert plan["mode"] == "retest"
    assert "run 123" in plan["note"] and "one read was timed" in plan["note"]
    assert [j["repeat"] for j in plan["jobs"]] == [["tests/test_loans.py::test_x"]]


@pytest.mark.parametrize("body", ["", "Retest-of: 123", "Retest-of: 123\nRetest-cause: "])
def test_without_a_run_and_its_cause_the_whole_suite_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str
) -> None:
    plan = _plan(monkeypatch, tmp_path, body, lambda run, repo: ([], _results(), BASE))
    assert plan["mode"] == "full"
    assert len(plan["jobs"]) == 2 * release_tests.GROUPS


def test_a_refused_retest_runs_the_whole_suite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def follow(run: str, repo: str) -> Any:
        return [("M", "purser/db.py")], _results(), BASE

    plan = _plan(monkeypatch, tmp_path, "Retest-of: 1\nRetest-cause: x", follow)
    assert plan["mode"] == "full" and "purser/db.py changed" in plan["note"]


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, job: dict[str, Any], *codes: Any) -> Any:
    monkeypatch.chdir(tmp_path)
    job = {"arch": "amd64", "group": "retest", **job}
    (tmp_path / "plan.json").write_text(json.dumps({"jobs": [job]}))
    monkeypatch.setenv("ARCH", "amd64")
    monkeypatch.setenv("GROUP", "retest")
    calls: list[list[str]] = []
    answers = iter(codes)

    def fake(arguments: list[str]) -> tuple[int, list[str]]:
        calls.append(arguments)
        return next(answers)

    monkeypatch.setattr(release_tests, "_pytest", fake)
    code = release_tests.run()
    return code, calls, json.loads((tmp_path / "result.json").read_text())


def test_one_failure_in_three_repeats_fails_the_retest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    node = "tests/test_a.py::test_x"
    code, calls, result = _run(
        monkeypatch, tmp_path, {"files": [], "repeat": [node]}, (0, []), (1, [node]), (0, [])
    )
    assert code == 1 and calls == [[node]] * 3
    assert result["complete"] and result["failed"] == [node]


def test_a_run_that_stopped_early_is_not_complete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, _, result = _run(
        monkeypatch, tmp_path, {"files": ["tests/test_a.py"], "repeat": []}, (2, [])
    )
    assert code == 2 and not result["complete"]


def test_the_files_run_in_parallel_and_the_repeats_one_at_a_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    node = "tests/test_b.py::test_y"
    job = {"files": ["tests/test_a.py"], "repeat": [node]}
    _, calls, _ = _run(monkeypatch, tmp_path, job, *[(0, [])] * 4)
    parallel = ["-n", str(release_tests.WORKERS), "--dist", "worksteal", "tests/test_a.py"]
    assert calls == [parallel, [node], [node], [node]]

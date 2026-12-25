"""Render repository templates, fencing every user-, agent- and ledger-sourced value."""

import hashlib
import json
import secrets
from functools import cache
from importlib.resources import files
from string import Template
from typing import Any

from purser.agent_ui.kinds import KINDS, tools_for
from purser.agent_ui.schemas import StartingQuestions


def template(name: str) -> str:
    return files("purser.agent_ui").joinpath("prompts", f"{name}.md").read_text(encoding="utf-8")


MANY = "many"


@cache
def starting_questions() -> dict[str, StartingQuestions]:
    """Each kind's starting questions (decision 331): ``<kind>.questions.md``
    beside its template, a ``## question`` and a ``## change`` heading with
    a ``- `` line per question. A kind without the file offers none.
    ``<kind>.<variant>.questions.md`` serves one variant of a kind under
    that key (#1341 2c): a chart by its ``chart``, ``lot.not_in_a_lot`` for
    a holding's shares in no lot and ``lot.over_count`` for lots that hold
    more than the feed's count; the popover falls back to the kind's.
    ``_many.questions.md`` serves, as ``many``, the questions for a request
    about more than one item."""
    found: dict[str, StartingQuestions] = {}
    sources = files("purser.agent_ui").joinpath("prompts").iterdir()
    for source in sorted(sources, key=lambda path: path.name):
        if not source.name.endswith(".questions.md"):
            continue
        key = source.name.removesuffix(".questions.md")
        key = MANY if key == "_many" else key
        if key != MANY and key.split(".")[0] not in KINDS:
            raise ValueError(f"{source.name}: no kind {key.split('.')[0]!r}")
        modes: dict[str, list[str]] = {"question": [], "change": []}
        mode: str | None = None
        for line in source.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                mode = line[3:].strip()
                if mode not in modes:
                    raise ValueError(f"{source.name}: unknown mode {mode!r}")
            elif line.startswith("- ") and mode is not None:
                modes[mode].append(line[2:].strip())
            elif line.strip():
                raise ValueError(f"{source.name}: unexpected line {line!r}")
        found[key] = StartingQuestions(**modes)
    return found


def render(
    mode: str,
    anchors: list[dict[str, Any]],
    text: str,
    view: dict[str, Any] | None,
    earlier: list[tuple[str, str]],
) -> tuple[str, str]:
    used: dict[str, str] = {}
    nonce = secrets.token_hex(16)

    def fenced(value: str) -> str:
        return f"<<untrusted:{nonce}>>{value}<</untrusted:{nonce}>>"

    def read(name: str) -> str:
        if name not in used:
            used[name] = template(name)
        return used[name]

    def apply(name: str, **values: str) -> str:
        return Template(read(name)).substitute(values).rstrip()

    blocks = []
    seen_tools: set[str] = set()
    for anchor in anchors:
        tools = [tool for tool in tools_for(anchor) if tool not in seen_tools]
        seen_tools.update(tools)
        context = {key: value for key, value in anchor.items() if key not in ("label", "_facts")}
        context.update({key: value for key, value in anchor["_facts"].items() if value is not None})
        kind = KINDS[anchor["kind"]]
        # The write tools for a change, only in change mode (#1341 2c).
        change = f"{kind.template}.change"
        changes = (
            read(change).rstrip()
            if mode == "change" and kind.changes and change not in used
            else ""
        )
        blocks.append(
            apply(
                kind.template,
                label=fenced(anchor["label"]),
                context=fenced(json.dumps(context, ensure_ascii=False, sort_keys=True)),
                tools=", ".join(tools) or "See the tools named above.",
                changes=changes,
            )
        )
    view_text = "" if view is None else fenced(json.dumps(view, ensure_ascii=False, sort_keys=True))
    thread = (
        ""
        if not earlier
        else apply(
            "_thread",
            entries="\n".join(f"- {kind}: {fenced(body)}" for kind, body in earlier),
        )
    )
    preamble = apply(
        "_preamble",
        mode=apply(f"_mode.{mode}"),
        anchors="\n".join(blocks),
        view=view_text,
        text=fenced(text),
        thread=thread,
    )
    digest = hashlib.sha256()
    for name, source in sorted(used.items()):
        digest.update(name.encode())
        digest.update(b"\x00")
        digest.update(source.encode())
        digest.update(b"\x00")
    return preamble + "\n", digest.hexdigest()[:12]

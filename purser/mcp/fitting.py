"""Fitting a list into a bounded MCP answer (#738, DESIGN §10).

A tool whose complete answer is a short table of computed rows may exceed
guardrail 6's target up to a character bound DESIGN §10 names for it. Such
a tool lists whole rows while the answer stays within its bound, counts the
rest and says where the next page starts: never a row cut short, never an
answer longer than the bound.
"""

import json
from typing import Any


def fit_items(
    out: dict[str, Any],
    holder: dict[str, Any],
    key: str,
    items: list[dict[str, Any]],
    offset: int = 0,
    *,
    max_items: int,
    max_chars: int,
) -> None:
    """``holder[key]`` (inside ``out``): ``items`` in order from ``offset``,
    up to ``max_items`` and while ``out`` stays within ``max_chars``
    characters of JSON; ``holder[key + "_omitted"]`` counts those after the
    page, ``holder[key + "_next_offset"]`` (only when there are any) is
    where the next page starts, and ``out["truncated"]`` says whether this
    list or one fitted before it left anything out. Measured with the
    longest those three can be (every item omitted, the largest offset,
    ``false``), so the final answer is never longer than what was measured.
    Fit the lists in the order they should be served: an earlier one takes
    room first."""
    before = bool(out.get("truncated", False))
    page = items[offset:]
    listed: list[dict[str, Any]] = []
    holder[key] = listed
    holder[f"{key}_omitted"] = len(page)
    holder[f"{key}_next_offset"] = len(items)
    out["truncated"] = False
    for item in page[:max_items]:
        listed.append(item)
        if len(json.dumps(out)) > max_chars:
            listed.pop()
            break
    rest = len(page) - len(listed)
    holder[f"{key}_omitted"] = rest
    if rest:
        holder[f"{key}_next_offset"] = offset + len(listed)
    else:
        del holder[f"{key}_next_offset"]
    out["truncated"] = before or rest > 0


def reserve(holder: dict[str, Any], key: str, items: list[dict[str, Any]]) -> None:
    """Hold the room a list fitted later can need at least (none listed,
    every item omitted, the largest offset), so a list fitted before it
    never takes that room: call it for every later list first."""
    holder[key] = []
    holder[f"{key}_omitted"] = len(items)
    holder[f"{key}_next_offset"] = len(items)

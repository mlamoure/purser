"""Load-proof time bounds for the import path's linear-time tests (#1018).

A budget in absolute seconds fails when the host is busy with other work (a
saturated CI runner), however wide its margin. These tests time the shape
they guard (the attack) against a control of the same size, in the same
test and process, and assert a ratio: load slows both alike. The control
is a shape every version of the code handles in linear time, so the code a
test guards, back in its quadratic form, is many times over the ratio at
the chosen size, while the fixed code stays near 1.

The ceiling is 6x. The fixed code measured 0.2x to 1.7x, and once 2.8x on a
host with every core busy; the code each test guards measured 22x (the
cross-day pairing) to thousands of times, so 6x leaves room on both sides.

Each figure is the best of five runs, the two shapes interleaved, so a
burst of load during one run decides nothing. A ratio far over the limit
after the first round fails at once: the replaced code would otherwise run
its slow shape several times over.
"""

import gc
import math
import time
from collections.abc import Callable
from typing import Any


def _seconds(call: Callable[[], Any]) -> float:
    gc.collect()
    started = time.perf_counter()
    call()
    return time.perf_counter() - started


def assert_like_control(
    attack: Callable[[], Any],
    control: Callable[[], Any],
    *,
    what: str,
    at_most: float = 6.0,
    runs: int = 5,
) -> float:
    """Assert that ``attack`` takes at most ``at_most`` times what
    ``control`` takes, each the best of ``runs``; return the ratio."""
    best_attack = best_control = math.inf
    for _ in range(runs):
        best_control = min(best_control, _seconds(control))
        best_attack = min(best_attack, _seconds(attack))
        if best_attack > 10 * at_most * best_control:
            break  # far over: another round would not bring it back
    ratio = best_attack / best_control
    print(f"{what}: {best_attack:.3f} s against {best_control:.3f} s, {ratio:.2f}x")
    assert ratio <= at_most, (
        f"{what}: {best_attack:.3f} s against {best_control:.3f} s for the control of the "
        f"same size, {ratio:.1f}x (at most {at_most}x)"
    )
    return ratio

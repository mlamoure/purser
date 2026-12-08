"""How a decimal is spelled when Purser writes it out (#1211 follow-up).

Python's ``str(Decimal)`` switches to exponent notation for a value below
10^-6 or a zero with more than six places: a NUMERIC(24,10) zero read from
Postgres is ``Decimal('0E-10')`` and prints ``"0E-10"``, a ten-place tick
``"1E-10"``. ``plain`` never does: it spells the value at its own scale, so a
stored figure reads at its column's (``"0.0000000000"``, ``"0.0000000001"``,
a NUMERIC(20,4) amount exactly as ``str`` gave it), and a zero is never
negative. ``PlainDecimal`` is the decimal type of every REST model field:
it validates as a ``Decimal`` and serializes to JSON through ``plain``.
"""

from decimal import Decimal
from typing import Annotated, Any, overload

from pydantic import PlainSerializer


@overload
def plain(value: Decimal) -> str: ...
@overload
def plain(value: None) -> None: ...
def plain(value: Decimal | None) -> str | None:
    """``value`` as text with no exponent, at its own scale; a zero is
    unsigned. None stays None."""
    if value is None:
        return None
    if value == 0:
        value = abs(value)  # -0E-10 -> 0E-10
    return format(value, "f")


PlainDecimal = Annotated[Decimal, PlainSerializer(plain, return_type=str, when_used="json")]


def json_default(value: Any) -> str:
    """``json.dumps``'s ``default`` for a command's printed answer: a
    decimal through ``plain``, anything else as ``str``."""
    return plain(value) if isinstance(value, Decimal) else str(value)

"""Dictionary keys for numbers a file or a request chose (issue #1006).

Python hashes a number by its value modulo the prime 2**61 - 1, the same in
every process: every multiple of 2305843009213693951 hashes to 0, and so
does every multiple of 2.305843009213693951. A dict or set keyed by such
numbers (or by tuples holding them, whose hash is built from their
elements') puts them all on one probe chain, so n inserts cost n**2
comparisons. A file's amounts are attacker-chosen, and the parsers accept
these. A ``str`` hash is randomized per process (``PYTHONHASHSEED``), so a
key that spells the number as text cannot be aimed at.

``number_key`` spells a ``Decimal`` canonically: two values get the same key
exactly when they are equal (``5``, ``5.0`` and ``5.00`` are one key, as
they are one ``Decimal`` key; ``0`` and ``-0`` too), with no rounding (it
reads the digits from ``as_tuple``; ``normalize`` would round past the
context's 28 digits). So a collection keyed by it groups exactly as one
keyed by the ``Decimal`` did.

Pure: no I/O.
"""

from decimal import Decimal


def number_key(value: Decimal) -> str:
    """The canonical spelling of ``value``: sign, significant digits without
    trailing zeros, and the exponent of the last of them."""
    if not value.is_finite():
        return str(value)  # NaN and infinities: never equal-but-differently-spelled
    sign, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)  # finite
    end = len(digits)
    while end and digits[end - 1] == 0:
        end -= 1
    if not end:
        return "0"  # every zero, of either sign and any exponent, is equal
    exponent += len(digits) - end
    start = 0
    while digits[start] == 0:
        start += 1
    text = "".join(map(str, digits[start:end]))
    return f"{'-' if sign else ''}{text}e{exponent}"

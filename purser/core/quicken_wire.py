"""The parsed Quicken file as JSON, both ways, by its declared types (#878).

The reader runs in a child process (``purser.quicken_reader``) and hands
its result to the server as JSON: a format whose loading runs no code,
unlike pickle. The parent decodes it strictly against the dataclasses'
declared field types, so a child that returns anything else (a wrong type,
a missing or extra field, a number or text of unbounded size, text that is
not valid Unicode, a date outside the reader's range, nesting deeper than
the form has, which is parsed with a bounded stack) is refused, never
trusted. The parent re-applies the
reader's own value bounds (decimals, dates, text): it does not rely on the
child having done so.

Encoding by declared type: ``Decimal`` as its text, ``date`` as ISO text,
``Fraction`` as ``[numerator, denominator]``, a dataclass as an object of
its fields, ``list``/``tuple``/``set`` as an array (a set sorted), a
``dict`` as an array of ``[key, value]`` pairs (keys may be tuples), and
``X | None`` as null or ``X``.

Each type's encoder and decoder is built once and cached (resolving a
dataclass's type hints per object cost more than reading the file). A
decoder replaces each array item by its decoded value in place, so the
parsed JSON and the result are not both held whole. mypy-strict
(``purser.core``).
"""

import dataclasses
import functools
import json
import threading
import types
import typing
from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from purser.core.quicken_mac import EARLIEST_DATE, LATEST_DATE

# Bounds the parent applies to what it decodes. A decimal is short and of a
# magnitude the reader can produce (an amount, a share count, a price, a
# day's sum of them); a split term is a small integer; a text no longer
# than the largest value the reader may take from the file; an array no
# longer than any file the server would read.
_DECIMAL_TEXT_LIMIT = 100
_DECIMAL_LARGEST_EXPONENT = 20
_DECIMAL_SMALLEST_EXPONENT = -20
_INTEGER_LIMIT = 10**30
TEXT_LIMIT = 16 * 1024 * 1024
ARRAY_LIMIT = 20_000_000

Encoder = Callable[[Any], Any]
Decoder = Callable[[Any], Any]


class WireError(ValueError):
    """What the child returned does not match the declared types."""


def encode(value: Any, kind: Any) -> Any:
    """``value`` as JSON-ready data, by its declared type ``kind``."""
    return _encoder(kind)(value)


def decode(data: Any, kind: Any) -> Any:
    """``data`` (parsed JSON) as a value of the declared type ``kind``;
    raises :class:`WireError` for anything that does not match it. Arrays
    in ``data`` are reused for the result (their items replaced)."""
    return _decoder(kind)(data)


def _optional(kind: Any) -> Any:
    """The ``X`` of ``X | None``; None for any other type."""
    if typing.get_origin(kind) in (types.UnionType, typing.Union):
        (inner,) = [arg for arg in typing.get_args(kind) if arg is not type(None)]
        return inner
    return None


def _dataclass_fields(kind: type) -> list[tuple[str, Any]]:
    hints = typing.get_type_hints(kind)
    return [(f.name, hints[f.name]) for f in dataclasses.fields(kind)]


@functools.cache
def _encoder(kind: Any) -> Encoder:
    inner = _optional(kind)
    if inner is not None:
        encode_inner = _encoder(inner)
        return lambda value: None if value is None else encode_inner(value)
    if dataclasses.is_dataclass(kind) and isinstance(kind, type):
        fields = [(name, _encoder(hint)) for name, hint in _dataclass_fields(kind)]
        return lambda value: {name: enc(getattr(value, name)) for name, enc in fields}
    if kind is Decimal:
        return str
    if kind is date:
        return lambda value: value.isoformat()
    if kind is Fraction:
        return lambda value: [value.numerator, value.denominator]
    if kind in (str, int, bool):
        return lambda value: value
    origin, args = typing.get_origin(kind), typing.get_args(kind)
    if origin is list or (origin is tuple and len(args) == 2 and args[1] is Ellipsis):
        item = _encoder(args[0])
        return lambda value: [item(v) for v in value]
    if origin is set:
        item = _encoder(args[0])
        return lambda value: sorted(item(v) for v in value)
    if origin is tuple:
        items = [_encoder(arg) for arg in args]
        return lambda value: [enc(v) for enc, v in zip(items, value, strict=True)]
    if origin is dict:
        key, val = _encoder(args[0]), _encoder(args[1])
        return lambda value: [[key(k), val(v)] for k, v in value.items()]
    raise TypeError(f"no wire form for {kind!r}")


def _array(data: Any, kind: Any) -> list[Any]:
    if not isinstance(data, list):
        raise WireError(f"{kind!r}: not an array")
    if len(data) > ARRAY_LIMIT:
        raise WireError(f"{kind!r}: too long")
    return data


def _in_place(data: list[Any], item: Decoder) -> list[Any]:
    """Each item replaced by its decoded value, so the parsed item can be
    freed as soon as it is decoded."""
    for index, value in enumerate(data):
        data[index] = item(value)
    return data


@functools.cache
def _decoder(kind: Any) -> Decoder:
    inner = _optional(kind)
    if inner is not None:
        decode_inner = _decoder(inner)
        return lambda data: None if data is None else decode_inner(data)
    if dataclasses.is_dataclass(kind) and isinstance(kind, type):
        return _dataclass_decoder(kind)
    if kind is Decimal:
        return _decimal
    if kind is date:
        return _date
    if kind is Fraction:
        return _fraction
    if kind is bool:
        return _boolean
    if kind is int:
        return _int
    if kind is str:
        return _text
    origin, args = typing.get_origin(kind), typing.get_args(kind)
    if origin is list:
        item = _decoder(args[0])
        return lambda data: _in_place(_array(data, kind), item)
    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
        item = _decoder(args[0])
        return lambda data: tuple(_in_place(_array(data, kind), item))
    if origin is set:
        item = _decoder(args[0])
        return lambda data: set(_in_place(_array(data, kind), item))
    if origin is tuple:
        items = [_decoder(arg) for arg in args]

        def fixed(data: Any) -> tuple[Any, ...]:
            data = _array(data, kind)
            if len(data) != len(items):
                raise WireError(f"{kind!r}: wrong length")
            return tuple(dec(v) for dec, v in zip(items, data, strict=True))

        return fixed
    if origin is dict:
        key, val = _decoder(args[0]), _decoder(args[1])

        def mapping(data: Any) -> dict[Any, Any]:
            out: dict[Any, Any] = {}
            pairs = _array(data, kind)
            for index, pair in enumerate(pairs):
                if not isinstance(pair, list) or len(pair) != 2:
                    raise WireError(f"{kind!r}: not a pair")
                out[key(pair[0])] = val(pair[1])
                pairs[index] = None
            return out

        return mapping
    raise TypeError(f"no wire form for {kind!r}")


def _dataclass_decoder(kind: type) -> Decoder:
    fields = [(name, _decoder(hint)) for name, hint in _dataclass_fields(kind)]
    names = {name for name, _dec in fields}

    def instance(data: Any) -> Any:
        if not isinstance(data, dict) or data.keys() != names:
            raise WireError(f"{kind.__name__}: not its fields")
        return kind(**{name: dec(data[name]) for name, dec in fields})

    return instance


def _decimal(data: Any) -> Decimal:
    if not isinstance(data, str) or len(data) > _DECIMAL_TEXT_LIMIT:
        raise WireError("not a decimal")
    try:
        number = Decimal(data)
    except InvalidOperation as exc:
        raise WireError("not a decimal") from exc
    # A number's magnitude is bounded; a zero has none, so its exponent is
    # (``0E+999999999``). A nonzero number's exponent is not bounded beyond
    # its magnitude and the text limit: the reader passes a share count
    # through unrounded (``repr`` of the stored float, such as
    # 0.000059999999999999995, exponent -21).
    if not number.is_finite():
        raise WireError("not a decimal the reader writes")
    bounded = number.adjusted() if number else number.as_tuple().exponent
    if not isinstance(bounded, int) or not (
        _DECIMAL_SMALLEST_EXPONENT <= bounded <= _DECIMAL_LARGEST_EXPONENT
    ):
        raise WireError("not a decimal the reader writes")
    return number


def _date(data: Any) -> date:
    """A date, within the reader's own range (a date outside it is no
    date to the reader)."""
    if not isinstance(data, str) or len(data) != 10:
        raise WireError("not a date")
    try:
        day = date.fromisoformat(data)
    except ValueError as exc:
        raise WireError("not a date") from exc
    if not EARLIEST_DATE <= day <= LATEST_DATE:
        raise WireError("not a date the reader writes")
    return day


def _fraction(data: Any) -> Fraction:
    if not (
        isinstance(data, list)
        and len(data) == 2
        and all(_integer(part) for part in data)
        and data[1] > 0
    ):
        raise WireError("not a fraction")
    return Fraction(data[0], data[1])


def _boolean(data: Any) -> bool:
    if not isinstance(data, bool):
        raise WireError("not a boolean")
    return data


def _int(data: Any) -> int:
    if not _integer(data):
        raise WireError("not an integer")
    return int(data)


def _text(data: Any) -> str:
    """Text, bounded, and valid Unicode (no lone surrogate, which a JSON
    escape can carry and which would fail later, writing it)."""
    if not isinstance(data, str) or len(data) > TEXT_LIMIT:
        raise WireError("not text")
    try:
        data.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise WireError("not valid Unicode") from exc
    return data


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and abs(value) < _INTEGER_LIMIT


def _no_constant(text: str) -> Any:
    raise WireError(f"{text} is not JSON this reader writes")


def _no_float(text: str) -> Any:
    raise WireError("a float is not JSON this reader writes")


# The parser runs on a thread of its own with this stack, whatever the
# process's stack limit (the command's main thread may have none): its
# recursion guard then stops a deeply nested text at a few thousand levels
# and tens of MiB, instead of growing with the depth. Anything nested deeper
# than the wire form itself (under ten levels) is refused by ``decode``,
# which follows the declared types level by level.
_PARSE_STACK_BYTES = 8 * 1024 * 1024
_PARSE_THREAD_START = threading.Lock()


def loads(text: bytes | bytearray) -> Any:
    """Parse the child's JSON on a thread with a bounded stack (see
    ``_PARSE_STACK_BYTES``): no NaN or Infinity, no floats (nothing the
    reader writes is one)."""
    outcome: dict[str, Any] = {}

    def parse() -> None:
        try:
            outcome["value"] = json.loads(text, parse_constant=_no_constant, parse_float=_no_float)
        except (ValueError, RecursionError, MemoryError) as exc:  # incl. WireError, bad UTF-8
            outcome["error"] = exc

    parser = threading.Thread(target=parse, name="quicken-wire-parse", daemon=True)
    with _PARSE_THREAD_START:  # the stack size is the process's, for threads it starts
        previous = threading.stack_size(_PARSE_STACK_BYTES)
        try:
            parser.start()
        finally:
            threading.stack_size(previous)
    parser.join()
    if "value" not in outcome:
        raise WireError("not JSON this reader writes") from outcome.get("error")
    return outcome["value"]

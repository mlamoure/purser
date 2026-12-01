"""The nearest free item to a day (issue #1006).

Several import passes pair rows the same way: for each row, the free item of
one key (an amount; an account and an amount) dated nearest the row within a
window of days, the earlier day first when two are as near, then a fixed
order within a day; each item pairs once. Scanning every item for every row
cost rows times items. :class:`NearestByDay` answers one query with at most
``2 * reach + 1`` day lookups and skips taken items through path-compressed
next pointers, so a pass costs about its rows times its window.

Pure: no I/O.
"""

from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass
from datetime import date


class _Day[T]:
    """One key's items on one day, in the caller's order."""

    __slots__ = ("groups", "items", "nxt", "run_end")

    def __init__(self) -> None:
        self.items: list[T] = []
        self.groups: list[Hashable] = []
        self.nxt: list[int] = []
        self.run_end: list[int] = []

    def seal(self) -> None:
        n = len(self.items)
        # nxt[i] == i: item i is free (n is the end); a taken item points on.
        self.nxt = list(range(n + 1))
        # The end of the run of equal groups item i is in.
        self.run_end = [n] * n
        for i in range(n - 2, -1, -1):
            if self.groups[i] == self.groups[i + 1]:
                self.run_end[i] = self.run_end[i + 1]
            else:
                self.run_end[i] = i + 1
        if n:
            self.run_end[n - 1] = n

    def free(self, i: int) -> int:
        """The first free position at or after ``i`` (``len`` when none)."""
        root = i
        nxt = self.nxt
        while nxt[root] != root:
            root = nxt[root]
        while nxt[i] != root:
            nxt[i], i = root, nxt[i]
        return root

    def first(self, avoid: Hashable | None, skip: Callable[[T], bool] | None) -> int | None:
        i = self.free(0)
        n = len(self.items)
        while i < n:
            if avoid is not None and self.groups[i] == avoid:
                i = self.free(self.run_end[i])
                continue
            if skip is not None and skip(self.items[i]):
                i = self.free(i + 1)
                continue
            return i
        return None


@dataclass(frozen=True)
class Found[T]:
    """An item :meth:`NearestByDay.nearest` found, ``apart`` days from the
    day asked for. :meth:`take` marks it taken."""

    item: T
    apart: int
    _day: _Day[T]
    _position: int

    def take(self) -> None:
        self._day.nxt[self._position] = self._position + 1


class NearestByDay[T]:
    """Items by key and day, each day's in the order they were given.

    ``group`` (optional) names an item's group; a query may avoid one group.
    Within a key and day, each group's items must be given together (one
    run per group): a query skips the avoided group's run in one step.
    ``ident`` (optional) names an item, so :meth:`discard` can take it by
    name when another pass used it."""

    def __init__(
        self,
        items: Iterable[tuple[Hashable, date, T]],
        *,
        group: Callable[[T], Hashable] | None = None,
        ident: Callable[[T], Hashable] | None = None,
    ) -> None:
        self._days: dict[tuple[Hashable, int], _Day[T]] = {}
        self._where: dict[Hashable, tuple[_Day[T], int]] = {}
        for key, day, item in items:
            bucket = self._days.get((key, day.toordinal()))
            if bucket is None:
                bucket = self._days[(key, day.toordinal())] = _Day()
            if ident is not None:
                self._where[ident(item)] = (bucket, len(bucket.items))
            bucket.items.append(item)
            bucket.groups.append(group(item) if group is not None else None)
        for bucket in self._days.values():
            bucket.seal()

    def nearest(
        self,
        key: Hashable,
        day: date,
        reach: int,
        *,
        avoid: Hashable | None = None,
        skip: Callable[[T], bool] | None = None,
    ) -> Found[T] | None:
        """The free item of ``key`` dated nearest ``day``, at most ``reach``
        days away: the earlier day first when two are as near, then the
        first in order within the day. An item of group ``avoid``, or one
        ``skip`` refuses, is passed over (and stays free)."""
        ordinal = day.toordinal()
        for apart in range(reach + 1):
            for when in (ordinal,) if apart == 0 else (ordinal - apart, ordinal + apart):
                bucket = self._days.get((key, when))
                if bucket is None:
                    continue
                position = bucket.first(avoid, skip)
                if position is not None:
                    return Found(bucket.items[position], apart, bucket, position)
        return None

    def discard(self, name: Hashable) -> None:
        """Take the item named ``name`` (by ``ident``), if it is indexed."""
        where = self._where.get(name)
        if where is not None:
            bucket, position = where
            bucket.nxt[position] = position + 1

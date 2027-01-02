"""The tags a file import brings (issue #1728, decision 520, DESIGN §7.2): a
QIF class and a Quicken for Mac tag.

The file names them; an existing tag of that name, in any case, is used as it
is, and the others are created. They go only on what the import adds to the
ledger, so importing a file again creates no tag and puts none on a row an
earlier import brought in.
"""

import uuid
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY, TEXT
from sqlalchemy.orm import Session

from purser import tags
from purser.models import Tag


class ImportTags:
    """The tags on the transactions one import adds. ``rows``: per
    transaction, the names on it and on its lines."""

    def __init__(self, session: Session, rows: Sequence[Collection[str]]) -> None:
        self.session = session
        names = list(dict.fromkeys(name for row in rows for name in row))
        # As the database compares two names.
        self._key: dict[str, str] = {}
        if names:
            given = func.unnest(literal(names, ARRAY(TEXT))).column_valued("name")
            pairs = session.execute(select(given, func.lower(given)))
            self._key = {name: key for name, key in pairs}
        self._name: dict[str, str] = {}  # the file's first spelling of each
        for name in names:
            self._name.setdefault(self._key[name], name)
        self._count = Counter(key for row in rows for key in {self._key[name] for name in row})
        self._tag = self._existing()
        self._new = self._name.keys() - self._tag.keys()
        self._on: dict[uuid.UUID, tuple[uuid.UUID, ...]] = {}
        self._joined: list[uuid.UUID] = []

    def _existing(self) -> dict[str, Tag]:
        if not self._name:
            return {}
        found = self.session.execute(select(func.lower(Tag.name), Tag))
        return {key: tag for key, tag in found if key in self._name}

    def report(self) -> list[dict[str, Any]]:
        """Each tag, by name, and how many of the transactions have it: the
        same from the preview and the commit of one request."""
        shown = [
            {
                "name": self._name[key] if key in self._new else self._tag[key].name,
                "transactions": count,
                "created": key in self._new,
            }
            for key, count in self._count.items()
        ]
        return sorted(shown, key=lambda row: (row["name"].casefold(), row["name"]))

    def create(self, descriptions: Mapping[str, str], *, token_id: uuid.UUID | None) -> None:
        """Create the tags that do not exist, by name, each in the next color
        and with the file's description of it."""
        if not self._name:
            return
        # The tags used are not merged or deleted until the import is done. The
        # list is held only to add to it: an import can take minutes.
        used = [tag.id for tag in self._tag.values()]
        if self._new or len(tags.by_ids(self.session, used, hold=True)) < len(used):
            tags.lock(self.session)
            self._tag = self._existing()
            self._new = self._name.keys() - self._tag.keys()
        about = {name.lower(): text for name, text in descriptions.items()}
        names = sorted((self._name[key] for key in self._new), key=lambda n: (n.casefold(), n))
        made = tags.create_many(
            self.session, [(name, about.get(name.lower())) for name in names], token_id=token_id
        )
        self._tag |= {self._key[name]: tag for name, tag in zip(names, made, strict=True)}

    def ids(self, names: Collection[str]) -> tuple[uuid.UUID, ...]:
        return tuple(dict.fromkeys(self._tag[self._key[name]].id for name in names))

    def on(self, tx_id: uuid.UUID, names: Collection[str], *, joined: bool = False) -> None:
        """Transaction ``tx_id`` gets these. ``joined``: it took in a row an
        earlier import brought, with what was put on that row and taken off."""
        if names:
            self._on[tx_id] = self.ids(names)
            if joined:
                self._joined.append(tx_id)

    def on_lines(self, tx_id: uuid.UUID) -> None:
        """Split ``tx_id`` was made with tags on its lines."""
        self._on[tx_id] = ()

    def put(self, *, token_id: uuid.UUID | None) -> None:
        tags.from_import(self.session, self._on, joined=self._joined, token_id=token_id)

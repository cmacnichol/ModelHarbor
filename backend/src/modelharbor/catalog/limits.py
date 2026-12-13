"""Text lengths, read from the columns that store the text (issue 71).

PostgreSQL refuses a value longer than its `String(n)` column, where SQLite keeps it. Text
from an agent, a scanned file name or the source is checked against the column it lands in,
with the length read from the column itself, so the schema and the checks cannot drift:

- an identifier (a path, a key, a repository, a commit, an engine name: anything used to find
  or match something) is refused with a message that names it and the limit, never cut;
- display text (a reason, an error, a step, a version string) is cut to the column.

Request models take the same lengths with `max_length=size(Column.attr)`.
"""

from __future__ import annotations

from typing import Any

SHOWN = 80  # characters of a refused value quoted in the message


def size(*columns: Any) -> int:
    """The length of a `String(n)` column, the smallest when several store the same text."""
    return min(c.property.columns[0].type.length for c in columns)


def cut(value: str | None, *columns: Any) -> str | None:
    """Display text cut to fit its column (None stays None)."""
    return None if value is None else value[:size(*columns)]


class TooLong(ValueError):
    """An identifier longer than the column that stores it."""

    def __init__(self, what: str, value: str, limit: int):
        self.what, self.limit, self.length = what, limit, len(value)
        super().__init__(f"{what} is longer than {limit} characters ({len(value)}): "
                         f"{shown(value)}")


def shown(value: str) -> str:
    """`value` to quote in a message: its first SHOWN characters."""
    return value if len(value) <= SHOWN else value[:SHOWN] + "…"


def problem(what: str, value: str | None, *columns: Any) -> TooLong | None:
    """Why `value` cannot be stored in its column, or None when it fits."""
    limit = size(*columns)
    if value is not None and len(value) > limit:
        return TooLong(what, value, limit)
    return None


def check(what: str, value: str | None, *columns: Any) -> None:
    """Raise TooLong when the identifier `value` does not fit its column."""
    err = problem(what, value, *columns)
    if err is not None:
        raise err

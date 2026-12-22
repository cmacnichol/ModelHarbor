"""The user's tags on Library models (CONTEXT.md, "Tag"; docs/model-browser.md, "Tags").

Short labels the user puts on an artifact, under the rules of the note: only the user's own
actions in the Library write them. Tags compare ignoring case, and the library holds one
spelling of each: a tag already in use keeps the spelling it has, and only a rename changes
it. Nothing here commits; the caller does.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import TAG_MAX, TAGS_MAX, Artifact


class TagError(ValueError):
    """A tag that is refused, with the reason for the user."""


class UnknownTag(TagError):
    """No model carries this tag."""


def clean(tag: str) -> str:
    """The tag as it is stored: trimmed, inner white space as single spaces. Raises
    TagError for an empty or over-long one."""
    text = " ".join(tag.split())
    if not text:
        raise TagError("a tag cannot be empty")
    if len(text) > TAG_MAX:
        raise TagError(f"a tag is at most {TAG_MAX} characters; this one has {len(text)}")
    return text


def key(tag: str) -> str:
    """What two tags are compared by. `lower`, not `casefold`: the Library's filters compare
    tags in the browser, which has only the former (`tagKey` in libraryFilter.ts)."""
    return " ".join(tag.split()).lower()


def _tagged(session: Session) -> list[Artifact]:
    """Every artifact with a tag, superseded and removed ones included."""
    return [a for a in session.scalars(select(Artifact).order_by(Artifact.id)) if a.tags]


def _sorted(tags: Iterable[str]) -> list[str]:
    return sorted(tags, key=lambda t: (key(t), t))


def normalise(session: Session, tags: Iterable[str]) -> list[str]:
    """A model's tags as they are stored: each clean, none twice, in the spelling the
    library already uses, sorted. Raises TagError when one is refused or there are too
    many."""
    spelling = {key(t): t for a in _tagged(session) for t in a.tags or []}
    out: dict[str, str] = {}
    for tag in tags:
        text = clean(tag)
        out.setdefault(key(text), spelling.get(key(text), text))
    if len(out) > TAGS_MAX:
        raise TagError(f"a model has at most {TAGS_MAX} tags; this would be {len(out)}")
    return _sorted(out.values())


def rename(session: Session, tag: str, to: str) -> tuple[str, int]:
    """Rename a tag on every artifact that carries it, superseded and removed ones included.
    Another tag's name merges the two, in that tag's spelling; the same name in other letter
    case changes the spelling. Returns the name as stored and how many artifacts carried
    the old one."""
    name = clean(to)
    rows = _tagged(session)
    if key(name) != key(tag):
        name = next((t for a in rows for t in a.tags or [] if key(t) == key(name)), name)
    return name, _replace(rows, tag, name)


def delete(session: Session, tag: str) -> int:
    """Take a tag off every artifact, superseded and removed ones included. Returns how
    many carried it."""
    return _replace(_tagged(session), tag, None)


def _replace(rows: list[Artifact], tag: str, name: str | None) -> int:
    carrying = [a for a in rows if key(tag) in {key(t) for t in a.tags or []}]
    if not carrying:
        raise UnknownTag(f"no model has the tag {tag.strip()!r}")
    for a in carrying:
        gone = {key(tag)} | ({key(name)} if name is not None else set())
        kept = [t for t in a.tags or [] if key(t) not in gone]
        a.tags = _sorted(kept + ([name] if name is not None else [])) or None
    return len(carrying)

"""Views: folders of links that let oMLX find an MLX build stored deeper than it looks
(docs/host-agent.md, "Views for builds oMLX cannot reach", issue 268).

A view is `<model folder>/mlx-views/<name>`, and holds nothing but links to files of one
build below `<model folder>/hf`. oMLX's whole model list fails while it can see a view whose
files are gone, so a view only ever appears and goes away by one rename: it is built in, and
taken away to, a folder beside it that no engine reads. Whoever changes a file takes away
every view that leads to it first (`hide_for`, called by the executor).

Nothing here follows a link to change what it leads to. Files are only looked at, before a
view shows them. No database: the service says which views are wanted.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import posixpath
import re
import secrets
import stat
import threading
import time
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from modelharbor.agent.spec import VIEWS_HIDDEN, VIEWS_ROOT
from modelharbor.agent.transfer import (
    LITTER,
    TransferError,
    long_path,
    real_path,
    safe_relative,
    under,
)

log = logging.getLogger("modelharbor.agent")

LIBRARY = "hf"          # the only folder a view leads into
EVERY_S = 600.0         # how often a pass is asked for though nothing seems missing
LEASE_SHARE = 0.8       # no view appears in the last part of the time the tier is held
DEPTH_MAX = 8           # folders inside a view; a deeper one is not read as a view
_NO_PRIVILEGE = 1314    # Windows: this account may not create symbolic links


class ViewError(TransferError):
    """Why a view cannot be made, or could not be taken away."""


@dataclass(frozen=True)
class ViewFile:
    link: str     # where the link is, relative to the view
    path: str     # the file it leads to, relative to the artifact's library folder
    size: int


@dataclass(frozen=True)
class ViewSpec:
    """One wanted view, as the service describes it. The agent checks every name in it."""

    name: str
    folder: str                      # the artifact's library folder
    files: tuple[ViewFile, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "folder": self.folder,
                "files": [[f.link, f.path, f.size] for f in self.files]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ViewSpec:
        return cls(str(data["name"]), str(data["folder"]), tuple(
            ViewFile(str(link), str(path), int(size)) for link, path, size in data["files"]))


@dataclass
class Tended:
    """What a pass left: the wanted views that are there, and why each other one is not."""

    made: list[str] = field(default_factory=list)
    problems: dict[str, str] = field(default_factory=dict)


# ------------------------------------------------------------------ links
# The only calls that touch a link, so tests can stand in for them where the system refuses.
def is_link(path: Path) -> bool:
    return path.is_symlink()


def read_link(path: Path) -> str:
    return os.readlink(path)


def make_link(target: str, path: Path) -> None:
    # Windows does not follow a relative link whose text has forward slashes.
    os.symlink(target.replace("/", os.sep), path)


def is_whole(path: Path) -> bool:
    """The link leads to a file."""
    return path.is_file()


def _key(path: str) -> str:
    """A path as a volume that ignores case and Unicode form compares it."""
    return unicodedata.normalize("NFC", path).casefold()


def _litter(name: str) -> bool:
    return name in LITTER or name.startswith("._")


def _own_folder(root: Path, name: str) -> Path | None:
    """The views folder (or the hidden one) when it is there as a real folder. A link or a
    file under that name is somebody else's: refused, so nothing is done through it."""
    folder = root / name
    try:
        mode = os.lstat(folder).st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(mode) or is_link(folder) or os.path.isjunction(folder):
        raise ViewError(f"{folder} is not a folder of its own, so no view is made or removed "
                        "there")
    return folder


def _entries(view: Path, rel: str = "", depth: int = 0) -> Iterator[tuple[str, Path, bool]]:
    """(path in the view, entry, is it a link) of everything in a view that is not a folder.
    A link to a folder is an entry; it is never entered."""
    for entry in sorted(view.iterdir()):
        path = f"{rel}{entry.name}"
        if is_link(entry):
            yield path, entry, True
        elif os.path.isjunction(entry) or not stat.S_ISDIR(os.lstat(entry).st_mode):
            yield path, entry, False
        elif depth >= DEPTH_MAX:
            raise ViewError(f"{entry} is nested too deep for a view")
        else:
            yield from _entries(entry, f"{path}/", depth + 1)


def _leads_to(name: str, link: str, target: str) -> str | None:
    """Where the link at `link` in view `name` leads, relative to the model folder, by its
    text alone. None when that is outside the library folders."""
    target = target.replace("\\", "/") if os.name == "nt" else target
    if posixpath.isabs(target) or re.match(r"[A-Za-z]:", target):
        return None
    path = posixpath.normpath(posixpath.join(VIEWS_ROOT, name, posixpath.dirname(link), target))
    return path if path.startswith(LIBRARY + "/") else None


def _target(folder: str, file: ViewFile) -> str:
    """The text of a link: relative, so it is right wherever the tier is mounted, and the same
    in the hidden folder as in the views folder, which are equally deep."""
    return "../" * (2 + file.link.count("/")) + f"{folder}/{file.path}"


def _views(root: Path) -> list[Path]:
    folder = _own_folder(root, VIEWS_ROOT)
    if folder is None:
        return []
    return [e for e in sorted(folder.iterdir()) if not e.name.startswith(".")
            and not is_link(e) and not os.path.isjunction(e) and e.is_dir()]


# ------------------------------------------------------------------ away
def _hidden(root: Path) -> Path:
    folder = _own_folder(root, VIEWS_HIDDEN)
    if folder is None:
        folder = root / VIEWS_HIDDEN
        folder.mkdir(exist_ok=True)
    return folder


def _hide(root: Path, view: Path) -> None:
    """Take a view away in one step: a reader sees it whole or not at all."""
    away = _hidden(root) / f"away-{secrets.token_hex(8)}"
    try:
        os.rename(view, away)
    except FileNotFoundError:
        return
    log.info("view %s taken away", view.name)
    _discard(away)


def _discard(folder: Path) -> None:
    """Delete a hidden view: its links themselves, then its empty folders. A regular file in
    it is not the agent's (macOS litter aside), and stays with its folder."""
    try:
        for _, entry, link in list(_entries(folder)):
            if link or _litter(entry.name):
                entry.unlink()
        for top, _, _ in os.walk(folder, topdown=False, followlinks=False):
            os.rmdir(top)
    except (OSError, ViewError) as e:
        log.warning("hidden view %s not deleted: %s", folder.name, e)


def _drop_if_empty(root: Path) -> None:
    """The hidden folder goes when it is empty. The views folder stays: oMLX has its path."""
    with contextlib.suppress(OSError):
        (root / VIEWS_HIDDEN).rmdir()


def hide_for(root: Path, paths: Iterable[str]) -> None:
    """Take away every view that leads to one of `paths` (relative to the model folder),
    before the caller changes any of them. Raises when one cannot be, or cannot be read: the
    caller then changes nothing."""
    root = long_path(root)
    changed = {_key(posixpath.normpath(p.replace("\\", "/").strip("/"))) for p in paths}
    try:
        for view in _views(root):
            if any(link and _touches(view.name, path, read_link(entry), changed)
                   for path, entry, link in _entries(view)):
                _hide(root, view)
        _drop_if_empty(root)
    except ViewError:
        raise
    except OSError as e:
        raise ViewError(f"a view of these files could not be taken away first: {e}") from e


def _touches(name: str, path: str, target: str, changed: set[str]) -> bool:
    where = _leads_to(name, path, target)
    # A link the agent did not write: what it leads to is not known, so the view goes.
    return where is None or _key(where) in changed


def _broken(view: Path) -> bool:
    """A link in the view leads to no file."""
    return any(link and not is_whole(entry) for _, entry, link in _entries(view))


def hide_broken(root: Path) -> bool:
    """Take away every view with a link that leads to no file, such as one whose files were
    deleted by hand. Safe at any time. True when one went."""
    root = long_path(root)
    gone = False
    for view in _views(root):
        try:
            if _broken(view):
                _hide(root, view)
                gone = True
        except (OSError, ViewError) as e:
            log.warning("view %s not checked: %s", view.name, e)
    if gone:
        _drop_if_empty(root)
    return gone


# ------------------------------------------------------------------ made
def _checked(root: Path, spec: ViewSpec) -> dict[str, str]:
    """What a view is to hold: link → its text. Refuses a name or a file that could lead
    anywhere but to a regular file in the artifact's own library folder."""
    if len(safe_relative(spec.name).parts) != 1 or "/" in spec.name or spec.name.startswith("."):
        raise ViewError(f"unsafe name for a view: {spec.name!r}")
    folder = safe_relative(spec.folder)
    if folder.parts[0] != LIBRARY or len(folder.parts) < 2 or folder.as_posix() != spec.folder:
        raise ViewError(f"{spec.folder!r} is not a library folder")
    base = real_path(root)
    if not under(real_path(root / folder), base):
        raise ViewError(f"{spec.folder} leads outside the model folder")
    out: dict[str, str] = {}
    seen: set[str] = set()
    for f in spec.files:
        link, path = safe_relative(f.link), safe_relative(f.path)
        if link.as_posix() != f.link or path.as_posix() != f.path \
                or len(link.parts) > DEPTH_MAX:
            raise ViewError(f"unsafe file path for a view: {f.link!r}")
        if _key(f.link) in seen:
            raise ViewError(f"two files would be {f.link} in the view")
        seen.add(_key(f.link))
        file = root / folder / path
        try:
            st = os.lstat(file)
            # No link on the way: a job that changes the file names it by this same path.
            inside = _key(str(real_path(file))) == _key(str(base / folder / path))
        except OSError as e:
            raise ViewError(f"{f.path} cannot be read: {e.strerror or e}") from e
        if not stat.S_ISREG(st.st_mode) or is_link(file) or not inside:
            raise ViewError(f"{f.path} is not a regular file in {spec.folder}")
        if st.st_size != f.size:
            raise ViewError(f"{f.path} has {st.st_size} bytes, not {f.size}")
        out[f.link] = _target(spec.folder, f)
    if "config.json" not in out:
        raise ViewError("the build has no config.json, so oMLX would not take it for a model")
    # One name cannot be a file and a folder.
    if any(_key(parent) in seen for link in out for parent in _parents(link)):
        raise ViewError("a file and a folder of the view would have one name")
    return out


def _parents(link: str) -> list[str]:
    parts = link.split("/")[:-1]
    return ["/".join(parts[:i + 1]) for i in range(len(parts))]


def _is(view: Path, wanted: Mapping[str, str]) -> bool:
    """The folder holds exactly these links, and each leads to a file."""
    have: dict[str, str] = {}
    for path, entry, link in _entries(view):
        if link:
            have[path] = read_link(entry).replace("\\", "/")
            if not is_whole(entry):
                return False
        elif not _litter(entry.name):
            return False
    return have == dict(wanted)


def _make(root: Path, spec: ViewSpec, wanted: Mapping[str, str],
          may_show: Callable[[], bool]) -> None:
    hidden = _hidden(root)
    new = hidden / f"new-{secrets.token_hex(8)}"
    new.mkdir()
    try:
        for link, target in wanted.items():
            entry = new / Path(*link.split("/"))
            entry.parent.mkdir(parents=True, exist_ok=True)
            make_link(target, entry)
        if not _is(new, wanted):
            raise ViewError("a link does not lead to its file")
        views = _own_folder(root, VIEWS_ROOT)
        if views is None:   # made only now that a build needs one
            views = root / VIEWS_ROOT
            views.mkdir()
        if not may_show():
            raise ViewError("the service did not hold the tier long enough")
        if os.path.lexists(views / spec.name):
            raise ViewError(f"{VIEWS_ROOT}/{spec.name} is there already and is not a view")
        os.rename(new, views / spec.name)
        log.info("view %s made", spec.name)
    except BaseException:
        if new.exists():
            _discard(new)
        raise


def tend(root: Path, wanted: Collection[ViewSpec], keep: Collection[str],
         may_show: Callable[[], bool] = lambda: True) -> Tended:
    """Bring the views folder in line: take away what is broken, wrong or no longer kept,
    clear what a stopped run left, and make each wanted view that is not there. Only while
    the service holds the tier, so that no job changes a file meanwhile; `may_show` says it
    still does, and is asked right before a view appears.

    `keep`: names of views that stay while they are whole, though none is asked for."""
    root = long_path(root)
    out = Tended()
    try:
        if (hidden := _own_folder(root, VIEWS_HIDDEN)) is not None:
            for entry in list(hidden.iterdir()):
                if is_link(entry):
                    entry.unlink()
                elif entry.is_dir():
                    _discard(entry)
        views = {v.name: v for v in _views(root)}
    except (OSError, ViewError) as e:
        out.problems = {s.name: _said(e) for s in wanted}
        return out
    checked: dict[str, dict[str, str]] = {}
    for spec in wanted:
        try:
            checked[spec.name] = _checked(root, spec)
        except (OSError, TransferError) as e:
            out.problems[spec.name] = _said(e)
    for name, view in views.items():
        try:
            entries = list(_entries(view))
            if not any(link for _, _, link in entries):
                continue   # nothing in it is a link: not a view
            stays = _is(view, checked[name]) if name in checked else (
                name in keep and not _broken(view))
            if not stays:
                _hide(root, view)
        except (OSError, ViewError) as e:
            log.warning("view %s not checked: %s", name, e)
            out.problems.setdefault(name, _said(e))
    for spec in wanted:
        if spec.name in out.problems:
            continue
        try:
            view = root / VIEWS_ROOT / spec.name
            if not (os.path.lexists(view) and spec.name in views
                    and _is(view, checked[spec.name])):
                _make(root, spec, checked[spec.name], may_show)
            out.made.append(spec.name)
        except (OSError, TransferError) as e:
            out.problems[spec.name] = _said(e)
            log.warning("view %s not made: %s", spec.name, out.problems[spec.name])
    _drop_if_empty(root)
    return out


def run_pass(root: Path, claimed: Mapping[str, Any], started: float,
             stop: threading.Event) -> Tended:
    """One pass the service gave out at or after `started` (time.monotonic)."""
    until = started + LEASE_SHARE * float(claimed["lease_s"])
    return tend(root, [ViewSpec.from_dict(v) for v in claimed["views"]], claimed["keep"],
                lambda: time.monotonic() < until and not stop.is_set())


def none_made(claimed: Mapping[str, Any], why: str) -> Tended:
    return Tended([], {str(v["name"]): why for v in claimed["views"]})


def _said(e: Exception) -> str:
    if isinstance(e, OSError) and (getattr(e, "winerror", None) == _NO_PRIVILEGE
                                   or e.errno in (errno.EPERM, errno.ENOTSUP)):
        return "this system did not let the agent make a symbolic link"
    return str(e)[:300]


# ------------------------------------------------------------------ read back
def is_view_path(relative: str) -> bool:
    """Whether a path relative to the model folder is in one of the two views folders."""
    top = relative.replace("\\", "/").strip("/").partition("/")[0]
    return _key(top) in (_key(VIEWS_ROOT), _key(VIEWS_HIDDEN))


def name_in(path: str) -> str | None:
    """The name of the view an engine's path is, by the path alone."""
    parts = path.replace("\\", "/").rstrip("/").split("/")
    return parts[-1] if len(parts) >= 2 and _key(parts[-2]) == _key(VIEWS_ROOT) else None


def source_of(root: Path, relative: str) -> str | None:
    """The build folder a view shows, relative to the model folder, or None when its links do
    not say so without doubt: it is then an unknown model, which keeps the in-use guard."""
    parts = relative.replace("\\", "/").strip("/").split("/")
    if len(parts) != 2 or _key(parts[0]) != _key(VIEWS_ROOT):
        return None
    root = long_path(root)
    folders: set[str] = set()
    weights: set[str] = set()     # the folders its weights are in: the build itself
    config: set[str] = set()
    try:
        if _own_folder(root, VIEWS_ROOT) is None or is_link(root / VIEWS_ROOT / parts[1]):
            return None
        for path, entry, link in _entries(root / VIEWS_ROOT / parts[1]):
            if not link:
                if _litter(entry.name):
                    continue
                return None
            where = _leads_to(parts[1], path, read_link(entry))
            if where is None or not is_whole(entry):
                return None
            folders.add(posixpath.dirname(where))
            if "/" not in path and path.lower().endswith((".safetensors", ".npz")):
                weights.add(posixpath.dirname(where))
            elif path == "config.json":
                config.add(posixpath.dirname(where))
    except (OSError, ViewError):
        return None
    found = weights or config
    if len(found) != 1:
        return None
    build = found.pop()
    inside = all(f == build or f.startswith(build + "/") for f in folders)
    return build if inside and build.count("/") >= 2 else None

"""How a tier's paths are written: in the style of the system its storage is on.

Pure string work, no I/O. A root that starts with a drive letter (`C:`) or two slashes
(a network share, `\\\\host\\share`) is a Windows path and uses backslashes; every other
root is a POSIX path and is left as typed, because a backslash is a legal character in
a POSIX file name.
"""

from __future__ import annotations

import re

_WINDOWS = re.compile(r"^(?:[A-Za-z]:|[\\/]{2})")


def is_windows(root: str) -> bool:
    return bool(_WINDOWS.match(root.strip()))


def native_root(root: str) -> str:
    """A tier root with the separators of its own system."""
    root = root.strip()
    return root.replace("/", "\\") if is_windows(root) else root


def native_relative(root: str, relative: str) -> str:
    """A path relative to a tier root (stored with `/`) with that tier's separators."""
    return relative.replace("/", "\\") if is_windows(root) else relative


def display_path(root: str, relative: str) -> str:
    """A copy's folder as the user reads it: the tier root joined to the relative folder,
    in the style of the tier's own system. An absolute path is returned as it is."""
    if is_absolute(relative):
        return relative
    base = native_root(root).rstrip("\\/")
    if not relative:
        return base
    sep = "\\" if is_windows(root) else "/"
    return f"{base}{sep}{native_relative(root, relative)}"


def copy_folder(repo: str) -> str:
    """Where an artifact of `repo` lives on any tier, relative to the tier root with `/`
    separators: hf/<owner>/<repo> (no revision in the path). The default layout; an artifact
    added as a new alias beside a held one stores its own folder (`commit_folder`)."""
    return "/".join(("hf", *repo.split("/")))


def commit_folder(repo: str, short: str) -> str:
    """The folder of an artifact added as a new alias at commit `short` (a prefix of the
    commit): hf/<owner>/<repo>@<short>. A repository name cannot hold `@`, so the folder
    never collides with another repository's."""
    return f"{copy_folder(repo)}@{short}"


def is_absolute(path: str) -> bool:
    """True for a POSIX absolute path, a drive path or a network path, whatever system
    the service runs on."""
    path = path.strip()
    return path.startswith("/") or is_windows(path)


def _normal(path: str, windows: bool) -> str:
    path = path.strip().replace("\\", "/") if windows else path.strip()
    path = path.rstrip("/") or "/"
    return path.lower() if windows else path


def relative_under(root: str, path: str) -> str | None:
    """`path` relative to `root` with `/` separators. A path that is already relative is
    returned as it is (with `/`). An absolute path outside `root` gives None. Either
    separator is accepted, and case is ignored, for a Windows-style root, also when the
    service runs on another system."""
    if not is_absolute(path):
        return path.replace("\\", "/").strip("/")
    windows = is_windows(root) or is_windows(path)
    base, full = _normal(root, windows), _normal(path, windows)
    if full == base:
        return ""
    prefix = base if base.endswith("/") else base + "/"
    if not full.startswith(prefix):
        return None
    # Cut the original string, not the lower-cased one, so the case of the folder survives.
    original = path.strip().replace("\\", "/") if windows else path.strip()
    return original[len(prefix):].strip("/")

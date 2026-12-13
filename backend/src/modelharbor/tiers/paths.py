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


DEFAULT_FOLDER = "models"


class FolderError(ValueError):
    """A tier folder that is not a plain relative path."""


def normal_folder(folder: str) -> str:
    """A tier's folder as stored: relative, `/` separators, no `.` or `..` part, no leading
    or trailing separator. Empty means the root itself (a migrated tier whose root was a
    bare drive or share). Raises FolderError."""
    text = folder.strip()
    if is_absolute(text) or text.startswith(("\\", "/")) or ":" in text:
        raise FolderError(f"the folder must be relative to the root, not {folder!r}")
    parts = [p.strip() for p in text.replace("\\", "/").split("/")]
    if text and any(p in ("", ".", "..") for p in parts):
        raise FolderError(f"the folder must be a plain relative path, not {folder!r}")
    return "/".join(parts) if text else ""


def split_root(root: str) -> tuple[str | None, str]:
    """An absolute tier root from before tier folders (step 2 of the agent fix plan) as
    (local root, folder): the last part becomes the tier's folder and the rest its local
    root, so the model folder is the same path. Pure string work.

    - An empty root: (None, "models"), nothing to keep.
    - A bare drive (`C:`, `C:\\`), a bare network share (`\\\\host\\share`) or `/`: the
      root has no part to split off, so the folder is empty (the root itself) and the
      local root is the drive, share or `/` as given.
    - A root with one part below a drive, share or `/` (`/models`, `C:\\models`): the
      local root is that drive, share or `/`.
    - A relative root (`data/models`): split the same way; one part alone (`models`) gets
      `.` as its local root.
    Trailing separators are dropped; a Windows root keeps backslashes."""
    text = root.strip()
    if not text:
        return None, DEFAULT_FOLDER
    windows = is_windows(text)
    sep = "\\" if windows else "/"
    norm = text.replace("/", "\\") if windows else text
    if windows:
        if norm.startswith("\\\\"):
            parts = [p for p in norm[2:].split("\\") if p]
            if len(parts) <= 2:   # \\host\share: the share itself
                return "\\\\" + "\\".join(parts), ""
            base, rest = "\\\\" + "\\".join(parts[:2]), parts[2:]
        else:
            drive, tail = norm[:2], norm[2:]
            parts = [p for p in tail.split("\\") if p]
            if not parts:
                return drive + "\\", ""
            base, rest = drive + "\\", parts
        if len(rest) == 1:
            return base, rest[0]
        return base.rstrip("\\") + "\\" + "\\".join(rest[:-1]), rest[-1]
    absolute = norm.startswith("/")
    parts = [p for p in norm.split(sep) if p]
    if not parts:
        return "/", ""
    if len(parts) == 1:
        return ("/" if absolute else "."), parts[0]
    return ("/" if absolute else "") + "/".join(parts[:-1]), parts[-1]


def join_root(root: str, folder: str) -> str:
    """A root joined with a tier folder, in the root's own style: the model folder."""
    base = native_root(root)
    if not folder:
        return base
    sep = "\\" if is_windows(base) else "/"
    rel = folder.replace("/", sep)
    return base + rel if base.endswith(sep) else f"{base}{sep}{rel}"


def tier_path(folder: str, relative: str) -> str:
    """A path under a tier as the user reads it when no machine's root is known: the tier's
    folder joined with the path relative to it, `/` separators (the same on every host)."""
    return "/".join(p for p in (folder.strip("/"), relative.strip("/")) if p)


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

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

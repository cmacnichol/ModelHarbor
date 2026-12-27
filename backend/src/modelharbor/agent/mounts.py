"""Whether a tier's root is a mount point, and what is mounted there (docs/host-agent.md,
"Network shares are mounted by the administrator"). Asked only for a tier with `mount: true`
in agent.yml. The parsers are pure, so their tests run on every system.

- Linux: `os.path.ismount`, the source from /proc/self/mounts (`nas.example.lan:/models`).
- macOS: `os.path.ismount`, the source from the `mount` command's output.
- Windows: a UNC root (`\\\\host\\share\\...`) is a mount whose source is `\\\\host\\share`; a
  root on a mapped drive letter is a mount whose source is what the drive maps
  (`WNetGetConnectionW`); a root on a local drive is not a mount.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# The `mount` command on macOS (and BSD): "<source> on <mount point> (<type>, <options>)".
_MOUNT_LINE = re.compile(r"^(?P<source>.+?) on (?P<point>/.*?) \((?P<options>[^()]*)\)\s*$")


def _unescape(field: str) -> str:
    """/proc/self/mounts writes a space, tab, newline or backslash in a field as \\ooo."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def parse_proc_mounts(text: str) -> dict[str, str]:
    """/proc/self/mounts as mount point -> source. A later line for the same point wins:
    the last mount over a point is the one that is seen."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 2:
            out[_unescape(fields[1])] = _unescape(fields[0])
    return out


def parse_proc_types(text: str) -> dict[str, str]:
    """/proc/self/mounts as mount point -> type of file system. A later line wins."""
    rows = [line.split() for line in text.splitlines()]
    return {_unescape(fields[1]): fields[2] for fields in rows if len(fields) >= 3}


def parse_mount_types(text: str) -> dict[str, str]:
    """The `mount` command's output (macOS) as mount point -> type of file system."""
    found = [_MOUNT_LINE.match(line.strip()) for line in text.splitlines()]
    return {m.group("point"): m.group("options").split(",")[0].strip() for m in found if m}


def parse_mount_output(text: str) -> dict[str, str]:
    """The `mount` command's output (macOS) as mount point -> source."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = _MOUNT_LINE.match(line.strip())
        if m:
            out[m.group("point")] = m.group("source")
    return out


def unc_share(root: str) -> str | None:
    """`\\\\host\\share` for a UNC root (either separator), or None. An extended-length UNC
    root (`\\\\?\\UNC\\host\\share`) counts too."""
    text = root.replace("/", "\\")
    if text.upper().startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\") or text.startswith("\\\\.\\"):
        return None   # an extended-length local path
    if not text.startswith("\\\\"):
        return None
    parts = [p for p in text[2:].split("\\") if p]
    if len(parts) < 2:
        return None
    return f"\\\\{parts[0]}\\{parts[1]}"


def windows_mount(root: str,
                  connection: Callable[[str], str | None] | None = None) -> tuple[bool, str | None]:
    """(is a mount, source) for a Windows root. `connection` gives what a drive letter
    (`M:`) maps to, or None for a local drive; it is WNetGetConnectionW by default."""
    share = unc_share(root)
    if share is not None:
        return True, share
    text = root.replace("/", "\\")
    if text.startswith("\\\\?\\"):
        text = text[4:]
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        remote = (connection or wnet_connection)(text[0].upper() + ":")
        if remote:
            return True, remote
    return False, None


def wnet_connection(drive: str) -> str | None:
    """What a drive letter maps to in this logon session (`\\\\host\\share`), or None for a
    local drive or a drive mapped in another session (WNetGetConnectionW)."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    mpr = ctypes.WinDLL("mpr")  # type: ignore[attr-defined]
    fn = mpr.WNetGetConnectionW
    fn.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    fn.restype = wintypes.DWORD
    size = wintypes.DWORD(1024)
    buf = ctypes.create_unicode_buffer(size.value)
    if fn(drive, buf, ctypes.byref(size)) != 0:   # NO_ERROR
        return None
    return buf.value or None


def _posix_table() -> dict[str, str]:
    """Mount point -> source on this machine, or {} when it cannot be read."""
    try:
        if sys.platform.startswith("linux"):
            return parse_proc_mounts(Path("/proc/self/mounts").read_text(encoding="utf-8"))
        out = subprocess.run(["mount"], capture_output=True, text=True, timeout=10,
                             check=False)
        return parse_mount_output(out.stdout)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return {}


def _posix_types() -> dict[str, str]:
    """Mount point -> type of file system on this machine, or {} when it cannot be read."""
    try:
        if sys.platform.startswith("linux"):
            return parse_proc_types(Path("/proc/self/mounts").read_text(encoding="utf-8"))
        out = subprocess.run(["mount"], capture_output=True, text=True, timeout=10,
                             check=False)
        return parse_mount_types(out.stdout)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return {}


def _mount_of(path: str, table: dict[str, str]) -> str | None:
    """The mount point in `table` that `path` is on."""
    at = [p for p in table if p == "/" or path == p or path.startswith(p.rstrip("/") + "/")]
    return max(at, key=len, default=None)


def filesystem(folder: Path) -> str | None:
    """The type of the file system a folder on Linux or macOS is on (`ext4`, `apfs`), or None
    when that is not known."""
    path = os.path.realpath(folder)
    table = {} if os.name == "nt" else _posix_types()
    point = _mount_of(path, table)
    return None if point is None else table[point]


# What is mounted from another host: `host:/export`, `//host/share`, `//user@host/share`.
_REMOTE = re.compile(r"//[^/]|[^/\s]+:/")


def remote_source(path: str, table: dict[str, str]) -> bool:
    """Whether the mount `path` is on, by the mount table alone, is a share of another host."""
    point = _mount_of(path, table)
    return point is not None and _REMOTE.match(table[point]) is not None


def on_share(root: Path) -> bool:
    """Whether a tier root on Linux or macOS is on a network share. Asked while the share
    answers: a share that is gone may be unmounted, or hang whoever looks at it."""
    return os.name != "nt" and remote_source(os.path.realpath(root), _posix_table())


def mount_info(root: Path) -> tuple[bool, str | None]:
    """(is a mount point, the mount's source or None) for a tier root that is there."""
    if os.name == "nt":
        return windows_mount(str(root))
    try:
        mounted = os.path.ismount(root)
    except OSError:
        return False, None
    if not mounted:
        return False, None
    table = _posix_table()
    for candidate in (str(root), os.path.realpath(root)):
        source = table.get(candidate.rstrip("/") or "/")
        if source is not None:
            return True, source
    return True, None

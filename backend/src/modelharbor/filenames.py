"""Portable model paths for every tier, independent of the service or agent OS."""

from __future__ import annotations

from collections.abc import Iterable

_DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    prefix + digit for prefix in ("COM", "LPT") for digit in "123456789¹²³"
}
_FORBIDDEN = frozenset('<>:"\\|?*')


def filename_problem(path: str) -> str | None:
    """Explain the first nonportable component of a slash-separated model path."""
    for part in path.split("/"):
        if part in ("", ".", ".."):
            continue  # containment is checked separately by the agent
        if part.endswith((" ", ".")):
            return f"unsafe file path {path!r}: trailing dot or space in {part!r}"
        if part.partition(".")[0].rstrip(" ").upper() in _DEVICES:
            return f"unsafe file path {path!r}: reserved Windows device name {part!r}"
        for char in part:
            if char in _FORBIDDEN or ord(char) < 32:
                return f"unsafe file path {path!r}: forbidden character {char!r}"
    return None


def model_path_problem(folder: str, paths: Iterable[str]) -> str | None:
    """Check the model folder and the complete list before starting a transfer."""
    if problem := filename_problem(folder):
        return problem
    for path in paths:
        if problem := filename_problem(path):
            return problem
    return None

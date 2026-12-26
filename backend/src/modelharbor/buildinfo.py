"""Which build this is: the version and, when it is known, the commit it was built from.

The wheel build hook (backend/hatch_build.py) writes the commit beside this module. A source
checkout has no such file and says so: its files may differ from the commit Git names, so
none is claimed. Imported by the service, the host agent and the MCP server.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from modelharbor import __version__

STAMP = Path(__file__).resolve().parent / "_build.json"

# Why the commit is not known, or is not all there is to say.
CHECKOUT = "run from a checkout, not a build"
NOT_RECORDED = "the build did not record it"
MODIFIED = "with uncommitted changes"


@dataclass(frozen=True)
class Build:
    version: str
    commit: str | None        # 40 characters; None: not known, and commit_note says why
    commit_note: str | None

    def text(self) -> str:
        """For people: `--version`."""
        if self.commit is None:
            return f"{self.version} (commit not known: {self.commit_note})"
        return f"{self.version} (commit {self.commit}" + (
            f", {self.commit_note})" if self.commit_note else ")")

    def semver(self) -> str:
        """In one version string, as semantic versioning's build metadata."""
        if self.commit is None:
            return self.version
        return f"{self.version}+{self.commit}" + (".modified" if self.commit_note else "")


def read(stamp: Path = STAMP, version: str = __version__) -> Build:
    try:
        text = stamp.read_text(encoding="utf-8")
    except OSError:
        return Build(version, None, CHECKOUT)
    try:
        data = json.loads(text)
        commit, modified = data["commit"], bool(data.get("modified"))
    except (ValueError, KeyError, TypeError, AttributeError):
        commit, modified = None, False
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return Build(version, None, NOT_RECORDED)
    return Build(version, commit, MODIFIED if modified else None)


THIS = read()

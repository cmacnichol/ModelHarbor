"""Wheel build hook. It adds two things to the wheel that a checkout does not hold:

- the built UI (frontend/dist) as `modelharbor/ui`, so an installed package serves it without
  a checkout. Built files are never committed: run `npm run build` in frontend/ before
  building the wheel (the Dockerfile does). Without a build the wheel holds the API only and
  the hook says so; MODELHARBOR_REQUIRE_UI=1 makes that an error instead.
- the commit it was built from as `modelharbor/_build.json` (modelharbor/buildinfo.py reads
  it), and whether backend/ or frontend/ had uncommitted changes. Git says so in a checkout; a
  build without one (the Dockerfile's) takes MODELHARBOR_BUILD_COMMIT. With neither, the
  commit is recorded as not known.

Editable installs (`uv sync`) skip both: the checkout serves frontend/dist, and says that it
is a checkout."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

COMMIT_ENV = "MODELHARBOR_BUILD_COMMIT"


def _git(folder: Path, *args: str) -> str | None:
    """What Git answers, or None: no Git here, no repository, or one it refuses to read."""
    try:
        out = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def built_from(backend: Path) -> dict:
    """The commit of the checkout `backend` is in, else the one given in the environment."""
    repo = backend.parent
    # The checkout must be this project's own: a source archive unpacked inside some other
    # repository would otherwise get that one's commit.
    top = _git(backend, "rev-parse", "--show-toplevel")
    if top and Path(top).exists() and os.path.samefile(top, repo):
        commit = _git(repo, "rev-parse", "HEAD")
        changes = _git(repo, "status", "--porcelain", "--", "backend", "frontend")
        if commit:
            return {"commit": commit, "modified": changes != ""}
    given = os.environ.get(COMMIT_ENV, "").strip()
    if given and not re.fullmatch(r"[0-9a-f]{40}", given):
        raise RuntimeError(f"{COMMIT_ENV} must be a full commit: 40 characters, 0-9 and a-f "
                           "(git rev-parse HEAD)")
    return {"commit": given or None, "modified": False}


class WheelBuildHook(BuildHookInterface):
    PLUGIN_NAME = "custom"

    _stamp_folder: str | None = None

    def initialize(self, version: str, build_data: dict) -> None:
        if self.target_name != "wheel" or version == "editable":
            return
        self._add_ui(build_data)
        self._add_stamp(build_data)

    def finalize(self, version: str, build_data: dict, artifact_path: str) -> None:
        if self._stamp_folder:
            shutil.rmtree(self._stamp_folder, ignore_errors=True)

    def _add_stamp(self, build_data: dict) -> None:
        stamp = json.dumps(built_from(Path(self.root)))
        self._stamp_folder = tempfile.mkdtemp(prefix="modelharbor-build-")
        path = Path(self._stamp_folder) / "_build.json"
        path.write_text(stamp + "\n", encoding="utf-8")
        build_data["force_include"][str(path)] = "modelharbor/_build.json"

    def _add_ui(self, build_data: dict) -> None:
        dist = Path(self.root).parent / "frontend" / "dist"
        if (dist / "index.html").is_file():
            build_data["force_include"][str(dist)] = "modelharbor/ui"
            return
        message = f"no built UI at {dist}: the wheel serves the API only (run npm run build)"
        if os.environ.get("MODELHARBOR_REQUIRE_UI") == "1":
            raise RuntimeError(message)
        self.app.display_warning(message)

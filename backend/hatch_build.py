"""Wheel build hook: put the built UI (frontend/dist) into the wheel as `modelharbor/ui`, so an
installed package serves it without a checkout. Built files are never committed: run
`npm run build` in frontend/ before building the wheel (the Dockerfile does). Without a build
the wheel holds the API only and the hook says so; MODELHARBOR_REQUIRE_UI=1 makes that an
error instead. Editable installs (`uv sync`) skip this: the checkout serves frontend/dist."""

from __future__ import annotations

import os
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class UIBuildHook(BuildHookInterface):
    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: dict) -> None:
        if self.target_name != "wheel" or version == "editable":
            return
        dist = Path(self.root).parent / "frontend" / "dist"
        if (dist / "index.html").is_file():
            build_data["force_include"][str(dist)] = "modelharbor/ui"
            return
        message = f"no built UI at {dist}: the wheel serves the API only (run npm run build)"
        if os.environ.get("MODELHARBOR_REQUIRE_UI") == "1":
            raise RuntimeError(message)
        self.app.display_warning(message)

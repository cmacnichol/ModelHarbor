"""What the installed package says about itself: its licence, README and repository."""

from __future__ import annotations

from importlib.metadata import distribution
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def test_the_package_names_its_licence_readme_and_repository():
    package = distribution("modelharbor")
    about = package.metadata
    assert about["License-Expression"] == "MIT"
    assert about.get_all("License-File") == ["LICENSE"]
    urls = dict(u.split(", ", 1) for u in about.get_all("Project-URL"))
    assert urls["Repository"] == "https://github.com/cmacnichol/ModelHarbor"
    readme = (BACKEND / "README.md").read_text(encoding="utf-8")
    assert readme.splitlines()[0] == "# ModelHarbor" and readme.strip() in about.json["description"]


def test_the_readme_names_every_command():
    readme = (BACKEND / "README.md").read_text(encoding="utf-8")
    commands = {e.name for e in distribution("modelharbor").entry_points
                if e.group == "console_scripts"}
    assert commands and all(f"| `{name}` |" in readme for name in commands)


def test_the_packages_licence_is_that_of_the_repository():
    """The package cannot take a file from outside its folder, so it has a copy."""
    assert (BACKEND / "LICENSE").read_bytes() == (BACKEND.parent / "LICENSE").read_bytes()

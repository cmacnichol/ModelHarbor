"""The generated reference (docs/reference/, issue 141) holds placeholders only.

The repository is public. This check needs no private file: it flags anything that is not a
placeholder pattern, so it runs the same in CI as on a machine with a CONTEXT.local.md. CI
also runs `scripts/gen_reference.py --check`, which fails when a page differs from the code.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
REFERENCE = BACKEND.parent / "docs" / "reference"


def _generator():
    spec = importlib.util.spec_from_file_location(
        "gen_reference", BACKEND / "scripts" / "gen_reference.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("text", [
    "ai-01.example.lan", "http://gateway.example.lan:4000/v1", "nas.example.lan",
    "192.0.2.20", "http://127.0.0.1:8765", "http://localhost:4000/v1", "0.0.0.0",
    r"\\nas.example.lan\models-flash\models", "https://huggingface.co",
    "postgresql://<user>@<host>:5432/<database>", "/Users/<service-user>/AI",
    "version 1.2.3", "harbor.example.yml", "modelharbor.config.Settings", "agent.yml",
])
def test_placeholders_pass(text):
    assert _generator().leaks(text) == []


@pytest.mark.parametrize("text", [
    "nas.somewhere.us", "http://router.home:8080/", "gateway.corp", "10.1.2.3",
    "http://172.16.5.4:9000/v1", r"\\fileserver\models", r"C:\Users\someone\models",
    "/home/someone/models", "https://models.mycompany.com/",
])
def test_real_looking_values_are_caught(text):
    assert _generator().leaks(text), text


def test_the_committed_reference_holds_no_real_value():
    pages = sorted(REFERENCE.glob("*.md"))
    assert {p.name for p in pages} >= {"README.md", "config.md", "environment.md",
                                       "http-api.md", "mcp-tools.md", "cli.md"}
    gen = _generator()
    found = [f"{p.name}: {what}" for p in pages
             for what in gen.leaks(p.read_text(encoding="utf-8"))]
    assert found == []


def test_the_committed_reference_uses_lf_line_endings():
    for page in REFERENCE.glob("*.md"):
        assert b"\r\n" not in page.read_bytes(), page.name

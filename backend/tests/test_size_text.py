"""Free-space reasons show MB below 1 GB, so a small volume does not read 0.0 GB (issue 124)."""

from __future__ import annotations

import hashlib
import shutil
from collections import namedtuple

import pytest

from modelharbor.agent import executor
from modelharbor.agent.spec import JobSpec, Place
from modelharbor.agent.transfer import FileSpec
from modelharbor.tiers import policy


@pytest.mark.parametrize("fmt", [executor.size_text, policy.size_text])
@pytest.mark.parametrize(("n", "text"), [
    (0, "0.0 MB"), (95_400_000, "95.4 MB"), (999_949_999, "999.9 MB"),
    (1_000_000_000, "1.0 GB"), (15_000_000_000, "15.0 GB")])
def test_sizes_read_in_mb_below_a_gb(fmt, n, text):
    assert fmt(n) == text


def test_the_archive_wait_on_a_small_volume_says_how_much_is_missing():
    assert policy.archive_wait("tiny", (95_400_000, "reported"), 120_300_000) == (
        "waiting: does not fit on tiny, an agent reports 95.4 MB free and 120.3 MB needed")
    assert policy.archive_wait("tiny", (-5, "budget"), 2_500_000_000) == (
        "waiting: does not fit on tiny, 0.0 MB left in its budget and 2.5 GB needed")


class Report:
    def progress(self, n: int) -> None:
        pass

    def status(self, text: str) -> None:
        pass

    def checkpoint(self) -> None:
        pass

    def confirm(self) -> bool:
        return True


def test_the_agents_free_space_release_reads_mb_on_a_small_volume(tmp_path, monkeypatch):
    data = b"w" * 2_000_000
    (tmp_path / "flash" / "m").mkdir(parents=True)
    (tmp_path / "flash" / "m" / "w.bin").write_bytes(data)
    (tmp_path / "tiny").mkdir()
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: usage(100_000_000, 98_500_000, 1_500_000))
    spec = JobSpec(job=1, claim="c1", op="copy", dest=Place("tiny", "m"),
                   source=Place("flash", "m"), staging=".modelharbor-staging/job1",
                   files=[FileSpec("w.bin", len(data), hashlib.sha256(data).hexdigest())])
    result = executor.run(spec, {"flash": tmp_path / "flash", "tiny": tmp_path / "tiny"},
                          Report())
    assert (result.status, result.reason) == (
        "released", "tiny has 1.5 MB free and this needs 2.1 MB with a 5% margin")

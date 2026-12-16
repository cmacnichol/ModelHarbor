"""Paths longer than Windows' classic 260 characters under a tier root (issue 98).

On Windows the agent opens every path under a tier root in extended-length form, and the
containment check compares plain forms, so a long path inside the root is inside it. A path
the system still cannot take gets a reason that names its length.
"""

from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path

import pytest

from modelharbor.agent import executor
from modelharbor.agent.spec import IMPORT, FetchFrom, JobSpec, Place
from modelharbor.agent.transfer import (
    FileSpec,
    TransferError,
    import_verified,
    long_path,
    plain_path,
    real_path,
)

WINDOWS = os.name == "nt"
windows_only = pytest.mark.skipif(not WINDOWS, reason="the 260-character limit is Windows'")

FOLDER = "f" * 150                 # as in the issue: a 150-character folder name ...
NAME = "n" * 126 + ".gguf"         # ... and a 131-character file name
DATA = b"q" * 100


class Report:
    def progress(self, n: int) -> None:
        pass

    def status(self, text: str) -> None:
        pass

    def checkpoint(self) -> None:
        pass

    def confirm(self) -> bool:
        return True


def _files(root: Path) -> dict[str, bytes]:
    base = long_path(root)
    return {p.relative_to(base).as_posix(): p.read_bytes()
            for p in sorted(base.rglob("*")) if p.is_file()}


def _put_long(path: Path, data: bytes) -> None:
    """Write a file through the extended-length form, so the test needs no system setting."""
    target = long_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


@windows_only
def test_a_long_path_inside_the_root_is_inside_it(tmp_path):
    root = tmp_path / "flash"
    root.mkdir()
    target = executor.inside(root, f"{FOLDER}/{FOLDER}")
    assert str(target).startswith("\\\\?\\") and len(str(target)) > 300
    assert plain_path(target) == root / FOLDER / FOLDER


@windows_only
def test_a_unc_root_gets_the_unc_form_and_compares_plain():
    root = Path("\\\\nas.example.lan\\models-flash\\models")
    long = long_path(root / FOLDER)
    assert str(long).startswith("\\\\?\\UNC\\nas.example.lan\\models-flash\\models\\")
    assert plain_path(long) == root / FOLDER


@windows_only
def test_import_copy_and_remove_work_past_260_characters(tmp_path):
    """Import a found model whose path is about 385 characters (the issue's case), copy it
    into a long folder on another tier, then remove both copies."""
    pad = "r" * max(1, 100 - len(str(tmp_path / "flash")))   # roots of 100 characters or so
    flash, ssd = tmp_path / "flash" / pad, tmp_path / "ssd" / pad
    flash.mkdir(parents=True)
    ssd.mkdir(parents=True)
    found = flash / FOLDER / NAME
    assert len(str(found)) > 380
    _put_long(found, DATA)
    lock = [FileSpec("m-Q4.gguf", len(DATA), hashlib.sha256(DATA).hexdigest())]
    roots = {"flash": flash, "ssd": ssd}

    imported = executor.run(JobSpec(
        job=1, claim="c1", op=IMPORT, dest=Place("flash", f"hf/org/{FOLDER}"), files=lock,
        source=Place("flash", FOLDER), on_disk={"m-Q4.gguf": NAME}), roots, Report())
    assert imported.status == "done", imported.reason
    assert _files(flash) == {f"hf/org/{FOLDER}/m-Q4.gguf": DATA}

    deep = f"hf/org/{FOLDER}/{FOLDER}"
    copied = executor.run(JobSpec(
        job=2, claim="c2", op="copy", dest=Place("ssd", deep), files=lock,
        source=Place("flash", f"hf/org/{FOLDER}"), staging=".modelharbor-staging/job2"),
        roots, Report())
    assert copied.status == "done", copied.reason
    assert _files(ssd) == {f"{deep}/m-Q4.gguf": DATA}   # staging went too

    for tier, folder in (("ssd", deep), ("flash", f"hf/org/{FOLDER}")):
        removed = executor.run(JobSpec(job=3, claim="c3", op="remove",
                                       dest=Place(tier, folder), files=lock), roots, Report())
        assert (removed.status, removed.touched) == ("done", True), removed.reason
        assert list(roots[tier].iterdir()) == []   # the emptied folders were pruned too


def _link_or_skip(link: Path, to: Path) -> None:
    """A link to a folder: a symlink, or on Windows without that privilege a junction."""
    try:
        link.symlink_to(to, target_is_directory=True)
        return
    except (OSError, NotImplementedError) as e:
        if not WINDOWS:
            pytest.skip(f"this platform cannot create a symlink here: {e}")
    import _winapi  # type: ignore[import-not-found]

    _winapi.CreateJunction(str(to), str(link))


def test_a_long_path_through_a_link_out_of_the_root_is_still_refused(tmp_path):
    root, outside = tmp_path / "tier", tmp_path / "elsewhere"
    root.mkdir()
    _put_long(outside / FOLDER / NAME, DATA)
    _link_or_skip(root / "org", outside)
    with pytest.raises(TransferError, match="resolves outside the tier root"):
        executor.inside(root, f"org/{FOLDER}")
    spec = [FileSpec("m-Q4.gguf", len(DATA), hashlib.sha256(DATA).hexdigest())]
    with pytest.raises(TransferError, match="outside the tier root"):
        import_verified(long_path(root / "org" / FOLDER), long_path(root / "hf" / FOLDER),
                        spec, {"m-Q4.gguf": NAME}, root)
    assert long_path(outside / FOLDER / NAME).read_bytes() == DATA


def test_real_path_of_a_long_and_a_short_path_compare_like_with_like(tmp_path):
    root = tmp_path / "tier"
    _put_long(root / FOLDER / NAME, DATA)
    real = real_path(root / FOLDER / NAME)
    assert real_path(root) in real.parents
    assert not str(real).startswith("\\\\?\\")


@pytest.mark.parametrize("error", [
    OSError(errno.ENAMETOOLONG, "File name too long", "/srv/models/" + "x" * 300),
    *([OSError(None, "The filename or extension is too long", "\\\\?\\C:\\m\\" + "x" * 300,
               206),
       # A rename names both paths; the one with the over-long name is reported.
       OSError(None, "The filename, directory name, or volume label syntax is incorrect",
               "C:\\m\\a", 123, "\\\\?\\C:\\m\\" + "x" * 300)] if WINDOWS else []),
])
def test_a_path_too_long_for_the_system_gets_a_reason_naming_its_length(error):
    reason = executor._too_long(error)
    assert reason is not None
    assert "too long for this system" in str(reason)
    assert "longest name in it 300)" in str(reason)
    assert executor._too_long(OSError(errno.ENOENT, "gone", "/x")) is None


@pytest.mark.parametrize("legacy", [False, True])
def test_agent_checks_all_names_before_a_download_including_old_files(tmp_path, legacy):
    """A previous service may have accepted a bad lock. No fetch or staging is safe."""
    bad = "sub/aux.txt"
    files = [FileSpec("model.gguf", 1)]
    if not legacy:
        files.append(FileSpec(bad, 1))
    spec = JobSpec(job=1, claim="c1", op="download", dest=Place("ssd", "hf/org/m"),
                   files=files, staging="staging/1", fetch=FetchFrom("org/m", "a" * 40),
                   delete_after=[bad] if legacy else [])
    result = executor.run(spec, {"ssd": tmp_path}, Report(),
                          fetch=lambda *args: pytest.fail("started downloading"))
    assert result.status == "failed" and bad in result.reason
    assert not result.touched and list(tmp_path.iterdir()) == []


def test_a_name_past_the_system_limit_fails_the_job_naming_the_length(tmp_path):
    """No extended form lifts the limit on one name (255 bytes on POSIX, 255 characters on
    Windows): the copy fails, and the reason says why."""
    flash, ssd = tmp_path / "flash", tmp_path / "ssd"
    _put_long(flash / "hf/org/m/m-Q4.gguf", DATA)
    ssd.mkdir()
    lock = [FileSpec("m-Q4.gguf", len(DATA), hashlib.sha256(DATA).hexdigest())]
    result = executor.run(JobSpec(
        job=1, claim="c1", op="copy", dest=Place("ssd", "hf/" + "x" * 300), files=lock,
        source=Place("flash", "hf/org/m"), staging=".modelharbor-staging/job1"),
        {"flash": flash, "ssd": ssd}, Report())
    assert result.status == "failed"
    assert "too long for this system" in (result.reason or ""), result.reason
    assert "longest name in it 300)" in (result.reason or "")
    assert list(ssd.rglob("*.gguf")) == []

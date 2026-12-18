"""The commit search after an import's hash mismatch (match.by_hash): which commits agree,
which disagree, and which could not be checked because the source lists no sha256 for a
file (issue 63). A fake source and found model; no files, no network."""

from __future__ import annotations

from dataclasses import dataclass, field

from modelharbor.catalog import match
from modelharbor.sources.base import FileInfo, ModelDetail, ModelSummary, VariantInfo

REPO = "org/m-GGUF"
FAILED = "f" * 40
A, B, C = "a" * 40, "b" * 40, "c" * 40
MINE, OTHER = "1" * 64, "2" * 64   # the sha256 the import read; another file's


@dataclass
class Found:
    path: str = "hf/org/m-GGUF"
    key: str = "Q4"
    repo: str | None = REPO
    revision: str | None = None
    files: list[dict] = field(default_factory=lambda: [{"path": "m-Q4.gguf", "size": 100}])
    extras: list[dict] = field(default_factory=list)
    hint: dict | None = None


HASHES = {"m-Q4.gguf": MINE}


class Source:
    """Commits newest first; per commit, the sha256 the source lists for m-Q4.gguf (None:
    stored without LFS, so none)."""

    def __init__(self, listed: dict[str, str | None]) -> None:
        self.listed = listed

    def revisions(self, repo, limit=None):
        return [FAILED, *self.listed][:limit]

    def detail(self, repo, revision, memory_budget_gb):
        v = VariantInfo(key="Q4", format="gguf", quantization="Q4", fit="fits",
                        files=[FileInfo(path="m-Q4.gguf", size=100,
                                        sha256=self.listed[revision])],
                        dependencies=[], include=["m-Q4.gguf"], total_bytes=100)
        return ModelDetail(summary=ModelSummary(repo=repo), revision=revision,
                           license="mit", variants=[v])


def _search(listed: dict[str, str | None]) -> match.HashSearch:
    return match.by_hash(Found(), Source(listed), REPO, HASHES, skip=FAILED)


def test_only_failed_commit_leaves_nothing_to_check():
    s = _search({})
    assert (s.found, s.checked, s.unchecked) == (None, 0, 0)
    assert s.reason(REPO) == "No other commits were available to check."


class EqualSizes(Source):
    def detail(self, repo, revision, memory_budget_gb):
        d = super().detail(repo, revision, memory_budget_gb)
        # Put the renamed weight first. The exact match must still be reserved.
        d.variants[0].files.insert(0, FileInfo(path="second.gguf", size=100, sha256=OTHER))
        return d


def test_renamed_weight_uses_the_remaining_file_after_exact_matches():
    found = Found(extras=[{"path": "renamed.gguf", "size": 100}])
    s = match.by_hash(found, EqualSizes({A: MINE}), REPO,
                      {**HASHES, "renamed.gguf": OTHER}, skip=FAILED)
    assert s.found is not None and s.found.revision == A


def test_one_file_cannot_also_satisfy_an_unhashed_weight_of_the_same_size():
    s = match.by_hash(Found(), EqualSizes({A: None}), REPO,
                      {"m-Q4.gguf": OTHER}, skip=FAILED)
    assert (s.found, s.checked, s.unchecked) == (None, 1, 0)


def test_incomplete_commit_with_an_unchecked_variant_is_counted_only_once():
    class Mixed(Source):
        def detail(self, repo, revision, memory_budget_gb):
            d = super().detail(repo, revision, memory_budget_gb)
            if revision == A:
                other = d.variants[0].model_copy(deep=True)
                other.key = "Q5"
                other.files[0].sha256 = None
                d.variants.append(other)
                d.variants[0].files.append(FileInfo(path="config.json", size=10))
            return d

    s = match.by_hash(Found(), Mixed({A: MINE, B: None, C: None}), REPO, HASHES, skip=FAILED)
    assert (s.found, s.checked, s.unchecked) == (None, 3, 2)
    assert "config.json" in s.reason(REPO)
    assert "2 other commits could not be checked" in s.reason(REPO)


def test_newest_incomplete_match_is_reported_unless_a_complete_match_follows():
    class Incomplete(Source):
        def detail(self, repo, revision, memory_budget_gb):
            d = super().detail(repo, revision, memory_budget_gb)
            if revision in (A, B):
                d.variants[0].files.append(FileInfo(path=f"{revision[:8]}.json", size=10))
            return d

    src = Incomplete({A: MINE, B: MINE})
    s = match.by_hash(Found(), src, REPO, HASHES, skip=FAILED)
    assert f"{A[:8]}.json" in s.reason(REPO)
    src.listed[C] = MINE
    s = match.by_hash(Found(), src, REPO, HASHES, skip=FAILED)
    assert s.found is not None and s.found.revision == C


def test_a_commit_whose_sha256_agree_is_found():
    s = _search({A: OTHER, B: MINE, C: None})
    assert s.found is not None and (s.found.revision, s.found.by_hash) == (B, True)
    assert s.found.reason == f"hashes agree with {REPO} at {B[:8]}"
    assert (s.checked, s.unchecked) == (2, 0)   # the search stops at the commit found


def test_every_commit_has_sha256_and_none_agree():
    s = _search({A: OTHER, B: OTHER})
    assert (s.found, s.checked, s.unchecked) == (None, 2, 0)
    assert s.reason(REPO) == (f"the hashes read agree with no other commit of {REPO} "
                              "among the 2 checked")


def test_no_sha256_at_the_source_means_the_commits_could_not_be_checked():
    s = _search({A: None, B: None})
    assert (s.found, s.checked, s.unchecked) == (None, 2, 2)
    assert s.reason(REPO) == (f"no commit of {REPO} could be checked: the source lists no "
                              "sha256 for one or more of these files at any of the 2 "
                              "commits read")
    one = _search({A: None})
    assert one.reason(REPO).endswith("at the 1 commit read")


def test_a_mix_says_which_could_not_be_checked_and_that_none_agree():
    s = _search({A: OTHER, B: None, C: OTHER})
    assert (s.found, s.checked, s.unchecked) == (None, 3, 1)
    assert s.reason(REPO) == (f"1 of the 3 commits of {REPO} read could not be checked "
                              "(the source lists no sha256 for one or more of these files), "
                              "and the hashes read agree with none of the other 2")


def test_a_listed_sha256_that_disagrees_rules_out_the_commit_whatever_else_is_missing():
    """A variant with one file the source lists no sha256 for and one whose sha256 differs
    is proven not to be these files: it counts as checked, not as unchecked."""
    found = Found(files=[{"path": "m-Q4.gguf", "size": 100}, {"path": "mmproj.gguf", "size": 7}])

    class Two(Source):
        def detail(self, repo, revision, memory_budget_gb):
            d = super().detail(repo, revision, memory_budget_gb)
            d.variants[0].dependencies = [FileInfo(path="mmproj.gguf", size=7, sha256=OTHER)]
            return d

    s = match.by_hash(found, Two({A: None}), REPO, {**HASHES, "mmproj.gguf": MINE},
                      skip=FAILED)
    assert (s.found, s.checked, s.unchecked) == (None, 1, 0)


def test_files_that_are_not_there_rule_out_the_commit():
    """No sha256 at the source cannot make a variant whose files are not on disk count as
    unchecked: names and sizes already rule it out."""
    s = match.by_hash(Found(files=[{"path": "m-Q4.gguf", "size": 99}]), Source({A: None}),
                      REPO, HASHES, skip=FAILED)
    assert (s.found, s.checked, s.unchecked) == (None, 1, 0)

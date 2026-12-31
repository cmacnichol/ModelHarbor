"""A transfer job as an agent receives it, and what the agent sends back.

Plain data, JSON in and out, no catalog access: everything an agent needs to run a job is in
the description (docs/host-agent.md, "One job, self-contained"). Imported by the service and
by `modelharbor-agent`; it must not import the database or web layers.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from modelharbor.agent.transfer import FileSpec

# Version of the job description and the agent calls. 2: `hello` and `POST
# /api/agent/access` carry each tier's read and write checks and `read_only`; a protocol 1
# agent sends none, and the service treats its access as not checked (never as failed).
# 3: scans (`/api/agent/scans/...`) and `import` jobs, whose description carries `on_disk`.
# An agent below 3 is never given either (docs/host-agent.md, "Scans and imports").
# A found model's optional `hint` (what a GGUF header says, agent/gguf.py) needs no new
# version: a protocol 3 agent that sends none is accepted, and a service that does not know
# the field ignores it.
# An import that fails because a hash disagrees with the lock sends `found_hashes` with its
# result (issue 25): the sha256 of each file it read, by path under the found model's
# folder, at most IMPORT_HASHES_MAX of them. No new version either: an agent that sends none
# leaves the service nothing to look for the files' commit with, and a service that does not
# know the field ignores it. The service checks every entry and drops a malformed report.
# 4: an `import` job's description may carry `keep`, the lock paths whose file another
# copy record on the tier also lists (a projector or config file two variants share): the
# agent copies those into the library folder and leaves them where they are. An agent below
# 4 would ignore the field and move them, so the service never gives it an import with a
# non-empty `keep`; that import waits for an agent of protocol 4 or the local agent
# (docs/host-agent.md, "Versions"). Imports without one still go to protocol 3 agents.
# 5: tier folders (docs/host-agent.md, "Tier paths"). A tier's value in agent.yml is its
# root, and the model folder is the root joined with the tier's folder, which the service
# sends (`folder` in `GET /api/agent/tiers`, `folders` in the hello answer, a job's
# description and a scan's). The tier report gains `root`, `folder`, `mount` and
# `mount_source`, and `path` is the resolved model folder. An older agent would read the
# root as the model folder, so the service refuses every agent below MIN_PROTOCOL (`426`);
# the protocol checks for scans (3) and `keep` (4) went with it.
# A `remove` job's description may carry `alias`, the artifact's alias, and an engine report's
# model may carry `alias`, the one `modelharbor-agent ready` made ready for it (llama-swap,
# issue 97). No new version: an agent that sends or reads neither guards by folder as
# before, and a service that does not know the fields ignores them.
# An agent whose hello lists the op `views` makes views (agent/views.py, issue 268): it asks
# `POST /api/agent/views/claim` which ones the serving tier needs and answers
# `/api/agent/views/report`. No new version: a service that does not know the op drops it and
# has no such routes, so the agent makes none, and an agent that does not list it is given
# none, nor a job that changes a build that has one.
# An agent's hello may carry `commit`, the commit its build was made from, and `commit_note`,
# why that is not known or not all (buildinfo.py, issue 344). No new version: an agent that
# sends neither shows as not saying, and a service that does not know them ignores them.
# A tier report may carry `read_speed`, `read_speed_at` and `read_speed_why` (read_speed.py,
# issue 366). No new version: an agent that sends none has not measured, and a service that
# does not know them has no `GET /api/agent/read-test` either, so the agent measures nothing.
# A copy or download's description may carry `reuse`, the unchanged files of the older revision
# it replaces in place, and its result `bytes_kept`, the size of those the agent kept (issue
# 320). No new version: an agent that does not know the field transfers every file, and one
# that sends no `bytes_kept` kept none.
PROTOCOL = 5
MIN_PROTOCOL = 5
SCAN, IMPORT, VIEWS = "scan", "import", "views"
OPS = ("copy", "remove", "download", SCAN, IMPORT, VIEWS)
OPS_V2 = ("copy", "remove", "download")  # what an agent that lists no ops can run
# A scan report is sent in pages of found models, never splitting one: a page holds up to
# SCAN_PAGE_FILES file entries (files and extras together), or one found model if it alone
# has more. The service refuses a page over SCAN_PAGE_MAX entries or SCAN_PAGE_MODELS models.
# A hint's fields are bounded (agent/gguf.py: at most 1,340 characters a found model), so
# hints add at most about 670,000 characters to a page; the service cleans a reported hint
# with the same bounds and drops a malformed one.
SCAN_PAGE_FILES = 2000
SCAN_PAGE_MAX = 10000
SCAN_PAGE_MODELS = 500
IMPORT_HASHES_MAX = SCAN_PAGE_FILES   # at most 2,000 x (path + 64) characters a result
MARKER_FILE = ".modelharbor-tier"
STAGING_ROOT = ".modelharbor-staging"
# Both in the model folder, beside `hf`: the views an engine may list, and the folder one is
# built in and taken away to. A name that starts with a dot is one no engine and no scan reads.
VIEWS_ROOT, VIEWS_HIDDEN = "mlx-views", ".modelharbor-views"
PROBE_PREFIX = ".modelharbor-probe-"  # + the agent's name: the write check's file
ACCESS_INTERVAL_S = 1800.0             # the read and write checks run this often
REACH_RECHECK_S = 60.0                 # a tier reported not reached is looked at this often
# A copy or download starts only with this share of its bytes free on top of them.
FREE_MARGIN = 0.05
# A tier's free space that moved this much since the last tier report is reported at the next
# look (every REACH_RECHECK_S), not at the next scheduled check.
SPACE_CHANGE_BYTES = 1_000_000_000
# In the reason of a job released for too little free space. The service reads it, so a job of
# an agent from before SPACE_CHANGE_BYTES is known by it too: keep the wording.
NO_SPACE = " free and this needs "


def space_needed(size: int, margin: float = FREE_MARGIN) -> int:
    """Free bytes a tier must have before a transfer of `size` bytes starts."""
    return int(size * (1 + margin))


def lacked_space(reason: str | None) -> bool:
    """Whether an agent released a job because its tier had too little free space."""
    return NO_SPACE in (reason or "")


Status = Literal["done", "failed", "released", "cancelled", "lost"]


@dataclass(frozen=True)
class Place:
    tier: str
    dir: str  # relative to the tier root, `/` separators


@dataclass(frozen=True)
class FetchFrom:
    repo: str
    revision: str
    endpoint: str | None = None


@dataclass
class JobSpec:
    job: int
    claim: str
    op: str
    dest: Place
    files: list[FileSpec]
    source: Place | None = None
    fetch: FetchFrom | None = None
    staging: str | None = None        # relative to the destination tier root
    resume_from: str | None = None    # an earlier claim's staging folder (downloads)
    delete_after: list[str] = field(default_factory=list)
    markers: dict[str, str | None] = field(default_factory=dict)  # tier -> marker id
    # tier -> its folder under the agent's root for it (protocol 5): the model folder the
    # paths above are relative to is root / folder.
    folders: dict[str, str] = field(default_factory=dict)
    # An import: lock path -> where the file is under `source.dir` (the found model's
    # folder on the same tier as `dest`).
    on_disk: dict[str, str] = field(default_factory=dict)
    # An import: lock paths whose file another copy on the tier needs where it is. They
    # are copied into `dest`, never moved (protocol 4).
    keep: list[str] = field(default_factory=list)
    # A copy or download that replaces an older revision in place: lock path -> the sha256 the
    # file already in `dest` must have to be kept there instead of transferred again.
    reuse: dict[str, str] = field(default_factory=dict)
    # The artifact's alias, so the fresh engine read also finds a model
    # an engine started through `modelharbor-agent ready <alias>` (no folder to match).
    alias: str | None = None
    v: int = PROTOCOL
    # Confirm a serving removal or in-place replacement against fresh engine reports.
    guard_serving: bool = False
    # The user started this action (an applied update, Remove model, retiring), so a front
    # door may be asked to unload the model for it (issue 267). An older service sends none:
    # then a loaded model is never released.
    by_user: bool = False

    @property
    def tiers(self) -> list[str]:
        return [self.dest.tier] + ([self.source.tier] if self.source else [])

    @property
    def bytes(self) -> int:
        return sum(f.size for f in self.files)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobSpec:
        def place(d: dict | None) -> Place | None:
            return Place(**d) if d else None

        return cls(
            job=int(data["job"]), claim=str(data["claim"]), op=str(data["op"]),
            dest=Place(**data["dest"]),
            files=[FileSpec(f["path"], int(f["size"]), f.get("sha256"))
                   for f in data.get("files", [])],
            source=place(data.get("source")),
            fetch=FetchFrom(**data["fetch"]) if data.get("fetch") else None,
            staging=data.get("staging"), resume_from=data.get("resume_from"),
            delete_after=list(data.get("delete_after") or []),
            markers=dict(data.get("markers") or {}),
            folders={str(k): str(v) for k, v in (data.get("folders") or {}).items()},
            on_disk={str(k): str(v) for k, v in (data.get("on_disk") or {}).items()},
            keep=[str(p) for p in data.get("keep") or []],
            reuse={str(k): str(v) for k, v in (data.get("reuse") or {}).items()},
            alias=None if data.get("alias") is None else str(data["alias"]),
            v=int(data.get("v", PROTOCOL)),
            guard_serving=bool(data.get("guard_serving")),
            by_user=data.get("by_user") is True,
        )


@dataclass
class JobResult:
    status: Status
    reason: str | None = None
    hashes: dict[str, str] = field(default_factory=dict)  # sha256 of fetched files
    # A file was renamed into place or deleted. For a remove job: at least one of its files
    # was deleted (an older agent sends it once the removal started; the service then
    # treats the copy as partly removed, which a retry still finishes).
    touched: bool = False
    bytes_done: int = 0
    # A failed import whose hashes disagree with the lock: path under the found model's
    # folder -> sha256 as read. Untrusted on the service side (catalog/found.keep_hashes).
    found_hashes: dict[str, str] = field(default_factory=dict)
    # A failure worth another attempt: the network, a timeout or a source that is busy or
    # broken (429, 5xx). `retry_after`: the seconds the source asked to be left alone. An
    # agent that sends neither has its failures wait for the user.
    temporary: bool = False
    retry_after: float | None = None
    # A copy or download: the bytes of `reuse` files it left where they are. In a release for
    # too little free space, those it counted as staying when it worked out the space needed.
    bytes_kept: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobResult:
        return cls(status=data["status"], reason=data.get("reason"),
                   hashes=dict(data.get("hashes") or {}), touched=bool(data.get("touched")),
                   bytes_done=int(data.get("bytes_done") or 0),
                   found_hashes=_hash_map(data.get("found_hashes")),
                   temporary=data.get("temporary") is True,
                   retry_after=_seconds(data.get("retry_after")),
                   bytes_kept=max(0, int(data.get("bytes_kept") or 0)))


def _seconds(value: Any) -> float | None:
    """A wait as sent, or None when it is not a finite number of seconds from 0 up."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if 0 <= value < float("inf") else None


def _hash_map(value: Any) -> dict[str, str]:
    """`found_hashes` as sent, or nothing when it is not a bounded map of strings: a
    malformed report is dropped, never a reason to refuse the job's result."""
    if not isinstance(value, dict) or len(value) > IMPORT_HASHES_MAX:
        return {}
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        return {}
    return dict(value)

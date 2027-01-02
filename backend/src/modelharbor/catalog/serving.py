"""What the front door may serve, by alias: each model's files, what it always needs and every
draft that matches it (Berth's docs/hook-contract.md). How a model is served (workload,
engine, engine profile, drafting on or off) is the front door's (ADR 0007)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, object_session

from modelharbor.agent.spec import VIEWS_ROOT
from modelharbor.agent.transfer import TransferError, checked_relative
from modelharbor.catalog import artifact_type, engine_support, on_demand
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    DependencyKind,
    Tier,
    TierRole,
)
from modelharbor.config import Settings
from modelharbor.sources import gguf_roles, splash
from modelharbor.sources.gguf_roles import Role
from modelharbor.sources.variants import (
    MTP_SUFFIX,
    build_folder,
    is_strata_table,
    is_trunk,
    projector_order,
)
from modelharbor.tiers import dispatch, roots, views
from modelharbor.tiers.moves import MoveError

OMLX_LEVELS = 2   # how far below its model folder, `<model folder>/hf`, oMLX looks for models

# The roles of the hook contract. A front door says which it knows with each question; one that
# says nothing knows the first three, and a model that needs another is not offered to it.
BASE_ROLES = frozenset({"model", "mmproj", "draft"})
ROLES = BASE_ROLES | {"ple", "codec", "voice"}
# What a file in such a role is called in a reason.
_CALLED = {"mmproj": "projector", "ple": "companion table", "codec": "codec"}


def known_roles(text: str | None) -> frozenset[str]:
    """The roles a front door knows, by the `roles` of its question. Other words are ignored."""
    return frozenset(w.strip() for w in (text or "").split(",")) & ROLES or BASE_ROLES


@dataclass(frozen=True)
class Part:
    """One role's files: a path in the artifact's library folder ("" is the folder)."""

    artifact: Artifact
    path: str
    bytes: int

    def entry(self, session: Session) -> dict:
        """`on_demand_bytes`: of `bytes`, those of a table llama.cpp reads from the file as
        needed. Left out when there are none or it is not known."""
        less = on_demand.of_part(session, self.artifact, self.path)
        return {"alias": self.artifact.alias, "revision": self.artifact.exact_revision,
                "bytes": self.bytes,
                **({"on_demand_bytes": less} if less and less <= self.bytes else {})}


@dataclass(frozen=True)
class Model:
    artifact: Artifact
    required: dict[str, Part]          # "model" and what it always needs, by role
    drafts: tuple[Part, ...] = ()      # every matching draft; the front door picks one
    unavailable: str | None = None     # why a required part cannot be made ready
    withheld: dict[str, str] = field(default_factory=dict)  # unlisted drafts: alias → reason
    voice: Part | None = None          # optional: named only where its copy is, never waited for

    def parts(self, draft: str | None) -> dict[str, Part]:
        """The roles of one load: the required ones and, when asked for, the draft with
        that alias. Raises MoveError when the draft does not match or a part is gone."""
        if self.unavailable is not None:
            raise MoveError(self.unavailable)
        if draft is None:
            return self.required
        if draft in self.withheld:
            raise MoveError(f"the draft {draft} cannot be served: {self.withheld[draft]}")
        match = next((p for p in self.drafts if p.artifact.alias == draft), None)
        if match is None:
            raise MoveError(f"{draft!r} is not a draft that matches {self.artifact.label}")
        return self.required | {"draft": match}

    def voice_file(self, session: Session, tier: Tier, changing: set[int]) -> dict[str, str]:
        """The voice file's path by its role, or nothing when it is not on the tier."""
        if self.voice is None:
            return {}
        try:
            return files(session, tier, {"voice": self.voice}, changing) or {}
        except MoveError:
            return {}

    def inventory(self, session: Session, tier: Tier, changing: set[int]) -> dict:
        found = None if self.unavailable else files(session, tier, self.required, changing)
        needs = self.required
        if found is not None and (voice := self.voice_file(session, tier, changing)):
            found, needs = found | voice, needs | {"voice": self.voice}
        drafts = []
        for part in self.drafts:
            if not listed(part.artifact):
                continue
            path = files(session, tier, {"draft": part}, changing)
            drafts.append(part.entry(session) | {
                "engines": bundled_engines(self.artifact) if part.artifact is self.artifact
                else draft_engines(part.artifact, self.artifact),
                # Its own: they decide whether it may run on the engine its model gets.
                "incompatible_engines": engine_support.incompatible(part.artifact),
                "on_serving_tier": path is not None,
                # A cache of its own, beside its model's. Not for a draft in the model's own
                # files: the model's number is the only one read from them.
                **({} if part.artifact is self.artifact else _context_bytes(part.artifact)),
                **({"file": path["draft"]} if path is not None else {})})
        return self.required["model"].entry(session) | {
            "format": self.artifact.format, "engines": engine_types(self.artifact),
            "suggested_engines": engine_support.suggested(self.artifact),
            "incompatible_engines": engine_support.incompatible(self.artifact),
            # What the model produces, a hint from its source. Left out when not known.
            **({"model_type": self.artifact.model_type}
               if artifact_type.known(self.artifact) else {}),
            # Left out when not known: empty (not read) and 0 (none stated) alike.
            **({"context_length": length} if (length := self.artifact.context_length) else {}),
            **_context_bytes(self.artifact),
            "on_serving_tier": found is not None,
            **({"files": found} if found is not None else {}),
            "dependencies": [part.entry(session) | {"role": role}
                             for role, part in needs.items() if role != "model"],
            "drafts": drafts,
        }


def _context_bytes(artifact: Artifact) -> dict[str, int]:
    """The memory each token of context takes, left out when not known, as the length is."""
    per_token = artifact.context_bytes_per_token
    return {"context_bytes_per_token": per_token} if per_token else {}


def members(artifact: Artifact, parts: dict[str, Part]) -> list[int]:
    """The other artifacts these parts are in: what a move brings with `artifact`."""
    return sorted({p.artifact.id for p in parts.values()} - {artifact.id})


def files(session: Session, tier: Tier, parts: dict[str, Part],
          changing: set[int]) -> dict[str, str] | None:
    """Each part's path under the tier root, or None unless all have a verified copy there
    that no claimed job is removing or replacing (`changing`: dispatch.changing, read before
    this, so that a job that ends in between cannot hide from both)."""
    out = {}
    for role, part in parts.items():
        copy = session.scalar(select(Copy).where(
            Copy.artifact_id == part.artifact.id, Copy.tier_id == tier.id,
            Copy.state == CopyState.verified, Copy.path_mismatch.is_not(True)))
        if copy is None or copy.id in changing:
            return None
        folder = dispatch.folder_of(copy)
        if folder is None:
            raise MoveError(f"the recorded copy path for {part.artifact.alias} is invalid")
        inner = part.path
        if out_of_reach(part.artifact, tier, part.path) is not None:
            # The path is the view's: the front door compares it with those oMLX lists.
            if (view := views.shown(copy, part.path)) is None:
                return None
            folder, inner = VIEWS_ROOT, view
        try:
            path = checked_relative(roots.shown(tier, folder))
            if inner:
                path /= checked_relative(inner)
        except TransferError as error:
            raise MoveError(
                f"invalid serving path for {part.artifact.alias}: {error}") from error
        out[role] = path.as_posix()
    return out


def has_copy(artifact: Artifact) -> bool:
    return any(c.state == CopyState.verified for c in artifact.copies)


def listed(artifact: Artifact) -> bool:
    """Whether inventory lists the artifact, as far as its copies go: it has a verified one, or
    it is an update of a model that was here, so an older revision of its alias has or had one.
    Such a model comes by itself, and the front door holds a request only for a model that is
    listed (issue 368). A first download is not listed before its copy is verified, nor a model
    before its codec's is: that download can fail on its own (issue 472)."""
    return _came(artifact) and _codec_to_come(artifact) is None


def _codec_to_come(artifact: Artifact) -> Artifact | None:
    return next((d.requires for d in artifact.dependencies
                 if d.kind == DependencyKind.codec and not _came(d.requires)), None)


def _came(artifact: Artifact) -> bool:
    if has_copy(artifact):
        return True
    session = object_session(artifact)
    return session is not None and session.scalar(select(Copy.id).join(
        Artifact, Copy.artifact_id == Artifact.id).where(
            Artifact.alias == artifact.alias, Artifact.id != artifact.id,
            Artifact.superseded_by_id.is_not(None),
            # An update that began to replace the files leaves the older copy `partial`.
            or_(Copy.state == CopyState.verified, Copy.verified_at.is_not(None)),
        ).limit(1)) is not None


def engine_types(artifact: Artifact) -> list[str]:
    """The engine types the artifact works with, as far as is known (verified or
    compatible, `engine_support`): a hint, possibly empty."""
    return engine_support.hint(artifact)


def can_draft_for(draft: Artifact, model: Artifact) -> bool:
    """Whether the formats of a draft and a model work together. Splash reads its safetensors
    draft beside a GGUF model too."""
    if model.format in splash.FORMATS and (
            splash.is_splash_draft(draft) or engine_support.splash_draft(draft)):
        return True
    return (draft.format == "gguf") == (model.format == "gguf")


def draft_engines(artifact: Artifact, model: Artifact) -> list[str]:
    """The types a linked draft works with. A DFlash2 draft is Splash's alone, so that the
    front door offers it to no other engine; so is any safetensors draft of a GGUF model."""
    if splash.is_splash_draft(artifact) or (artifact.format == "gguf") != (model.format == "gguf"):
        return [t for t in (splash.ENGINE,) if t not in (artifact.incompatible_engines or [])]
    return engine_types(artifact)


def bundled_engines(artifact: Artifact) -> list[str]:
    """The same for the draft in an MLX build's own files: oMLX, unless the user marked it.
    Seeing the model loaded says nothing of its draft."""
    return [t for t in ("omlx",) if t not in (artifact.incompatible_engines or [])]


def available(artifact: Artifact, tier: Tier) -> bool:
    """Whether the catalog would serve it from `tier`: not removed, superseded, retired or
    assigned to another tier."""
    return not (artifact.removed or artifact.superseded or (
        artifact.assigned_tier is not None and artifact.assigned_tier.id != tier.id))


def _companion_table(artifact: Artifact) -> str | None:
    """The companion table in the artifact's own files (a split or Strata build), if any."""
    if artifact.format != "gguf":
        return None
    found = gguf_roles.assign((f.path for f in artifact.files), repo=artifact.repo)
    return next(iter(found.files.get(Role.table, ())), None)


def _own_table(artifact: Artifact) -> ArtifactFile | None:
    """The companion table a split build is served with, from its own files. Raises MoveError
    for a Strata build, which the contract has no roles for, and when the lock does not say
    that the model is served with exactly this table."""
    if artifact.format != "gguf":
        return None
    found = gguf_roles.assign((f.path for f in artifact.files), repo=artifact.repo)
    strata = sorted(f.path for f in artifact.files if is_trunk(f.path) or (
        is_strata_table(f.path) and f.path in found.files.get(Role.table, ())))
    if strata:
        raise MoveError(f"{artifact.label} has parts of a Strata build ({', '.join(strata)}): the "
                        "front door cannot be told about one and its companion table")
    tables = found.files.get(Role.table, ())
    if not tables or found.main is None:    # `_primary` says why there is no model
        return None
    if len(tables) > 1:
        raise MoveError(f"{artifact.label} has {len(tables)} companion tables "
                        f"({', '.join(tables)}), and a split build is served with one")
    if found.lacks(table=True) is None and not found.split:
        raise MoveError(f"{artifact.label} has the companion table {tables[0]} beside a complete "
                        "model, and nothing says that the model needs it")
    return next(f for f in artifact.files if f.path == tables[0])


def _folder(artifact: Artifact) -> str:
    return build_folder(f.path for f in artifact.files) or ""


def _primary(artifact: Artifact, need: Role = Role.model, dependency: bool = False,
             table: bool = False) -> str:
    """The path the artifact is loaded by: a GGUF file (`gguf_roles.assign`, which says what
    the arguments mean), else its build folder. `table`: it is served with its companion
    table. Raises MoveError when its lock does not say, or lacks a part of the model."""
    if artifact.format != "gguf":
        return _folder(artifact)
    found = gguf_roles.assign((f.path for f in artifact.files), need, dependency,
                              artifact.repo)
    if dependency and not found.candidates:
        return ""
    if found.main is None:
        raise MoveError(f"{artifact.label} {found.problem}")
    if (why := found.lacks(table)) is not None:
        raise MoveError(f"{artifact.label} {why}")
    return found.main


def out_of_reach(artifact: Artifact, tier: Tier, path: str) -> str | None:
    """Why oMLX does not find the model at `path` in the artifact's library folder on `tier`,
    or None when it does (issue 268). oMLX takes a folder with a `config.json` for a model and
    looks `OMLX_LEVELS` levels below `hf`: `hf/<owner>/<repo>` is found, a build folder in it
    is not. Judged by the folder the copy on `tier` has, or would get. A model known to work
    with mlx-serve and not with oMLX is in reach wherever it is (issue 436)."""
    if artifact.format == "gguf":
        return None
    folder = next((found for c in artifact.copies
                   if c.tier_id == tier.id and c.state == CopyState.verified
                   and (found := dispatch.folder_of(c))), artifact.library_folder)
    model = PurePosixPath(folder, path)
    where = str(model)
    if len(model.parts) - 1 <= OMLX_LEVELS:   # the first part is `hf` itself
        names = {f.path for f in artifact.files}
        if path or "config.json" in names or not any(
                n.endswith("/config.json") for n in names):
            return None
        where = f"a folder inside {model}"    # nothing at the top for oMLX to find
    known = engine_types(artifact)
    if "mlx-serve" in known and "omlx" not in known:
        return None    # it is not for oMLX, and mlx-serve loads the folder it is given
    return (f"its model files are in {where}, and oMLX looks for models at most "
            f"{OMLX_LEVELS} folders below hf")


def unseen(artifact: Artifact, tier: Tier, path: str, settings: Settings) -> str | None:
    """Why the front door is not offered the model at `path`: oMLX does not reach it, no view
    shows it and none is to come (tiers/views.py). None while one is: the copy on `tier`
    waits for its view, or is still to be made (issue 443)."""
    why = out_of_reach(artifact, tier, path)
    if why is None:
        return None
    row = _on(artifact, tier)
    if views.shown(row, path) is not None:
        return None
    # What went wrong with a copy that is gone, or is being made again, says nothing of the next.
    if (row is not None and row.state == CopyState.verified
            and (problem := views.problem(row, path)) is not None):
        return f"{why}; no view of it could be made: {problem}"
    return None if views.possible(artifact, path, tier, settings) else why


def _on(artifact: Artifact, tier: Tier) -> Copy | None:
    return next((c for c in artifact.copies if c.tier_id == tier.id), None)


def awaiting_view(tier: Tier, parts: dict[str, Part], settings: Settings) -> set[int]:
    """The artifacts of these parts that have a verified copy on `tier` whose view is still
    to come. Raises MoveError for a part that needs a view and gets none: nothing would end
    the wait for it."""
    waiting = set()
    for part in parts.values():
        art, row = part.artifact, _on(part.artifact, tier)
        if out_of_reach(art, tier, part.path) is None or views.shown(row, part.path) is not None:
            continue
        if (why := unseen(art, tier, part.path, settings)) is not None:
            raise MoveError(f"{art.label} cannot be served: {why}")
        if row is not None and row.state == CopyState.verified:
            waiting.add(art.id)
    return waiting


def _gone(artifact: Artifact) -> bool:
    return artifact.removed or artifact.superseded


def refusal(artifact: Artifact, tier: Tier, settings: Settings,
            roles: frozenset[str]) -> str | None:
    """Why prepare would refuse a current artifact set to automatic because of its files or
    dependencies, whatever tier it is assigned to now, to a front door that knows `roles`.
    None when it would not."""
    try:
        model = _described(artifact, tier, settings, roles, automatic=True)
        awaiting_view(tier, model.required, settings)   # refuses a part that gets no view
        return model.unavailable
    except MoveError as error:
        return str(error)


def _assigned_elsewhere(artifact: Artifact, tier: Tier, settings: Settings,
                        roles: frozenset[str]) -> str:
    """Why a current model assigned to another tier than `tier`, the serving one, is not
    offered, with what would still keep it back afterwards."""
    home = artifact.assigned_tier
    why = (f"it is retired (assigned to the archive tier {home.name})"
           if home.role == TierRole.archive else f"it is assigned to {home.name}")
    offer = f"Automatic or the serving tier {tier.name} would offer it"
    second = refusal(artifact, tier, settings, roles)
    return f"{why}; {offer}" + (f" once this is solved too: {second}" if second else "")


def withheld(artifact: Artifact, tier: Tier, users: list[Artifact],
             settings: Settings, roles: frozenset[str]) -> str | None:
    """Why a front door that knows `roles` is not offered this artifact: a model by its
    assignment, its files or its dependencies; a draft of the `users` that depend on it by its
    own files. None for a removed or superseded one, and for a dependency left out for another
    reason."""
    if not users and artifact.role == "draft":
        return None   # never offered as a model of its own
    if not users and not _gone(artifact) and not available(artifact, tier):
        return _assigned_elsewhere(artifact, tier, settings, roles)
    if not users and available(artifact, tier) and (several := projectors_to_choose(artifact)):
        return (f"its lock has {len(several)} vision projectors, and it is served with one: "
                "choose the one to keep")
    if users:
        offered = any(d.requires_id == artifact.id and d.kind == DependencyKind.draft
                      for u in users if u.format == "mlx" for d in u.dependencies)
    else:
        offered = artifact.format == "mlx"
    if not available(artifact, tier):
        return None
    if offered and (why := unseen(artifact, tier, _folder(artifact), settings)) is not None:
        return why
    if any(d.requires_id == artifact.id and d.kind == DependencyKind.draft
           for u in users for d in u.dependencies):
        try:
            _primary(artifact, Role.draft, dependency=True)
        except MoveError as error:
            return str(error)
    if users:
        return None
    why = refusal(artifact, tier, settings, roles)
    if why is None and has_copy(artifact) and (codec := _codec_to_come(artifact)):
        return f"its codec {codec.label} has no verified copy yet"
    return why


def _is_projector(path: str) -> bool:
    return gguf_roles.role_of(path) is Role.projector


def projectors_to_choose(artifact: Artifact) -> list[ArtifactFile]:
    """The projectors in the lock of an artifact that has several, the default first: the
    user chooses the one it keeps (tiers/projectors.py). Empty for one with none or one, and
    for one whose projector is an artifact of its own, linked as a dependency."""
    several = [f for f in artifact.files if _is_projector(f.path)]
    if artifact.format != "gguf" or len(several) < 2 or any(
            d.kind == DependencyKind.projector for d in artifact.dependencies):
        return []
    return projector_order(several)


def _bundled(artifact: Artifact, root: str) -> Part | None:
    """The draft in an MLX build's own `<build>-mtp` folder. It is as deep as the build, and
    has a view of its own where the build has one."""
    if not root or artifact.format != "mlx":
        return None
    main = root.lower() + MTP_SUFFIX + "/"
    found = [f for f in artifact.files if f.path.lower().startswith(main)]
    if not any(f.path.lower().endswith("/config.json") for f in found) or not any(
            f.path.lower().endswith(".safetensors") for f in found):
        return None
    return Part(artifact, found[0].path.split("/", 1)[0], sum(f.size or 0 for f in found))


def _linked_drafts(artifact: Artifact, tier: Tier) -> tuple[list[Part], dict[str, str]]:
    """The linked drafts that match, and by alias why one cannot be named to the front door."""
    out, hidden = [], {}
    for link in artifact.dependencies:
        draft = link.requires
        if (link.kind != DependencyKind.draft or not available(draft, tier)
                or not can_draft_for(draft, artifact)
                # The contract has no role for a draft's own dependencies.
                or any(d.kind != DependencyKind.draft for d in draft.dependencies)
                or _companion_table(draft) is not None):
            continue
        try:
            path = _primary(draft, Role.draft, dependency=True)
        except MoveError as error:
            hidden[draft.alias] = str(error)
            continue
        if path or draft.format != "gguf":
            out.append(Part(draft, path, draft.total_bytes or 0))
    return out, hidden


def _voice(artifact: Artifact, tier: Tier) -> Part | None:
    """The linked voice file, when it can be named. No reason is kept: the model is served
    without it all the same."""
    dep = next((d.requires for d in artifact.dependencies
                if d.kind == DependencyKind.voice), None)
    if dep is None or not available(dep, tier):
        return None
    try:
        path = _primary(dep, Role.voice, dependency=True)
    except MoveError:
        return None
    return Part(dep, path, dep.total_bytes or 0) if path else None


def describe(artifact: Artifact, tier: Tier, settings: Settings,
             roles: frozenset[str] = BASE_ROLES) -> Model:
    """`artifact` as a front door that knows `roles` may load it from `tier`. Raises MoveError
    when it cannot be served, its lock does not say which file plays which role, or it needs
    a role the front door does not know."""
    if not available(artifact, tier):
        raise MoveError(f"{artifact.label} cannot be served: removed, superseded or "
                        "assigned elsewhere")
    return _described(artifact, tier, settings, roles)


def _described(artifact: Artifact, tier: Tier, settings: Settings, roles: frozenset[str],
               automatic: bool = False) -> Model:
    """`describe` without the artifact's own assignment. `automatic`: as if it had none, which
    its dependencies then follow (catalog/follow.py), so theirs does not count either."""
    if not artifact.files:
        raise MoveError(f"{artifact.label} has no files in its lock")
    table = _own_table(artifact)
    primary = _primary(artifact, table=table is not None)
    # Of the formats the front door serves, only MLX goes to oMLX.
    if artifact.format == "mlx" and (
            why := unseen(artifact, tier, primary, settings)) is not None:
        raise MoveError(f"{artifact.label} cannot be served: {why}")

    needs: dict[str, Part] = {}
    unavailable = None
    seen = {artifact.id}
    pending = [artifact]
    while pending:
        for link in pending.pop().dependencies:
            dep = link.requires
            if link.kind == DependencyKind.draft or dep.id in seen:
                continue
            if link.kind == DependencyKind.voice:
                continue   # optional: `_voice`
            role = "mmproj" if link.kind == DependencyKind.projector else link.kind.value
            if role in needs:
                raise MoveError(f"more than one required {role} for {artifact.label}")
            path = next((f.path for f in dep.files if role == "mmproj"
                         and _is_projector(f.path)), None) or _primary(
                             dep, Role.codec if role == "codec" else Role.model, dependency=True)
            if role == "codec" and not path:
                raise MoveError(f"{dep.label} has no codec file in its lock")
            needs[role] = Part(dep, path, dep.total_bytes or 0)
            if _gone(dep) if automatic else not available(dep, tier):
                unavailable = unavailable or (
                    f"required {role} {dep.label} is unavailable on the serving tier")
            seen.add(dep.id)
            pending.append(dep)

    if artifact.sound_needs == artifact_type.NEEDS_CODEC and "codec" not in needs:
        raise MoveError(f"{artifact.label} needs a codec and none is linked: get it in the "
                        "Library, under Codec and voice")

    # `bytes` counts each file once: a part in the model's own files is listed by itself.
    projectors = [f for f in artifact.files if _is_projector(f.path)]
    if "mmproj" not in needs and projectors:
        if len(projectors) > 1:
            raise MoveError(f"more than one projector in the lock for {artifact.label}: "
                            "choose one in the Library")
        needs["mmproj"] = Part(artifact, projectors[0].path, projectors[0].size or 0)
    if table is not None:
        needs["ple"] = Part(artifact, table.path, table.size or 0)
    # A dependency with a role the contract never had is listed: the front door judges it.
    for role in needs:
        if role in ROLES and role not in roles:
            raise MoveError(f"{artifact.label} is served with the {_CALLED[role]} "
                            f"{needs[role].path}, and the front door has not said that it "
                            f"knows the role {role}")
    own = sum(p.bytes for p in needs.values() if p.artifact is artifact)
    drafts, unnamed = _linked_drafts(artifact, tier)
    if (bundled := _bundled(artifact, primary)) is not None:
        drafts.insert(0, bundled)
        own += bundled.bytes
    hidden = {} if artifact.format != "mlx" else {
        p.artifact.alias: why for p in drafts
        if (why := unseen(p.artifact, tier, p.path, settings)) is not None}
    drafts = [p for p in drafts if p.artifact.alias not in hidden]
    model = Part(artifact, primary, max(0, (artifact.total_bytes or 0) - own))
    return Model(artifact, {"model": model} | needs, tuple(drafts), unavailable,
                 unnamed | hidden, _voice(artifact, tier) if "voice" in roles else None)

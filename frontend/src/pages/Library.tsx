// Library: every artifact and its copies per tier (phase 1 fills copies from NAS manifests).
import { Fragment, useEffect, useState } from "react";
import {
  api,
  gb,
  heldRefusal,
  since,
  type Artifact,
  type HeldRefusal,
  type Job,
  type Jobs,
  type Mode,
  type Move,
  type MovePhase,
  type Tier,
  type UpdateStatus,
} from "../api";
import ArtifactControls, { inUseShort, inUseText } from "../components/ArtifactControls";
import LibraryFilters from "../components/LibraryFilters";
import NoteEditor from "../components/NoteEditor";
import { modelHref } from "../components/RemoveModel";
import { downloadAgainHref } from "../modelLink";
import { apply, emptyFilters, fromQuery, toQuery, type Filters, type SortKey, type SortState } from "../libraryFilter";
import FoundPanel from "./FoundPanel";

// What an open move request is doing now (GET /api/moves, `phase`).
const MOVE_PHASE_LABEL: Record<MovePhase, string> = {
  pending: "needs approval",
  queued: "in progress",
  running: "copying",
  waiting_room: "waiting for room",
  waiting_agent: "waiting for an agent",
  blocked: "blocked",
  failed: "failed",
  done: "done",
  cancelled: "cancelled",
};
const MOVE_PHASE_CLASS: Record<MovePhase, string> = {
  pending: "job-proposed",
  queued: "job-queued",
  running: "job-running",
  waiting_room: "job-queued",
  waiting_agent: "job-proposed",
  blocked: "op-blocked",
  failed: "job-failed",
  done: "job-queued",
  cancelled: "job-queued",
};

// Alias, Repository, Format, Size, Tier, Last used, Requests, Depends on: what an expanded row spans.
const COLS = 8;

const SORTERS: Record<SortKey, (a: Artifact, b: Artifact) => number> = {
  alias: (a, b) => a.label.localeCompare(b.label),
  size: (a, b) => (a.total_bytes ?? -1) - (b.total_bytes ?? -1),
  last_used: (a, b) => (a.last_used ? Date.parse(a.last_used) : 0) - (b.last_used ? Date.parse(b.last_used) : 0),
  requests: (a, b) => a.requests_30d - b.requests_30d,
};

const PATH_MISMATCH =
  "Recorded outside the tier's model folder; no job runs on it until the root is fixed or the record removed.";

// Who runs a job, or why a queued one has nobody yet.
function jobAgent(j: Job) {
  if (j.agent) return <span className="muted"> · by {j.agent === "local" ? "the local agent" : j.agent}</span>;
  if (j.state === "queued" && j.waits_for) return <span className="muted"> · {j.waits_for}</span>;
  if (j.state === "queued" && !j.has_agent) return <span className="muted"> · no agent on that tier yet</span>;
  return null;
}

// A download from the source in place of a copy no agent can make (rule redownload,
// docs/tiering.md "Copy routing"): only ever proposed; the user's approval is the only one.
const REDOWNLOAD = "redownload";

// A removal that Remove model started is not cancelled: the model stays removed. A failed
// download or import is cancelled to dismiss it (an import is not retried).
const cancellable = (j: Job) =>
  j.rule !== "remove-model" &&
  (j.state === "queued" ||
  (j.state === "running" && j.op !== "remove") ||
  ((j.op === "download" || j.op === "import") && j.state === "failed"));

// Updates (docs/model-browser.md, "Updates in the Library"). The update check runs only for a
// current artifact with a source; an older service sends no `update` at all.
const checkable = (a: Artifact) => !a.superseded && !a.removed && !a.repo.startsWith("local/");
const short = (rev: string | null | undefined) => (rev ? rev.slice(0, 8) : "a newer commit");
const changedFiles = (files: string[]) =>
  files.length === 0
    ? ""
    : ` Files changed: ${files.slice(0, 8).join(", ")}${files.length > 8 ? ` and ${files.length - 8} more` : ""}.`;
const interval = (hours: number) =>
  hours === 0 ? "only when asked" : hours % 24 === 0 ? `every ${hours / 24 === 1 ? "day" : `${hours / 24} days`}` : `every ${hours} h`;

// What the update rule is doing about an artifact's update, when the rule is automatic: its job,
// a guard it waits on, or nothing yet (it is queued at the next worker pass).
function autoUpdate(a: Artifact, jobs: Jobs | null): { label: string; reason: string } {
  const job = (jobs?.jobs ?? []).find(
    (j) =>
      (j.rule === "update" || j.rule === "update-copy") &&
      (j.artifact_id === a.id || j.artifact === a.alias) &&
      (j.state === "proposed" || j.state === "queued" || j.state === "running"),
  );
  if (job) return { label: job.state, reason: `${job.op} to ${job.tier}${job.detail ? `: ${job.detail}` : ""}` };
  const wait = (jobs?.waiting ?? []).find((w) => w.artifact === a.alias || w.artifact === a.label);
  if (wait) return { label: "waiting", reason: wait.reason };
  // The rule leaves an update alone while another download of the model is open.
  const busy = (jobs?.jobs ?? []).find(
    (j) =>
      j.op === "download" &&
      (j.artifact_id === a.id || j.artifact === a.alias || j.artifact.startsWith(`${a.alias}@`)) &&
      (j.state === "queued" || j.state === "running" || j.state === "cancelling"),
  );
  if (busy)
    return {
      label: "waiting",
      reason: `its download to ${busy.tier} is ${busy.state}; the update starts once that download ends`,
    };
  return {
    label: "due",
    reason: "the update rule starts it at the next worker pass (inside the housekeeping window when one is set)",
  };
}

function SortTh({
  label, k, sort, onSort, className, title,
}: {
  label: string;
  k: SortKey;
  sort: { key: SortKey; desc: boolean } | null;
  onSort: (k: SortKey) => void;
  className?: string;
  title?: string;
}) {
  const on = sort?.key === k;
  return (
    <th className={className} title={title} aria-sort={on ? (sort.desc ? "descending" : "ascending") : "none"}>
      <button className="link sort" onClick={() => onSort(k)}>
        {label}
        <span aria-hidden="true">{on ? (sort.desc ? " ▾" : " ▴") : ""}</span>
      </button>
    </th>
  );
}

export default function Library() {
  const [rows, setRows] = useState<Artifact[] | null>(null);
  const [tiers, setTiers] = useState<Tier[]>([]);
  const [note, setNote] = useState<string | null>(null);

  // The note editor: which artifact's row is open.
  const [openNote, setOpenNote] = useState<number | null>(null);

  const [jobs, setJobs] = useState<Jobs | null>(null);
  const [moves, setMoves] = useState<Move[]>([]);

  // Updates: when the check last ran, the update rule's mode (null: unknown, an older service),
  // a Check now in progress, and an Update a held entry refused.
  const [updateStatus, setUpdateStatus] = useState<UpdateStatus | null>(null);
  const [updateMode, setUpdateMode] = useState<Mode | null>(null);
  const [checking, setChecking] = useState<number | "all" | null>(null);
  const [updating, setUpdating] = useState<number | null>(null);
  const [heldUpdate, setHeldUpdate] = useState<{ artifact: Artifact; refusal: HeldRefusal } | null>(null);
  const autoUpdates = updateMode === "auto";

  // Which artifact's per-tier copies row is open.
  const [openCopies, setOpenCopies] = useState<number | null>(null);

  // Column sort; null keeps the catalog's own order.
  // The filters and the sort live in the URL (`#library?format=gguf&sort=size`), so a view can
  // be shared and survives a reload.
  const [initial] = useState(() => fromQuery(location.hash.split("?")[1] ?? ""));
  const [sort, setSort] = useState<SortState | null>(initial.sort);
  const onSort = (k: SortKey) =>
    setSort(sort?.key === k ? { key: k, desc: !sort.desc } : { key: k, desc: k !== "alias" });
  const sorted = rows && sort
    ? [...rows].sort((a, b) => (sort.desc ? -1 : 1) * SORTERS[sort.key](a, b))
    : rows;

  // The filter narrows the table only; the transfers and move requests below stay whole.
  const [filters, setFilters] = useState<Filters>(initial.filters);
  useEffect(() => {
    history.replaceState(null, "", `#library${toQuery(filters, sort)}`);
  }, [filters, sort]);
  // The page's own address changes do not fire `hashchange` (replaceState), so one that does
  // is the user opening another Library address (a saved link, Back, a typed hash) while this
  // page is shown: take its filters and sort.
  useEffect(() => {
    const onHash = () => {
      if (!/^#library(\?|$)/.test(location.hash)) return;
      const next = fromQuery(location.hash.split("?")[1] ?? "");
      setFilters(next.filters);
      setSort(next.sort);
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  const filtering = JSON.stringify(filters) !== JSON.stringify(emptyFilters());
  // Removed models are hidden until "Show removed" is ticked; one still being removed is always
  // shown, so a model never looks gone while a copy of it is left.
  const [showRemoved, setShowRemoved] = useState(false);
  const removedCount = (rows ?? []).filter((a) => a.removed === "removed").length;
  const listed = (sorted ?? []).filter((a) => showRemoved || filters.flags.includes("removed") || a.removed !== "removed");
  const shown = apply(sorted ?? [], filters, showRemoved);

  // Tiers hottest first, so the copy strip always reads Tier 1 on the left.
  const byLevel = [...tiers].sort((x, y) => x.level - y.level);

  // What the copy strip says to a screen reader or on hover.
  const copySummary = (a: Artifact) =>
    byLevel
      .map((t) => {
        const c = a.copies.find((x) => x.tier === t.name);
        return `${t.name}: ${c ? c.state : "no copy"}${a.assigned_tier_id === t.id ? " (assigned)" : ""}`;
      })
      .join(", ");

  const load = () => {
    api.artifacts().then(setRows).catch((e) => setNote(String(e)));
    api.tiers().then(setTiers).catch(() => setTiers([]));
    api.jobs().then(setJobs).catch(() => setJobs(null));
    api.moves().then(setMoves).catch(() => setMoves([]));
    api.updateStatus().then(setUpdateStatus).catch(() => setUpdateStatus(null));
    api
      .automation()
      .then((s) => setUpdateMode(s.settings.update ?? null))
      .catch(() => setUpdateMode(null));
  };
  useEffect(load, []);

  // While transfers are open, refresh so copy states and progress stay current.
  const busy =
    !!jobs?.jobs.some((j) => j.state === "queued" || j.state === "running" || j.state === "cancelling") ||
    moves.some((m) => m.state === "approved");
  const openMoves = moves.filter((m) => m.state === "pending" || m.state === "approved");
  useEffect(() => {
    if (!busy) return;
    const timer = setInterval(load, 3000);
    return () => clearInterval(timer);
  }, [busy]);

  async function assign(a: Artifact, value: string) {
    setNote(null);
    try {
      await api.assignTier(a.id, value === "" ? null : Number(value));
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    }
    load();
  }

  async function moveOnce(a: Artifact, value: string) {
    if (value === "") return;
    setNote(null);
    try {
      await api.requestMove(a.id, Number(value));
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    }
    load();
  }

  // The Tier menu holds both actions: "assign:<id>" (empty id: automatic) and "move:<id>".
  function tierAction(a: Artifact, value: string) {
    const [kind, id] = value.split(":");
    if (kind === "move") moveOnce(a, id);
    else assign(a, id);
  }

  function toggleNote(a: Artifact) {
    setOpenNote(openNote === a.id ? null : a.id);
  }

  async function jobAction(run: Promise<unknown>) {
    try {
      await run;
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    }
    load();
  }

  // Check now: every artifact (null) or one.
  async function checkUpdates(a: Artifact | null) {
    setNote(null);
    setChecking(a ? a.id : "all");
    try {
      const checked = await api.checkUpdates(a ? a.id : undefined);
      const found = checked.filter((x) => x.update?.state === "available" || x.update?.state === "held" || x.update?.state === "retired");
      const failed = checked.filter((x) => x.update?.state === "error");
      setNote(
        a
          ? found.length
            ? `${a.label}: an update is on the source.`
            : failed.length
              ? `${a.label}: not checked: ${failed[0].update?.error ?? "the source did not answer"}.`
              : `${a.label}: no update.`
          : `Checked ${checked.length} model${checked.length === 1 ? "" : "s"}: ` +
              `${found.length} with an update` +
              (failed.length ? `, ${failed.length} not checked (${failed.map((x) => x.label).join(", ")})` : "") +
              ".",
      );
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    }
    setChecking(null);
    load();
  }

  // Update: the user's approval for this one update (the download and the copies that replace
  // the older revision on every other tier that holds it).
  async function applyUpdate(a: Artifact) {
    setNote(null);
    setHeldUpdate(null);
    setUpdating(a.id);
    try {
      const out = await api.applyUpdate(a.id);
      setNote(
        `Updating ${a.label} to ${short(a.update?.latest_revision)}: downloading to ${out.job.tier}; the new revision then ` +
          "replaces the older one on every other tier that holds it, each waiting while the model is in use.",
      );
    } catch (e) {
      const refusal = heldRefusal(e);
      if (refusal) setHeldUpdate({ artifact: a, refusal });
      else setNote(e instanceof Error ? e.message : String(e));
    }
    setUpdating(null);
    load();
  }

  // The update badge, and whether the row offers Update (docs/model-browser.md, "Updates in the Library").
  function updateBadge(a: Artifact) {
    const u = a.update;
    if (!u || !checkable(a)) return null;
    const files = changedFiles(u.files);
    if (u.state === "error")
      return (
        <span className="badge" title={`The update check could not read the source: ${u.error ?? "no reason given"}`}>
          not checked
        </span>
      );
    if (u.state === "held")
      return (
        <span
          className="badge warn"
          title={`Commit ${short(u.latest_revision)} changes this variant, but it is held at ${short(a.revision)}.${files} Untick Hold revision, or add the commit as a new alias on the model page.`}
        >
          update held
        </span>
      );
    if (u.state === "retired")
      return (
        <span
          className="badge"
          title={`Commit ${short(u.latest_revision)} changes this variant.${files} Retired: the update rule leaves it; Update downloads it to the archive tier.`}
        >
          update
        </span>
      );
    if (u.state !== "available") return null;
    if (autoUpdates) {
      const now = autoUpdate(a, jobs);
      return (
        <span
          className="badge cap"
          title={`Commit ${short(u.latest_revision)} changes this variant.${files} The update rule applies it automatically: ${now.label}. ${now.reason}.`}
        >
          update · {now.label}
        </span>
      );
    }
    return (
      <span className="badge cap" title={`Commit ${short(u.latest_revision)} changes this variant.${files}`}>
        update
      </span>
    );
  }
  const offersUpdate = (a: Artifact) =>
    checkable(a) &&
    (a.update?.state === "retired" || (a.update?.state === "available" && !autoUpdates));

  const [picked, setPicked] = useState<Set<number>>(new Set());
  const proposedIds = (jobs?.jobs ?? []).filter((j) => j.state === "proposed").map((j) => j.id);
  const pickedIds = proposedIds.filter((id) => picked.has(id));

  function togglePick(id: number) {
    setPicked((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function bulkJobs(call: (id: number) => Promise<unknown>) {
    const results = await Promise.allSettled(pickedIds.map(call));
    const failed = results.filter((r) => r.status === "rejected") as PromiseRejectedResult[];
    if (failed.length > 0) {
      const why = failed[0].reason instanceof Error ? failed[0].reason.message : String(failed[0].reason);
      setNote(`${failed.length} of ${results.length} failed: ${why}`);
    }
    setPicked(new Set());
    load();
  }

  async function importRegistry() {
    setNote("Importing…");
    try {
      const r = await api.importRegistry();
      setNote(
        `Created ${r.created.length}, updated ${r.updated.length}` +
          (r.unlocked.length ? `; not locked yet: ${r.unlocked.join(", ")}` : "") +
          (r.superseded.length ? `; new revisions: ${r.superseded.join(", ")}` : "") +
          (r.restored_held.length ? `; restored with Hold revision: ${r.restored_held.join(", ")}` : "") +
          (r.skipped.length ? `; skipped: ${r.skipped.join("; ")}` : "") +
          (r.warnings.length ? `; warnings: ${r.warnings.join("; ")}` : ""),
      );
      load();
    } catch (e) {
      setNote(String(e));
    }
  }

  return (
    <div className="page">
      <div className="row toolbar">
        <h2>Library</h2>
        {rows && rows.length > 0 && (
          <input
            type="search"
            className="library-filter"
            value={filters.text}
            placeholder="Filter by alias, repository or note"
            aria-label="Filter models by alias, repository or note"
            onChange={(e) => setFilters({ ...filters, text: e.target.value })}
          />
        )}
        {removedCount > 0 && (
          <label className="check small" title="Models removed from the library: alias, lock and note are kept">
            <input type="checkbox" checked={showRemoved} onChange={(e) => setShowRemoved(e.target.checked)} />
            Show removed ({removedCount})
          </label>
        )}
        {updateStatus && (
          <span
            className="muted small"
            title={`The update check runs ${interval(updateStatus.check_hours)} (Update interval in Settings)`}
          >
            {updateStatus.last_check_at ? `Updates last checked ${since(updateStatus.last_check_at)}` : "Updates not checked yet"}
          </span>
        )}
        {rows && rows.some(checkable) && (
          <button
            onClick={() => checkUpdates(null)}
            disabled={checking !== null}
            title="Look on the source for a newer commit of every model in the library"
          >
            {checking === "all" ? "Checking…" : "Check now"}
          </button>
        )}
        <button onClick={importRegistry}>Import registry</button>
      </div>
      {rows && rows.length > 0 && <LibraryFilters rows={rows} tiers={tiers} filters={filters} onChange={setFilters} />}
      {note && <div className="note" role="status">{note}</div>}
      {heldUpdate && (
        <div className="note" role="status">
          <span className="mono">{heldUpdate.refusal.alias}</span> is held at{" "}
          <span className="mono">{short(heldUpdate.refusal.revision)}</span>: it is not updated to{" "}
          <span className="mono">{short(heldUpdate.refusal.requested)}</span>. Untick Hold revision in its detail row to
          update it, or <a href={modelHref(heldUpdate.artifact)}>add the commit as a new alias on the model page</a>.{" "}
          <button className="link" onClick={() => setHeldUpdate(null)}>Dismiss</button>
        </div>
      )}
      {rows && rows.length === 0 && (
        <p className="muted">The catalog is empty. Import the provisioning repo's registry and lock, or scan a tier below for models that are already there.</p>
      )}
      {rows && rows.length > 0 && filtering && (
        <p className="muted small" role="status">
          {shown.length === 0
            ? "No model matches these filters."
            : `${shown.length} of ${listed.length} models match.`}{" "}
          <button className="link" onClick={() => setFilters(emptyFilters())}>Show all</button>
        </p>
      )}
      {rows && rows.length > 0 && listed.length === 0 && (
        <p className="muted">Every model in the catalog was removed. Tick Show removed to see them.</p>
      )}
      {rows && shown.length > 0 && (
        <table className="library library-models">
          <thead>
            <tr>
              <SortTh label="Alias" k="alias" sort={sort} onSort={onSort} />
              <th>Repository</th>
              <th>Format</th>
              <SortTh label="Size" k="size" sort={sort} onSort={onSort} className="num" />
              <th title="One square per tier, hottest first; the outlined square is the assigned tier. Open Copies for each tier's state and path.">
                Tier
              </th>
              <SortTh label="Last used" k="last_used" sort={sort} onSort={onSort}
                      title="Last time an engine or client reported the model used" />
              <SortTh label="Requests (30 d)" k="requests" sort={sort} onSort={onSort} className="num"
                      title="Requests over the last 30 days; some engines only allow an estimate" />
              <th>Depends on</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((a) => (
              <Fragment key={a.label}>
              <tr className={a.removed === "removed" ? "removed" : a.superseded ? "superseded" : ""}>
                <td className="mono">
                  <button
                    className="link alias-toggle"
                    aria-expanded={openCopies === a.id}
                    title="Show in-use reasons, the protected mark, Hold revision and each tier's copy"
                    onClick={() => setOpenCopies(openCopies === a.id ? null : a.id)}
                  >
                    {a.label}
                  </button>
                  {a.superseded && (
                    <span className="badge" title={`superseded by ${a.superseded_by ?? "a newer revision"}`}>
                      superseded
                    </span>
                  )}
                  {a.removed && (
                    <span
                      className={`badge${a.removed === "removing" ? " warn" : ""}`}
                      title={
                        a.removed === "removing"
                          ? `Being removed: ${a.copies.length} copy record(s) left`
                          : "Removed from the library; alias, lock and note are kept"
                      }
                    >
                      {a.removed}
                    </span>
                  )}
                  {a.removed === "removed" && !a.superseded && !a.repo.startsWith("local/") && (
                    <a
                      className="small download-again"
                      href={downloadAgainHref(a)}
                      title="Open the model page at this model's commit and variant to download it again under this alias"
                    >
                      Download again
                    </a>
                  )}
                  {a.protected && (
                    <span className="badge lib" title="Cannot be downloaded again: it will not be removed from the library while this is set">
                      protected
                    </span>
                  )}
                  {a.held && (
                    <span className="badge lib" title={`Held at ${(a.revision ?? "").slice(0, 8)}: another commit is refused and offered as a new alias`}>
                      held
                    </span>
                  )}
                  {updateBadge(a)}
                  {offersUpdate(a) && (
                    <button
                      className="small"
                      disabled={updating !== null}
                      aria-label={`Update ${a.label} to ${short(a.update?.latest_revision)}`}
                      title={
                        a.update?.state === "retired"
                          ? "Download the newer commit to the archive tier"
                          : "Download the newer commit and replace the older revision on every tier that holds it"
                      }
                      onClick={() => applyUpdate(a)}
                    >
                      {updating === a.id ? "Updating…" : "Update"}
                    </button>
                  )}
                  {a.archive && (
                    <span
                      className={`badge${a.archive.state === "archived" ? " lib" : a.archive.state === "waiting" ? " warn" : ""}`}
                      title={a.archive.detail ?? (a.archive.state === "archived" ? "Its archive copy is verified" : "No verified archive copy yet")}
                    >
                      {a.archive.state}
                    </span>
                  )}
                  {a.personal_use && <span className="badge warn" title="personal-use license">personal</span>}
                  {a.in_use.length > 0 && (
                    <span className="badge use" title={`In use: ${a.in_use.map(inUseText).join("; ")}`}>
                      in use · {inUseShort(a.in_use)}
                    </span>
                  )}
                  {a.copies.some((c) => c.filename_problem) && (
                    <span className="badge warn" title="See copy details for the affected paths">incompatible filename</span>
                  )}
                  {a.copies.some((c) => c.path_mismatch) && (
                    <span className="badge warn" title={PATH_MISMATCH}>path outside tier</span>
                  )}
                  {(a.note || !a.superseded) && (
                    <button
                      className={`link note-toggle${a.note ? " has-note" : ""}`}
                      aria-expanded={openNote === a.id}
                      aria-label={`${a.note ? "Note" : "Add a note"} for ${a.label}`}
                      title={a.note ?? "Write a note about this model"}
                      onClick={() => toggleNote(a)}
                    >
                      {a.note ? "● note" : "+ note"}
                    </button>
                  )}
                </td>
                <td className="small">
                  {a.repo}
                  {a.revision && <span className="mono muted"> @{a.revision.slice(0, 8)}</span>}
                </td>
                <td>
                  {a.format}
                  {a.quantization && <span className="muted"> · {a.quantization}</span>}
                </td>
                <td className="num">{gb(a.total_bytes)}</td>
                <td>
                  {a.removed === "removed" ? (
                    <span className="muted small">—</span>
                  ) : (
                  <div className="tier-cell">
                    <button
                      className="copy-strip"
                      aria-expanded={openCopies === a.id}
                      aria-label={`Copies of ${a.label}: ${copySummary(a)}`}
                      title={copySummary(a)}
                      onClick={() => setOpenCopies(openCopies === a.id ? null : a.id)}
                    >
                      {byLevel.map((t) => {
                        const c = a.copies.find((x) => x.tier === t.name);
                        return (
                          <span
                            key={t.id}
                            className={`sq sq-${c ? c.state : "none"}${a.assigned_tier_id === t.id ? " sq-assigned" : ""}`}
                          />
                        );
                      })}
                      <span className="caret" aria-hidden="true">{openCopies === a.id ? "▴" : "▾"}</span>
                    </button>
                    {a.superseded || a.removed ? null : a.follows.length > 0 ? (
                      <span
                        className="muted small"
                        title={`A dependency takes the tier of the models that use it: ${a.follows.join(", ")}`}
                      >
                        {a.assigned_tier ?? "automatic"} · follows {a.follows.join(", ")}
                      </span>
                    ) : (
                      <select
                        className="assign"
                        value={a.assigned_tier_id === null ? "assign:" : `assign:${a.assigned_tier_id}`}
                        aria-label={`Assigned tier for ${a.label}`}
                        title="Assign a tier and the model is moved there in the background when it is not in use. Move once copies an automatic model to a tier; rules may move it again later."
                        onChange={(e) => tierAction(a, e.target.value)}
                      >
                        <optgroup label="Assign">
                          <option value="assign:">Automatic</option>
                          {byLevel.map((t) => (
                            <option key={t.id} value={`assign:${t.id}`}>
                              {t.name}
                            </option>
                          ))}
                        </optgroup>
                        {a.assigned_tier_id === null && (
                          <optgroup label="Move once">
                            {byLevel
                              .filter((t) => t.role !== "archive")
                              .map((t) => (
                                <option key={t.id} value={`move:${t.id}`}>
                                  Move once to {t.name}
                                </option>
                              ))}
                          </optgroup>
                        )}
                      </select>
                    )}
                  </div>
                  )}
                </td>
                <td className="small" title={a.last_used ?? undefined}>{since(a.last_used)}</td>
                <td className="num">{a.requests_30d}</td>
                <td className="small">{a.dependencies.join(", ") || "—"}</td>
              </tr>
              {openCopies === a.id && (
                <tr className="copies-row">
                  <td colSpan={COLS}>
                    {/* The columns a narrow window hides (styles.css, "Library at narrow widths"). */}
                    <dl className="row-facts">
                      <div>
                        <dt>Repository</dt>
                        <dd>
                          {a.repo}
                          {a.revision && <span className="mono muted"> @{a.revision.slice(0, 8)}</span>}
                        </dd>
                      </div>
                      <div className="phone-fact">
                        <dt>Format</dt>
                        <dd>
                          {a.format}
                          {a.quantization && <span className="muted"> · {a.quantization}</span>}
                        </dd>
                      </div>
                      <div className="phone-fact">
                        <dt>Size</dt>
                        <dd>{gb(a.total_bytes)}</dd>
                      </div>
                      <div>
                        <dt>Last used</dt>
                        <dd title={a.last_used ?? undefined}>{since(a.last_used)}</dd>
                      </div>
                      <div>
                        <dt>Requests (30 d)</dt>
                        <dd>{a.requests_30d}</dd>
                      </div>
                      <div>
                        <dt>Depends on</dt>
                        <dd>{a.dependencies.join(", ") || "—"}</dd>
                      </div>
                    </dl>
                    <ArtifactControls artifact={a} onChanged={load} />
                    {checkable(a) && (
                      <div className="update-detail small">
                        <strong>Update</strong> <UpdateText a={a} auto={autoUpdates} jobs={jobs} />{" "}
                        {offersUpdate(a) && (
                          <button className="primary" disabled={updating !== null} onClick={() => applyUpdate(a)}>
                            {updating === a.id ? "Updating…" : "Update"}
                          </button>
                        )}{" "}
                        <button
                          disabled={checking !== null}
                          aria-label={`Check ${a.label} for an update now`}
                          onClick={() => checkUpdates(a)}
                        >
                          {checking === a.id ? "Checking…" : "Check now"}
                        </button>
                      </div>
                    )}
                    <table className="copies">
                      <thead>
                        <tr>
                          <th>Tier</th>
                          <th>State</th>
                          <th>Path</th>
                          <th>Transfer</th>
                        </tr>
                      </thead>
                      <tbody>
                        {byLevel.map((t) => {
                          const c = a.copies.find((x) => x.tier === t.name);
                          const open = (jobs?.jobs ?? []).filter(
                            (j) =>
                              j.artifact_id === a.id &&
                              j.tier === t.name &&
                              (j.state === "proposed" || j.state === "queued" || j.state === "running" ||
                                j.state === "cancelling" || j.state === "failed"),
                          );
                          const waits = (jobs?.waiting ?? []).filter(
                            (w) => w.tier === t.name && (w.artifact === a.label || (!a.superseded && w.artifact === a.alias)),
                          );
                          return (
                            <tr key={t.id}>
                              <td>
                                <span className="muted">{t.level}</span> {t.name}{" "}
                                <span className="muted small">{t.role}</span>
                                {a.assigned_tier_id === t.id && <span className="badge">assigned</span>}
                              </td>
                              <td>
                                {c ? <span className={`copy copy-${c.state}`}>{c.state}</span> : <span className="muted">no copy</span>}
                              </td>
                              <td className="mono small path">
                                {c?.path ?? <span className="muted">—</span>}
                                {c?.filename_problem && <div className="warn-text">{c.filename_problem}</div>}
                                {c?.path_mismatch && <div className="warn-text">{PATH_MISMATCH}</div>}
                              </td>
                              <td className="small">
                                {open.map((j) => (
                                  <div key={j.id}>
                                    <span className={`op job-${j.state}`}>{j.state}</span> {j.op}
                                    {j.op === "copy" && j.source_tier && <span className="muted"> from {j.source_tier}</span>}
                                    {j.rule === REDOWNLOAD && <span className="muted"> from the source, in place of a copy</span>}
                                    {j.state === "running" && j.bytes_total > 0 && (
                                      <span> · {Math.floor((100 * j.bytes_done) / j.bytes_total)}%</span>
                                    )}
                                    {jobAgent(j)}
                                  </div>
                                ))}
                                {waits.map((w, i) => (
                                  <div key={`w${i}`}>
                                    <span className="op op-blocked">waiting</span> {w.op} · <span className="muted">{w.reason}</span>
                                  </div>
                                ))}
                                {open.length === 0 && waits.length === 0 && <span className="muted">—</span>}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                    <p className="muted small">
                      Approve, cancel or retry transfers in Transfers below.
                    </p>
                  </td>
                </tr>
              )}
              {openNote === a.id && (
                <tr className="note-row">
                  <td colSpan={COLS}>
                    <NoteEditor
                      artifact={a}
                      onClose={() => setOpenNote(null)}
                      onSaved={() => {
                        setOpenNote(null);
                        load();
                      }}
                    />
                  </td>
                </tr>
              )}
              </Fragment>
            ))}
          </tbody>
        </table>
      )}
      <p className="muted small">
        Assigning a tier moves the model there in the background once it is not in use. Assigned hotter,
        the colder copy stays; assigned colder, the hotter copy is removed after the new one verifies.
        Automatic models follow the automation rules in Settings. Move once copies an automatic model to a
        tier; moved colder, its hotter copies are removed after the new one verifies. The squares show one
        tier each, hottest first: green verified, amber outline transferring, amber partial, red missing, hollow no copy;
        the outlined one is the assigned tier. Click an alias or its squares for why it is in use, its
        protected mark, and each tier's state, path and transfers.
      </p>

      <FoundPanel tiers={tiers} onChange={load} />

      {openMoves.length > 0 && (
        <>
          <h3>Move requests</h3>
          <ul className="jobs">
            {openMoves.map((m) => (
              <li key={m.id}>
                <span className={`op ${MOVE_PHASE_CLASS[m.phase]}`}>
                  {MOVE_PHASE_LABEL[m.phase]}
                  {m.progress !== null && ` ${Math.round(m.progress * 100)}%`}
                </span>{" "}
                {m.assign ? "assign" : "move"} <span className="mono">{m.artifact}</span> to {m.tier} ·{" "}
                <span className="muted">
                  asked by {m.source}
                  {m.remove_hotter && " · removes hotter copies"}
                  {m.note && ` · ${m.note}`}
                  {m.reason && m.state === "approved" && ` · ${m.reason}`}
                </span>{" "}
                {m.state === "pending" && (
                  <button className="primary" onClick={() => jobAction(api.approveMove(m.id))}>Approve</button>
                )}
                <button onClick={() => jobAction(api.cancelMove(m.id))}>
                  {m.state === "pending" ? "Dismiss" : "Cancel"}
                </button>
              </li>
            ))}
          </ul>
        </>
      )}

      {jobs && (jobs.jobs.length > 0 || jobs.waiting.length > 0) && (
        <>
          <h3>Transfers</h3>
          {jobs.waiting.length > 0 && (
            <ul className="jobs">
              {jobs.waiting.map((w, i) => (
                <li key={i}>
                  <span className="op op-blocked">waiting</span> {w.op} <span className="mono">{w.artifact}</span>{" "}
                  {w.op === "copy" ? "to" : "from"} {w.tier} · <span className="muted">{w.reason}</span>
                </li>
              ))}
            </ul>
          )}
          {proposedIds.length > 0 && (
            <p>
              <label>
                <input
                  type="checkbox"
                  checked={pickedIds.length === proposedIds.length}
                  onChange={(e) => setPicked(e.target.checked ? new Set(proposedIds) : new Set())}
                />{" "}
                Select all proposed ({proposedIds.length})
              </label>{" "}
              <button className="primary" disabled={pickedIds.length === 0} onClick={() => bulkJobs(api.approveJob)}>
                Approve selected ({pickedIds.length})
              </button>
              <button disabled={pickedIds.length === 0} onClick={() => bulkJobs(api.cancelJob)}>
                Dismiss selected ({pickedIds.length})
              </button>
            </p>
          )}
          <ul className="jobs">
            {jobs.jobs.map((j) => (
              <li key={j.id}>
                {j.state === "proposed" && (
                  <input
                    type="checkbox"
                    aria-label={`Select ${j.op} ${j.artifact}`}
                    checked={picked.has(j.id)}
                    onChange={() => togglePick(j.id)}
                  />
                )}{" "}
                <span className={`op job-${j.state}`}>{j.state === "proposed" ? "proposed" : j.state}</span> {j.op}{" "}
                <span className="mono">{j.artifact}</span>{" "}
                {j.op === "copy"
                  ? j.source_tier ? `${j.source_tier} → ${j.tier}` : `to ${j.tier}`
                  : j.rule === REDOWNLOAD
                    ? `to ${j.tier} from the source, in place of a copy`
                    : j.op === "download" ? `to ${j.tier}` : j.op === "import" ? `on ${j.tier}` : `from ${j.tier}`} ·{" "}
                {gb(j.bytes_total)}
                {j.state === "running" && j.bytes_total > 0 && (
                  <span> · {Math.floor((100 * j.bytes_done) / j.bytes_total)}%</span>
                )}
                {jobAgent(j)}
                {j.state === "proposed" && (
                  <span className="muted"> · {j.rule === REDOWNLOAD ? j.reason : `${j.rule}: ${j.reason}`}</span>
                )}
                {j.detail && j.detail !== j.waits_for && <span className="muted"> · {j.detail}</span>}{" "}
                {j.state === "proposed" && (
                  <>
                    <button className="primary" onClick={() => jobAction(api.approveJob(j.id))}>Approve</button>
                    <button onClick={() => jobAction(api.cancelJob(j.id))}>Dismiss</button>
                  </>
                )}
                {cancellable(j) && (
                  <button onClick={() => jobAction(api.cancelJob(j.id))}>Cancel</button>
                )}
                {j.state === "failed" && j.op !== "import" && <button onClick={() => jobAction(api.retryJob(j.id))}>Retry</button>}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

// The detail row's update line (docs/model-browser.md, "Updates in the Library").
function UpdateText({ a, auto, jobs }: { a: Artifact; auto: boolean; jobs: Jobs | null }) {
  const u = a.update;
  if (!u) return <span className="muted">Not checked yet.</span>;
  const checked = u.checked_at ? ` Checked ${since(u.checked_at)}.` : "";
  const files = changedFiles(u.files);
  switch (u.state) {
    case "current":
      return <span className="muted">No update: the source has no newer commit with other files.{checked}</span>;
    case "error":
      return (
        <span className="muted">
          Not checked: {u.error ?? "the source did not answer"}. It is tried again at the next check.{checked}
        </span>
      );
    case "held":
      return (
        <span>
          Commit <span className="mono">{short(u.latest_revision)}</span> changes this variant, but it is held at{" "}
          <span className="mono">{short(a.revision)}</span>.{files} Untick Hold revision above to update it, or{" "}
          <a href={modelHref(a)}>add the commit as a new alias on the model page</a>.
          <span className="muted">{checked}</span>
        </span>
      );
    case "retired":
      return (
        <span>
          Commit <span className="mono">{short(u.latest_revision)}</span> changes this variant.{files} It is retired, so
          the update rule leaves it; Update downloads it to the archive tier.<span className="muted">{checked}</span>
        </span>
      );
    case "available": {
      const now = auto ? autoUpdate(a, jobs) : null;
      return (
        <span>
          Commit <span className="mono">{short(u.latest_revision)}</span> changes this variant.{files}{" "}
          {now
            ? `The update rule applies it automatically: ${now.label}. ${now.reason}.`
            : "Update downloads it, then the new revision replaces the older one on every other tier that holds it, each waiting while the model is in use."}
          <span className="muted">{checked}</span>
        </span>
      );
    }
  }
}

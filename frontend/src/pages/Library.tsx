// Library: every artifact and its copies per tier (phase 1 fills copies from NAS manifests).
import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  api,
  gb,
  heldRefusal,
  since,
  type Artifact,
  type HeldRefusal,
  type Jobs,
  type Mode,
  type Tier,
  type UpdateStatus,
} from "../api";
import ArtifactControls, { inUseShort, inUseText } from "../components/ArtifactControls";
import EngineSupport from "../components/EngineSupport";
import LibraryFilters from "../components/LibraryFilters";
import DraftLinks from "../components/DraftLinks";
import RevisionHistory from "../components/RevisionHistory";
import NoteEditor from "../components/NoteEditor";
import ProjectorChoice from "../components/ProjectorChoice";
import SetAutomatic from "../components/SetAutomatic";
import SpeechFiles from "../components/SpeechFiles";
import SplashDraft from "../components/SplashDraft";
import TagEditor from "../components/TagEditor";
import { modelHref } from "../components/RemoveModel";
import { partialArchive } from "../archiveCopy";
import { checkedMessage } from "../checkNow";
import { downloadAgainHref, modelCardHref } from "../modelLink";
import { apply, authorOf, byAuthor, visible as isListed, quickViews, emptyFilters, fromQuery, tagsInUse, toQuery, type Filters, type SortKey, type SortState } from "../libraryFilter";
import { MODEL_TYPE_HINT, knownTypeLabel } from "../modelType";
import { cannotSelect, models, selection } from "../setAutomatic";
import { otherVersionsText } from "../separateFiles";
import { appliesItself, asksFirstText, missingFiles, missingText, updateWarning } from "../updateText";
import FoundPanel from "./FoundPanel";

import { jobAgent, REDOWNLOAD, TransferPreview } from "./Transfers";
import { opText, transfersOf } from "../transfers";
import type { TransferFeed } from "../useTransfers";
import { missingCopies } from "../storageReplaced";

const SORTERS: Record<SortKey, (a: Artifact, b: Artifact) => number> = {
  alias: (a, b) => a.label.localeCompare(b.label),
  author: byAuthor,
  size: (a, b) => (a.total_bytes ?? -1) - (b.total_bytes ?? -1),
  last_used: (a, b) => (a.last_used ? Date.parse(a.last_used) : 0) - (b.last_used ? Date.parse(b.last_used) : 0),
  requests: (a, b) => a.requests_30d - b.requests_30d,
};

// A date of the model in the library; "—" when not known (an older service sends none).
const day = (iso: string | null | undefined) => (iso ? new Date(iso).toLocaleDateString() : "—");

const PATH_MISMATCH =
  "Recorded outside the tier's model folder; no job runs on it until the root is fixed or the record removed.";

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

// What the update rule is doing about an update it applies by itself (`appliesItself`): its job,
// a guard it waits on, or nothing yet (it is queued at the next worker pass).
function autoUpdate(a: Artifact, jobs: Jobs | null): { label: string; reason: string } {
  const job = (jobs?.jobs ?? []).find(
    (j) =>
      (j.rule === "update" || j.rule === "update-copy" || j.rule === "update-files") &&
      (j.artifact_id === a.id || j.artifact === a.alias) &&
      (j.state === "proposed" || j.state === "queued" || j.state === "running"),
  );
  if (job) return { label: job.state, reason: `${opText(job.op)} to ${job.tier}${job.detail ? `: ${job.detail}` : ""}` };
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

// A column header that sorts the list; the Sort models menu shows and sets the same sort.
function SortTh({ label, k, sort, onSort, className, children }: {
  label: string; k: SortKey; sort: SortState | null; onSort: (k: SortKey) => void; className?: string; children?: ReactNode;
}) {
  const on = sort?.key === k;
  return (
    <th className={className} aria-sort={on ? (sort.desc ? "descending" : "ascending") : "none"}>
      {children}
      <button className="link sort" onClick={() => onSort(k)}>
        {label}<span aria-hidden="true">{on ? (sort.desc ? " ↓" : " ↑") : ""}</span>
      </button>
    </th>
  );
}

// Selects every model listed that can be, or none; half ticked while only some are.
function SelectAll({ able, chosen, onPick }: { able: number[]; chosen: number; onPick: (ids: number[], on: boolean) => void }) {
  const box = useRef<HTMLInputElement>(null);
  const all = able.length > 0 && chosen === able.length;
  useEffect(() => {
    if (box.current) box.current.indeterminate = chosen > 0 && !all;
  });
  return (
    <input ref={box} type="checkbox" className="pick" checked={all} disabled={able.length === 0}
      aria-label="Select every listed model that is assigned to a tier"
      title={able.length === 0 ? "No listed model is assigned to a tier" : "Select every listed model that is assigned to a tier"}
      onChange={() => onPick(able, !all)} />
  );
}

export default function Library({ visible, feed, onAddress }: {
  visible: boolean; feed: TransferFeed; onAddress: (href: string) => void;
}) {
  const [rows, setRows] = useState<Artifact[] | null>(null);
  const [tiers, setTiers] = useState<Tier[]>([]);
  const [note, setNote] = useState<string | null>(null);

  // The note editor belongs to a single artifact.
  const [openNote, setOpenNote] = useState<number | null>(null);

  const { jobs } = feed;
  const [panel, setPanel] = useState<"model" | "transfers" | null>(() =>
    window.matchMedia("(min-width: 1000px)").matches ? "model" : null);
  const [selected, setSelected] = useState<number | null>(null);

  // The Transfers tab lists the highlighted model's transfers, or every model's after the
  // "N active" button, until a model is picked again.
  const [allTransfers, setAllTransfers] = useState(false);

  function showTab(tab: "model" | "transfers") {
    setAllTransfers(false);
    setPanel(tab);
  }

  // Picking a model keeps the Transfers tab open; the Model tab is where its details are.
  function inspect(id: number) {
    setSelected(id);
    showTab(panel === "transfers" ? "transfers" : "model");
  }

  // Updates: when the check last ran, the update rule's mode (null: unknown, an older service),
  // a Check now in progress, and an Update a held entry refused.
  const [updateStatus, setUpdateStatus] = useState<UpdateStatus | null>(null);
  const [updateMode, setUpdateMode] = useState<Mode | null>(null);
  const [checking, setChecking] = useState<number | "all" | null>(null);
  const [updating, setUpdating] = useState<number | null>(null);
  const [heldUpdate, setHeldUpdate] = useState<{ artifact: Artifact; refusal: HeldRefusal } | null>(null);

  // Column sort; null keeps the catalog's own order.
  // The filters and the sort live in the URL (`#library?format=gguf&sort=size`), so a view can
  // be shared and survives a reload.
  const [initial] = useState(() => fromQuery(location.hash.split("?")[1] ?? ""));
  const [sort, setSort] = useState<SortState | null>(initial.sort);
  const onSort = (k: SortKey) =>
    setSort(sort?.key === k ? { key: k, desc: !sort.desc } : { key: k, desc: k !== "alias" && k !== "author" });
  const sorted = rows && sort
    ? [...rows].sort((a, b) => (sort.desc ? -1 : 1) * SORTERS[sort.key](a, b))
    : rows;

  const [filters, setFilters] = useState<Filters>(initial.filters);
  // Removed models are hidden until "Show removed" is ticked; one still being removed is always
  // shown, so a model never looks gone while a copy of it is left.
  const [showRemoved, setShowRemoved] = useState(initial.showRemoved);
  useEffect(() => {
    if (!visible) return;
    const href = `#library${toQuery(filters, sort, showRemoved)}`;
    history.replaceState(null, "", href);
    onAddress(href);
  }, [filters, sort, showRemoved, visible, onAddress]);
  // The page's own address changes do not fire `hashchange` (replaceState), so one that does
  // is the user opening another Library address (a saved link, Back, a typed hash) while this
  // page is shown: take its filters and sort.
  useEffect(() => {
    const onHash = () => {
      if (!/^#library(\?|$)/.test(location.hash)) return;
      const next = fromQuery(location.hash.split("?")[1] ?? "");
      setFilters(next.filters);
      setSort(next.sort);
      setShowRemoved(next.showRemoved);
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  const filtering = JSON.stringify(filters) !== JSON.stringify(emptyFilters());
  const removedCount = (rows ?? []).filter((a) => a.removed === "removed").length;
  const listed = (sorted ?? []).filter((a) => isListed(a, showRemoved, filters));
  const shown = apply(sorted ?? [], filters, showRemoved);
  const current = shown.find((a) => a.id === selected) ?? shown[0];

  // Models selected to set to Automatic together. Only those listed now count: a filter that
  // hides one leaves it out, and the confirmation names each.
  const [picked, setPicked] = useState<ReadonlySet<number>>(new Set());
  const [confirming, setConfirming] = useState(false);
  const { chosen, hidden } = selection(rows ?? [], shown, picked);
  const pick = (ids: number[], on: boolean) =>
    setPicked((old) => new Set(on ? [...old, ...ids] : [...old].filter((id) => !ids.includes(id))));
  useEffect(() => {
    if (chosen.length === 0) setConfirming(false);
  }, [chosen.length]);

  const transfersFor = allTransfers ? undefined : current;
  const activeInTab = transfersFor ? transfersOf(feed.groups, transfersFor)[0].count : feed.active.count;

  const isSelected = (a: Artifact) => panel === "model" && current?.id === a.id;
  // The highlighted row: the model whose details or transfers the side panel shows.
  const isShown = (a: Artifact) =>
    panel === "transfers" ? transfersFor?.id === a.id : isSelected(a);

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

  const loadCatalog = () => {
    api.artifacts().then(setRows).catch((e) => setNote(String(e)));
    api.tiers().then(setTiers).catch(() => setTiers([]));
    api.updateStatus().then(setUpdateStatus).catch(() => setUpdateStatus(null));
    api
      .automation()
      .then((s) => setUpdateMode(s.settings.update ?? null))
      .catch(() => setUpdateMode(null));
  };
  function load() {
    loadCatalog();
    void feed.refresh();
  }
  const busy = feed.active.count > 0;
  useEffect(() => {
    if (!visible) return;
    loadCatalog();
    if (!busy) return;
    const timer = setInterval(loadCatalog, 3000);
    return () => clearInterval(timer);
  }, [busy, visible]);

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

  const filterByTag = (tag: string) => setFilters({ ...filters, tags: [tag] });

  function toggleNote(a: Artifact) {
    setSelected(a.id);
    showTab("model");
    setOpenNote(isSelected(a) && openNote === a.id ? null : a.id);
  }

  // Check now: every artifact (null) or one.
  async function checkUpdates(a: Artifact | null) {
    setNote(null);
    setChecking(a ? a.id : "all");
    try {
      setNote(checkedMessage(await api.checkUpdates(a ? a.id : undefined), a));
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
        missingFiles(a)
          ? `Adding the missing files to every copy of ${a.label}. Nothing else is transferred or replaced.`
          : `Updating ${a.label} to ${short(a.update?.latest_revision)}: downloading to ${out.job.tier}; the new revision then ` +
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
        <span className="badge" title={`The update check gave no result: ${u.error ?? "no reason given"}`}>
          not checked
        </span>
      );
    const missing = missingFiles(a);
    if (missing) {
      const now = appliesItself(a, updateMode) ? autoUpdate(a, jobs) : null;
      return (
        <span
          className={u.state === "retired" ? "badge" : "badge cap"}
          title={[missingText(missing), now ? `The update rule adds ${missing.length === 1 ? "it" : "them"}: ${now.label}. ${now.reason}.` : asksFirstText(a, updateMode), now ? "" : updateWarning(a)]
            .filter(Boolean).join(" ")}
        >
          files missing{now && ` · ${now.label}`}
        </span>
      );
    }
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
    if (u.state !== "available")
      return u.other_files?.length ? (
        <span className="badge" title={otherVersionsText(u.other_files, gb)}>
          other version
        </span>
      ) : null;
    if (appliesItself(a, updateMode)) {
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
      <span
        className="badge cap"
        title={[`Commit ${short(u.latest_revision)} changes this variant.${files}`, asksFirstText(a, updateMode), updateWarning(a)]
          .filter(Boolean).join(" ")}
      >
        update
      </span>
    );
  }
  const offersUpdate = (a: Artifact) =>
    checkable(a) &&
    (a.update?.state === "retired" || (a.update?.state === "available" && !appliesItself(a, updateMode)));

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

  function details(a: Artifact) {
    const card = modelCardHref(a);
    const noArchive = partialArchive(a, tiers);
    return (
      <div className="model-detail">
        <h2>{a.label}</h2>
        <div className="small muted">{a.repo} {a.revision && <code>@{a.revision.slice(0, 8)}</code>}</div>
        {card && (
          <a className="small" href={card} title="Read the model card in Discover, at this model's commit and variant">
            Model card
          </a>
        )}
        <div className="row">
          {a.archive && (
            <span
              className={`badge${a.archive.state === "archived" ? " lib" : a.archive.state === "waiting" ? " warn" : ""}`}
              title={a.archive.detail ?? (a.archive.state === "archived" ? "Its archive copy is verified" : "No verified archive copy yet")}
            >
              {a.archive.state}
            </span>
          )}
          {a.personal_use && <span className="badge warn" title="personal-use license">personal</span>}
        </div>
        {a.not_offered && (
          <p className="small warn-text">Not offered to the front door: {a.not_offered}.</p>
        )}
        {noArchive && <p className="small warn-text">{noArchive}</p>}
        {(a.choose_projector?.length ?? 0) > 1 && <ProjectorChoice key={`projector-${a.id}`} artifact={a} onChosen={load} />}
        {(a.format === "gguf" || a.format === "mlx") && a.role !== "draft" && !a.superseded && !a.removed && (
          <SplashDraft key={`draft-${a.id}`} artifact={a} onDone={load} />
        )}
        <DraftLinks key={`links-${a.id}`} artifact={a} onChanged={load} />
        <SpeechFiles key={`speech-${a.id}`} artifact={a} onChanged={load} />
        <RevisionHistory key={a.id} artifact={a} />
        <h3>Copies</h3>
        <div className="tier-cell">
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
        {missingCopies(a) && <p className="small warn-text">{missingCopies(a)?.text}</p>}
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
                    {t.name.toLowerCase() !== t.role && <span className="muted small">{t.role}</span>}
                    {a.assigned_tier_id === t.id && <span className="badge">assigned</span>}
                  </td>
                  <td>
                    {c ? <span className={`copy copy-${c.state}`}>{c.state}</span> : <span className="muted">no copy</span>}
                  </td>
                  <td className="mono small path">
                    {c?.state === "missing" ? <span className="muted">its files are gone: the storage was replaced</span> : c?.path}
                    {c?.filename_problem && <div className="warn-text">{c.filename_problem}</div>}
                    {c?.path_mismatch && <div className="warn-text">{PATH_MISMATCH}</div>}
                    {(c?.missing_files?.length ?? 0) > 0 && (
                      <div className="muted">Still to be added: {c?.missing_files?.join(", ")}</div>
                    )}
                    {(c?.extra_files?.length ?? 0) > 0 && (
                      <div className="muted">Still to be removed: {c?.extra_files?.join(", ")}</div>
                    )}
                  </td>
                  <td className="small">
                    {open.map((j) => (
                      <div key={j.id}>
                        <span className={`op job-${j.state}`}>{j.state}</span> {opText(j.op)}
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
                        <span className="op op-blocked">waiting</span> {opText(w.op)} · <span className="muted">{w.reason}</span>
                      </div>
                    ))}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        <a className="small" href="#transfers">Manage transfers →</a>
        <details className="small muted">
          <summary>How tier assignments work</summary>
          Assigning a tier moves the model there in the background once it is not in use. Assigned hotter,
          the colder copy stays; assigned colder, the hotter copy is removed after the new one verifies.
          Automatic models follow the automation rules in Settings. Move once copies an automatic model to a
          tier; moved colder, its hotter copies are removed after the new one verifies. The squares show one
          tier each, hottest first: green verified, amber outline transferring, amber partial, red missing, hollow no copy;
          the outlined one is the assigned tier.
        </details>
        <h3>Model details</h3>
        <dl className="row-facts">
          <div>
            <dt>Repository author</dt>
            <dd>{authorOf(a) ?? "—"}</dd>
          </div>
          <div className="phone-fact">
            <dt>Format</dt>
            <dd>
              {a.format}
              {a.quantization && <span className="muted"> · {a.quantization}</span>}
            </dd>
          </div>
          <div>
            <dt title={MODEL_TYPE_HINT}>Model type</dt>
            <dd>{knownTypeLabel(a.model_type) ?? "Unknown"}</dd>
          </div>
          <div className="phone-fact">
            <dt>Size</dt>
            <dd>{gb(a.total_bytes)}</dd>
          </div>
          <div>
            <dt>Added to library</dt>
            <dd title={a.added ? new Date(a.added).toLocaleString() : undefined}>{day(a.added)}</dd>
          </div>
          <div>
            <dt title="When the library moved this model to its current revision; not the date the source changed">
              Last updated
            </dt>
            <dd title={a.updated ? new Date(a.updated).toLocaleString() : undefined}>{day(a.updated)}</dd>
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
          <div><dt>Storage policy</dt><dd>{a.storage_policy}</dd></div>
        </dl>
        <EngineSupport key={`engines-${a.id}`} artifact={a}
          onSaved={(saved) => setRows((old) => old && old.map((x) => (x.id === saved.id ? saved : x)))} />
        <h3>Note</h3>
        {openNote === a.id ? (
          <NoteEditor
            artifact={a}
            onClose={() => setOpenNote(null)}
            onSaved={() => {
              setOpenNote(null);
              load();
            }}
          />
        ) : (
          <>
            {a.note && <p className="model-note">{a.note}</p>}
            {(!a.superseded || a.note) && (
              <button onClick={() => toggleNote(a)}>{a.note ? "Edit note" : "Add note"}</button>
            )}
          </>
        )}
        {(!a.superseded || a.tags.length > 0) && (
          <>
            <h3>Tags</h3>
            <TagEditor artifact={a} inUse={tagsInUse(rows ?? [])} onFilter={filterByTag}
              onSaved={(saved) => setRows((old) => old && old.map((x) => (x.id === saved.id ? saved : x)))} />
          </>
        )}
        {checkable(a) && (
          <div className="update-detail small">
            <strong>Update</strong> <UpdateText a={a} mode={updateMode} jobs={jobs} />{" "}
            {offersUpdate(a) && updateWarning(a) && <span className="warn-text">{updateWarning(a)}</span>}{" "}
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
        <ArtifactControls artifact={a} onChanged={load} />
      </div>
    );
  }

  return (
    <div className="page library-page">
      <div className="row toolbar">
        <h1>Library</h1>
        <span className="muted">{shown.length}</span>
        <span className="spacer" />
        {removedCount > 0 && (
          <label className="check small" title="Models removed from the library: alias, lock, note and tags are kept">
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
      <div className="view-tabs">
        {quickViews(rows ?? [], filters, showRemoved).map((view) => (
          <button key={view.label} aria-pressed={filters.flags.join() === view.filters.flags.join()}
            onClick={() => setFilters(view.filters)}>
            {view.label} <span>{view.count}</span>
          </button>
        ))}
      </div>
      <div className="row toolbar">
        {rows && rows.length > 0 && (
          <input
            type="search"
            className="library-filter"
            value={filters.text}
            placeholder="Filter by alias, repository, note or tag"
            aria-label="Filter models by alias, repository, note or tag"
            onChange={(e) => setFilters({ ...filters, text: e.target.value })}
          />
        )}
        <select aria-label="Sort models" value={sort?.key ?? ""}
          onChange={(e) => e.target.value ? onSort(e.target.value as SortKey) : setSort(null)}>
          <option value="">Catalog order</option>
          <option value="alias">Alias</option>
          <option value="author">Author</option>
          <option value="size">Size</option>
          <option value="last_used">Last used</option>
          <option value="requests">Requests (30 d)</option>
        </select>
        {sort && <button aria-label={sort.desc ? "Sort ascending" : "Sort descending"}
          onClick={() => onSort(sort.key)}>{sort.desc ? "↓" : "↑"}</button>}
        <button onClick={() => { setAllTransfers(true); setPanel("transfers"); }}>
          ⇄ {feed.active.count} active
        </button>
      </div>
      {rows && rows.length > 0 && <LibraryFilters rows={rows} tiers={tiers} filters={filters} onChange={setFilters}
        onTagsChanged={loadCatalog} />}
      {note && <div className="note" role="status">{note}</div>}
      {heldUpdate && (
        <div className="note" role="status">
          <span className="mono">{heldUpdate.refusal.alias}</span> is held at{" "}
          <span className="mono">{short(heldUpdate.refusal.revision)}</span>: it is not updated to{" "}
          <span className="mono">{short(heldUpdate.refusal.requested)}</span>. Untick Hold revision in its inspector to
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
          <button className="link" onClick={() => setFilters(emptyFilters())}>Clear filters</button>
        </p>
      )}
      {rows && rows.length > 0 && listed.length === 0 && !filtering && (
        <p className="muted">No models are visible. Try Show superseded in Filters or Show removed.</p>
      )}
      {(chosen.length > 0 || hidden > 0) && (
        <div className="row toolbar selection">
          <span role="status">
            {models(chosen.length)} selected
            {hidden > 0 && <span className="muted"> · {hidden} more hidden by the filters and left out</span>}
          </span>
          {chosen.length > 0 && !confirming && (
            <button className="primary" onClick={() => setConfirming(true)}>Set to Automatic…</button>
          )}
          <button onClick={() => { setPicked(new Set()); setConfirming(false); }}>Clear selection</button>
        </div>
      )}
      {confirming && chosen.length > 0 && (
        <SetAutomatic
          chosen={chosen}
          onCancel={() => setConfirming(false)}
          onDone={(labels) => {
            setConfirming(false);
            pick(chosen.map((a) => a.id), false);
            setNote(`Set ${models(labels.length)} to Automatic: ${labels.join(", ")}. Transfers lists what follows.`);
            load();
          }}
        />
      )}
      <div className="library-workspace">
        <div className="catalog-scroll">
          {rows && shown.length > 0 && (
            <table className="library library-models">
              <thead>
                <tr>
                  <SortTh label="Alias / Repository" k="alias" sort={sort} onSort={onSort}>
                    <SelectAll able={shown.filter((a) => cannotSelect(a) === null).map((a) => a.id)}
                      chosen={chosen.length} onPick={pick} />
                  </SortTh>
                  <SortTh label="Author" k="author" sort={sort} onSort={onSort} />
                  <th>Format</th>
                  <SortTh label="Size" k="size" sort={sort} onSort={onSort} className="num" />
                  <th>State</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((a) => (
                  <tr key={a.id} className={a.removed === "removed" ? "removed" : a.superseded ? "superseded" : ""}
                    data-selected={isShown(a)}
                    onClick={(e) => {
                      if (!(e.target as Element).closest("button, a, input")) inspect(a.id);
                    }}>
                    <td>
                      <input
                        type="checkbox"
                        className="pick"
                        aria-label={`Select ${a.label}${cannotSelect(a) ? ` (not possible: ${cannotSelect(a)})` : ""}`}
                        title={cannotSelect(a) ? `Cannot be selected: ${cannotSelect(a)}` : "Select, to set several models to Automatic"}
                        disabled={cannotSelect(a) !== null}
                        checked={picked.has(a.id) && cannotSelect(a) === null}
                        onChange={(e) => pick([a.id], e.target.checked)}
                      />
                      <button className="link alias-toggle" aria-expanded={isSelected(a)}
                        onClick={() => inspect(a.id)}>{a.label}</button>
                      {(a.note || !a.superseded) && (
                        <button
                          className={`link note-toggle${a.note ? " has-note" : ""}`}
                          aria-expanded={isSelected(a) && openNote === a.id}
                          aria-label={`${a.note ? "Note" : "Add a note"} for ${a.label}`}
                          title={a.note ?? "Write a note about this model"}
                          onClick={() => toggleNote(a)}
                        >
                          {a.note ? "● note" : "+ note"}
                        </button>
                      )}
                      <div className="repo muted small" title={a.repo}>{a.repo}</div>
                      {a.tags.length > 0 && (
                        <div className="tags">
                          {a.tags.map((t) => (
                            <button key={t} className="tag" title={`Show the models tagged ${t}`}
                              onClick={() => filterByTag(t)}>{t}</button>
                          ))}
                        </div>
                      )}
                      {a.removed === "removed" && !isSelected(a) &&
                        !a.superseded && !a.repo.startsWith("local/") && (
                        <a
                          className="small download-again"
                          href={downloadAgainHref(a)}
                          title="Open the model page at this model's commit and variant to download it again under this alias"
                        >
                          Download again
                        </a>
                      )}
                    </td>
                    <td>{authorOf(a) ?? "—"}</td>
                    <td>{a.format}<div className="muted small">{a.quantization}</div></td>
                    <td className="num">{gb(a.total_bytes)}</td>
                    <td>
                      {knownTypeLabel(a.model_type) && (
                        <span className="badge type" title={MODEL_TYPE_HINT}>{knownTypeLabel(a.model_type)}</span>
                      )}
                      {a.role === "draft" && (
                        <span className="badge" title="Served only with a model it is linked to">draft</span>
                      )}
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
                              : "Removed from the library; alias, lock, note and tags are kept"
                          }
                        >
                          {a.removed}
                        </span>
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
                      {a.in_use.length > 0 && (
                        <span className="badge use" title={`In use: ${a.in_use.map(inUseText).join("; ")}`}>
                          in use · {inUseShort(a.in_use)}
                        </span>
                      )}
                      {missingCopies(a) && (
                        <span className="badge warn" title={missingCopies(a)?.text}>{missingCopies(a)?.label}</span>
                      )}
                      {a.copies.some((c) => c.filename_problem) && (
                        <span className="badge warn" title="See copy details for the affected paths">incompatible filename</span>
                      )}
                      {a.copies.some((c) => c.path_mismatch) && (
                        <span className="badge warn" title={PATH_MISMATCH}>path outside tier</span>
                      )}
                      {byLevel.length > 0 && !a.removed && (
                        <button
                          className="copy-strip"
                          aria-expanded={isSelected(a)}
                          aria-label={`Copies of ${a.label}: ${copySummary(a)}`}
                          title={copySummary(a)}
                          onClick={() => { setSelected(a.id); showTab("model"); }}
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
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <FoundPanel tiers={tiers} onChange={load} />
        </div>
        {panel && (
          <aside className="inspector library" aria-label="Inspector">
            <div className="view-tabs">
              <button aria-pressed={panel === "model"} onClick={() => showTab("model")}>Model</button>
              <button aria-pressed={panel === "transfers"} onClick={() => setPanel("transfers")}>
                Transfers <span>{activeInTab}</span>
              </button>
              <button aria-label="Close inspector" onClick={() => setPanel(null)}>×</button>
            </div>
            {/* Keep unsaved notes and scroll position when checking progress. */}
            <div className="inspector-scroll" key={current?.id} hidden={panel !== "model"}>
              {current ? details(current) : <p>Select a model to see its details.</p>}
            </div>
            {panel === "transfers" && (
              <div className="inspector-scroll"><TransferPreview feed={feed} artifact={transfersFor} /></div>
            )}
          </aside>
        )}
      </div>
    </div>
  );
}

// The detail row's update line (docs/model-browser.md, "Updates in the Library").
function UpdateText(props: { a: Artifact; mode: Mode | null; jobs: Jobs | null }) {
  const others = otherVersionsText(props.a.update?.other_files, gb);
  return (
    <>
      <UpdateResult {...props} />
      {others && <> {others}</>}
    </>
  );
}

function UpdateResult({ a, mode, jobs }: { a: Artifact; mode: Mode | null; jobs: Jobs | null }) {
  const u = a.update;
  if (!u) return <span className="muted">Not checked yet.</span>;
  const checked = u.checked_at ? ` Checked ${since(u.checked_at)}.` : "";
  const files = changedFiles(u.files);
  const missing = missingFiles(a);
  if (missing) {
    const now = appliesItself(a, mode) ? autoUpdate(a, jobs) : null;
    return (
      <span>
        {missingText(missing)}{" "}
        {now
          ? `The update rule adds what is missing: ${now.label}. ${now.reason}.`
          : `${asksFirstText(a, mode)} Update adds what is missing to every copy.`}{" "}
        The commit and the other files stay.<span className="muted">{checked}</span>
      </span>
    );
  }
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
      const now = appliesItself(a, mode) ? autoUpdate(a, jobs) : null;
      return (
        <span>
          Commit <span className="mono">{short(u.latest_revision)}</span> changes this variant.{files}{" "}
          {now
            ? `The update rule applies it automatically: ${now.label}. ${now.reason}.`
            : `${asksFirstText(a, mode)} Update downloads it, then the new revision replaces the older one on every other tier that holds it, each waiting while the model is in use.`}
          <span className="muted">{checked}</span>
        </span>
      );
    }
  }
}

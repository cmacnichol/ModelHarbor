// Library: every artifact and its copies per tier (phase 1 fills copies from NAS manifests).
import { Fragment, useEffect, useState } from "react";
import { api, gb, since, NOTE_MAX, type Artifact, type Job, type Jobs, type Move, type Tier } from "../api";
import FoundPanel from "./FoundPanel";

// Alias, Repository, Format, Size, Tier, Last used, Requests, Depends on: what an expanded row spans.
const COLS = 8;

type SortKey = "alias" | "size" | "last_used" | "requests";
const SORTERS: Record<SortKey, (a: Artifact, b: Artifact) => number> = {
  alias: (a, b) => a.label.localeCompare(b.label),
  size: (a, b) => (a.total_bytes ?? -1) - (b.total_bytes ?? -1),
  last_used: (a, b) => (a.last_used ? Date.parse(a.last_used) : 0) - (b.last_used ? Date.parse(b.last_used) : 0),
  requests: (a, b) => a.requests_30d - b.requests_30d,
};

const PATH_MISMATCH =
  "Recorded outside the tier root; no job runs on it until the tier root is fixed or the record removed.";

// Who runs a job, or why a queued one has nobody yet.
function jobAgent(j: Job) {
  if (j.agent) return <span className="muted"> · by {j.agent === "local" ? "the local agent" : j.agent}</span>;
  if (j.state === "queued" && j.waits_for) return <span className="muted"> · {j.waits_for}</span>;
  if (j.state === "queued" && !j.has_agent) return <span className="muted"> · no agent on that tier yet</span>;
  return null;
}

const cancellable = (j: Job) =>
  j.state === "queued" ||
  (j.state === "running" && j.op !== "remove") ||
  (j.op === "download" && j.state === "failed");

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

  // The note editor: which artifact's row is open, and the text as typed so far.
  const [openNote, setOpenNote] = useState<number | null>(null);
  const [draft, setDraft] = useState("");
  const [noteError, setNoteError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const [jobs, setJobs] = useState<Jobs | null>(null);
  const [moves, setMoves] = useState<Move[]>([]);

  // Which artifact's per-tier copies row is open.
  const [openCopies, setOpenCopies] = useState<number | null>(null);

  // Column sort; null keeps the catalog's own order.
  const [sort, setSort] = useState<{ key: SortKey; desc: boolean } | null>(null);
  const onSort = (k: SortKey) =>
    setSort(sort?.key === k ? { key: k, desc: !sort.desc } : { key: k, desc: k !== "alias" });
  const sorted = rows && sort
    ? [...rows].sort((a, b) => (sort.desc ? -1 : 1) * SORTERS[sort.key](a, b))
    : rows;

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
    setNoteError(null);
    if (openNote === a.id) {
      setOpenNote(null);
      return;
    }
    setOpenNote(a.id);
    setDraft(a.note ?? "");
  }

  async function saveNote(a: Artifact, text: string | null) {
    setSaving(true);
    setNoteError(null);
    try {
      await api.setNote(a.id, text);
      setOpenNote(null);
      load();
    } catch (e) {
      setNoteError(e instanceof Error ? e.message : String(e));
    }
    setSaving(false);
  }

  async function jobAction(run: Promise<unknown>) {
    try {
      await run;
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    }
    load();
  }

  async function importRegistry() {
    setNote("Importing…");
    try {
      const r = await api.importRegistry();
      setNote(
        `Created ${r.created.length}, updated ${r.updated.length}` +
          (r.unlocked.length ? `; not locked yet: ${r.unlocked.join(", ")}` : "") +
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
        <button onClick={importRegistry}>Import registry</button>
      </div>
      {note && <div className="note">{note}</div>}
      {rows && rows.length === 0 && (
        <p className="muted">The catalog is empty. Import the provisioning repo's registry and lock, or scan a tier below for models that are already there.</p>
      )}
      {rows && rows.length > 0 && (
        <table className="library">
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
            {(sorted ?? []).map((a) => (
              <Fragment key={a.label}>
              <tr className={a.superseded ? "superseded" : ""}>
                <td className="mono">
                  {a.label}
                  {a.superseded && (
                    <span className="badge" title={`superseded by ${a.superseded_by ?? "a newer revision"}`}>
                      superseded
                    </span>
                  )}
                  {a.protected && (
                    <span className="badge lib" title="Cannot be downloaded again: it will not be removed from the library while this is set">
                      protected
                    </span>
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
                  {a.loaded_on.length > 0 && (
                    <span className="badge lib" title={`Loaded on ${a.loaded_on.join(", ")}`}>
                      loaded · {a.loaded_on.join(", ")}
                    </span>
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
                    {a.superseded ? null : a.follows.length > 0 ? (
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
                </td>
                <td className="small" title={a.last_used ?? undefined}>{since(a.last_used)}</td>
                <td className="num">{a.requests_30d}</td>
                <td className="small">{a.dependencies.join(", ") || "—"}</td>
              </tr>
              {openCopies === a.id && (
                <tr className="copies-row">
                  <td colSpan={COLS}>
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
                                {c?.path_mismatch && <div className="warn-text">{PATH_MISMATCH}</div>}
                              </td>
                              <td className="small">
                                {open.map((j) => (
                                  <div key={j.id}>
                                    <span className={`op job-${j.state}`}>{j.state}</span> {j.op}
                                    {j.op === "copy" && j.source_tier && <span className="muted"> from {j.source_tier}</span>}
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
                    {a.superseded ? (
                      <>
                        <p className="note-text">{a.note}</p>
                        <p className="muted small">
                          The note of a superseded revision is read-only.{" "}
                          <button className="link" onClick={() => setOpenNote(null)}>Close</button>
                        </p>
                      </>
                    ) : (
                      <>
                        <textarea
                          value={draft}
                          rows={4}
                          autoFocus
                          aria-label={`Note for ${a.label}`}
                          placeholder="Your own note about this model. Plain text; only you write it."
                          onChange={(e) => setDraft(e.target.value)}
                        />
                        <div className="row note-actions">
                          <button
                            className="primary"
                            disabled={saving || draft.trim().length > NOTE_MAX || draft.trim() === (a.note ?? "")}
                            onClick={() => saveNote(a, draft)}
                          >
                            Save
                          </button>
                          {a.note && (
                            <button disabled={saving} onClick={() => saveNote(a, null)}>Clear note</button>
                          )}
                          <button disabled={saving} onClick={() => setOpenNote(null)}>Cancel</button>
                          <span className={`small ${draft.trim().length > NOTE_MAX ? "error-text" : "muted"}`}>
                            {draft.trim().length} / {NOTE_MAX}
                          </span>
                          {noteError && <span className="small error-text">{noteError}</span>}
                        </div>
                      </>
                    )}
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
        the outlined one is the assigned tier. Click them for each tier's state, path and transfers.
      </p>

      <FoundPanel tiers={tiers} onChange={load} />

      {openMoves.length > 0 && (
        <>
          <h3>Move requests</h3>
          <ul className="jobs">
            {openMoves.map((m) => (
              <li key={m.id}>
                <span className={`op ${m.state === "pending" ? "job-proposed" : "job-queued"}`}>
                  {m.state === "pending" ? "needs approval" : "in progress"}
                </span>{" "}
                {m.assign ? "assign" : "move"} <span className="mono">{m.artifact}</span> to {m.tier} ·{" "}
                <span className="muted">
                  asked by {m.source}
                  {m.remove_hotter && " · removes hotter copies"}
                  {m.note && ` · ${m.note}`}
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
          <ul className="jobs">
            {jobs.jobs.map((j) => (
              <li key={j.id}>
                <span className={`op job-${j.state}`}>{j.state === "proposed" ? "proposed" : j.state}</span> {j.op}{" "}
                <span className="mono">{j.artifact}</span>{" "}
                {j.op === "copy" ? `${j.source_tier} → ${j.tier}` : j.op === "download" ? `to ${j.tier}` : j.op === "import" ? `on ${j.tier}` : `from ${j.tier}`} ·{" "}
                {gb(j.bytes_total)}
                {j.state === "running" && j.bytes_total > 0 && (
                  <span> · {Math.floor((100 * j.bytes_done) / j.bytes_total)}%</span>
                )}
                {jobAgent(j)}
                {j.state === "proposed" && <span className="muted"> · {j.rule}: {j.reason}</span>}
                {j.detail && <span className="muted"> · {j.detail}</span>}{" "}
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

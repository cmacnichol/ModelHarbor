import { useState } from "react";
import { api, gb, type Job, type MovePhase } from "../api";
import TransferStats from "../components/TransferStats";
import { opText, transfersOf, transferTimes, retryText } from "../transfers";
import type { TransferFeed } from "../useTransfers";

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

// Who runs a job, or why a queued one has nobody yet.
export function jobAgent(j: Job) {
  if (j.agent) return <span className="muted"> · by {j.agent === "local" ? "the local agent" : j.agent}</span>;
  if (j.state === "queued" && j.waits_for) return <span className="muted"> · {j.waits_for}</span>;
  if (j.state === "queued" && !j.has_agent) return <span className="muted"> · no agent on that tier yet</span>;
  return null;
}

// A download from the source in place of a copy no agent can make (rule redownload,
// docs/tiering.md "Copy routing"): only ever proposed; the user's approval is the only one.
export const REDOWNLOAD = "redownload";

// A removal that Remove model or the choice of a projector started is not cancelled. A failed
// download or import is cancelled to dismiss it (an import is not retried).
const cancellable = (j: Job) =>
  j.rule !== "remove-model" && j.rule !== "projector" &&
  (j.state === "queued" ||
  (j.state === "running" && j.op !== "remove") ||
  ((j.op === "download" || j.op === "import") && j.state === "failed"));

// The Library's side panel: one model's transfers, or every model's without `artifact`.
export function TransferPreview({ feed, artifact }: {
  feed: TransferFeed;
  artifact?: { id: number; label: string };
}) {
  const groups = artifact ? transfersOf(feed.groups, artifact) : feed.groups;
  return (
    <>
      <a href="#transfers">Open Transfers →</a>
      {feed.error && <p role="alert">{feed.error}</p>}
      {groups.filter((g) => g.count > 0).map((group) => (
        <section key={group.label}>
          <h2>{group.label} · {group.count}</h2>
          <ul className="jobs">
            {group.moves.map((m) => (
              <li key={m.id}><strong>{m.artifact}</strong> → {m.tier ?? "automatic placement"} · {MOVE_PHASE_LABEL[m.phase]}</li>
            ))}
            {group.waiting.map((w, i) => <li key={i}>{w.artifact} · {w.reason}</li>)}
            {group.jobs.map((j) => (
              <li key={j.id}>
                <strong>{j.artifact}</strong>
                <div className="small muted">{opText(j.op)} · {j.tier} · {j.state}</div>
                <Progress job={j} />
              </li>
            ))}
          </ul>
        </section>
      ))}
      {feed.jobs && !groups.some((g) => g.count) && (
        <p>{artifact ? `No transfers for ${artifact.label}.` : "No transfers."}</p>
      )}
    </>
  );
}

function Progress({ job }: { job: Job }) {
  if (job.state !== "running" || !job.bytes_total) return null;
  return (
    <div className="row small">
      <progress aria-label={job.artifact} value={job.bytes_done} max={job.bytes_total} />
      {Math.floor(100 * job.bytes_done / job.bytes_total)}% · {gb(job.bytes_done)} of {gb(job.bytes_total)}
    </div>
  );
}

export default function Transfers({ feed, libraryHref }: { feed: TransferFeed; libraryHref: string }) {
  const { groups, refresh: load } = feed;
  const [note, setNote] = useState("");
  const [view, setView] = useState("All");
  const visible = groups.filter((g) => view === "All" || g.label === view);
  const total = groups.reduce((n, g) => n + g.count, 0);
  async function jobAction(run: Promise<unknown>) {
    try {
      await run;
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    }
    load();
  }

  const [picked, setPicked] = useState<Set<number>>(new Set());
  const proposedIds = feed.approvals.jobs.map((j) => j.id);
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

  return (
    <div className="page transfer-page">
      <div className="row toolbar">
        <h1>Transfers</h1>
        <a href={libraryHref}>← Back to Library</a>
      </div>
      <div className="view-tabs">
        {[{ label: "All", count: total }, ...groups].map(({ label, count }) => (
          <button key={label} aria-pressed={view === label} onClick={() => setView(label)}>
            {label} <span>{count}</span>
          </button>
        ))}
      </div>
      {feed.error && <p role="alert">{feed.error}</p>}
      {note && <p role="status" className="note">{note}</p>}
      {!feed.jobs && !feed.error && <p>Loading transfers…</p>}
      {feed.jobs && !visible.some((g) => g.count) && <p>No transfers in this view.</p>}
      {visible.filter((g) => g.count).map((group) => (
        <section key={group.label}>
          <h2>{group.label} · {group.count}</h2>
          {group.moves.length > 0 && (
            <>
              <h3>Move requests</h3>
              <ul className="jobs">
                {group.moves.map((m) => (
                  <li key={m.id}>
                    <span className={`op ${MOVE_PHASE_CLASS[m.phase]}`}>
                      {MOVE_PHASE_LABEL[m.phase]}
                      {m.progress !== null && ` ${Math.round(m.progress * 100)}%`}
                    </span>{" "}
                    {m.automatic ? "set" : m.assign ? "assign" : "move"} <span className="mono">{m.artifact}</span> to{" "}
                    {m.tier ?? "automatic placement"} ·{" "}
                    <span className="muted">
                      asked by {m.source}
                      {m.remove_hotter && " · removes hotter copies"}
                      {m.automatic && m.state === "pending" && " · rules may then move or remove its copies"}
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
          {group.waiting.length > 0 && (
            <ul className="jobs">
              {group.waiting.map((w, i) => (
                <li key={i}>
                  <span className="op op-blocked">waiting</span> {opText(w.op)} <span className="mono">{w.artifact}</span>{" "}
                  {w.op === "copy" ? "to" : "from"} {w.tier} · <span className="muted">{w.reason}</span>
                </li>
              ))}
            </ul>
          )}
          {group === feed.approvals && proposedIds.length > 0 && (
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
            {group.jobs.map((j) => (
              <li key={j.id} className="transfer-entry">
                <div>
                  {j.state === "proposed" && (
                    <input
                      type="checkbox"
                      aria-label={`Select ${j.op} ${j.artifact}`}
                      checked={picked.has(j.id)}
                      onChange={() => togglePick(j.id)}
                    />
                  )}{" "}
                  <strong>{j.artifact}</strong>
                  <div className="small muted">{opText(j.op)}{jobAgent(j)}</div>
                </div>
                <div>
                  {j.op === "copy"
                    ? j.source_tier ? `${j.source_tier} → ${j.tier}` : `to ${j.tier}`
                    : j.rule === REDOWNLOAD
                      ? `to ${j.tier} from the source, in place of a copy`
                      : j.op === "download" ? `to ${j.tier}` : j.op === "import" ? `on ${j.tier}` : `from ${j.tier}`}
                  <div className="muted small">{gb(j.bytes_total)}</div>
                </div>
                <div>
                  <span className={`op job-${j.state}`}>{j.state}</span>
                  <Progress job={j} />
                  {transferTimes(j).map(({ label, value, text }) => (
                    <div key={label} className="small muted">
                      {label} <time dateTime={value}>{text}</time>
                    </div>
                  ))}
                  {retryText(j) && <div className="small">{retryText(j)}</div>}
                  {j.state === "proposed" && (
                    <div className="muted small">{j.rule === REDOWNLOAD ? j.reason : `${j.rule}: ${j.reason}`}</div>
                  )}
                  {j.detail && j.detail !== j.waits_for && <div className="muted small">{j.detail}</div>}
                </div>
                <div className="row">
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
                  {j.retry_at && <button onClick={() => jobAction(api.retryJob(j.id))}>Retry now</button>}
                </div>
              </li>
            ))}
          </ul>
        </section>
      ))}
      <TransferStats
        ended={(feed.jobs?.jobs ?? []).filter((j) => j.finished).map((j) => `${j.id}:${j.finished}`).join()}
      />
      <p className="muted small">
        Showing every open or failed job, the latest 30 finished ones, every open move request and current waits.
      </p>
    </div>
  );
}

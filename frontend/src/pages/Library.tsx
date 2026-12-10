// Library: every artifact and its copies per tier (phase 1 fills copies from NAS manifests).
import { useEffect, useState } from "react";
import { api, gb, type Artifact, type Jobs, type Tier } from "../api";

export default function Library() {
  const [rows, setRows] = useState<Artifact[] | null>(null);
  const [tiers, setTiers] = useState<Tier[]>([]);
  const [note, setNote] = useState<string | null>(null);

  const [jobs, setJobs] = useState<Jobs | null>(null);

  const load = () => {
    api.artifacts().then(setRows).catch((e) => setNote(String(e)));
    api.tiers().then(setTiers).catch(() => setTiers([]));
    api.jobs().then(setJobs).catch(() => setJobs(null));
  };
  useEffect(load, []);

  // While transfers are open, refresh so copy states and progress stay current.
  const busy = !!jobs?.jobs.some((j) => j.state === "queued" || j.state === "running");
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
        <p className="muted">The catalog is empty. Import the provisioning repo's registry and lock to start.</p>
      )}
      {rows && rows.length > 0 && (
        <table className="library">
          <thead>
            <tr>
              <th>Alias</th>
              <th>Repository</th>
              <th>Format</th>
              <th className="num">Size</th>
              <th title="Assign a tier and the model is moved there in the background when it is not in use">
                Assigned tier
              </th>
              {tiers.map((t) => (
                <th key={t.name}>{t.name}</th>
              ))}
              <th>Depends on</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((a) => (
              <tr key={a.label} className={a.superseded ? "superseded" : ""}>
                <td className="mono">
                  {a.label}
                  {a.superseded && (
                    <span className="badge" title={`superseded by ${a.superseded_by ?? "a newer revision"}`}>
                      superseded
                    </span>
                  )}
                  {a.protected && <span className="badge lib" title="keeps an archive copy">protected</span>}
                  {a.personal_use && <span className="badge warn" title="personal-use license">personal</span>}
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
                  {a.superseded ? (
                    <span className="muted">—</span>
                  ) : (
                    <select
                      className="assign"
                      value={a.assigned_tier_id ?? ""}
                      aria-label={`Assigned tier for ${a.label}`}
                      onChange={(e) => assign(a, e.target.value)}
                    >
                      <option value="">Automatic</option>
                      {tiers.map((t) => (
                        <option key={t.id} value={t.id}>
                          {t.name}
                        </option>
                      ))}
                    </select>
                  )}
                </td>
                {tiers.map((t) => {
                  const c = a.copies.find((x) => x.tier === t.name);
                  return (
                    <td key={t.name}>
                      {c ? <span className={`copy copy-${c.state}`}>{c.state}</span> : <span className="muted">—</span>}
                    </td>
                  );
                })}
                <td className="small">{a.dependencies.join(", ") || "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="muted small">
        Assigning a tier moves the model there in the background once it is not in use. Assigned hotter,
        the colder copy stays; assigned colder, the hotter copy is removed after the new one verifies.
        Automatic models are promoted on demand and demoted when idle.
      </p>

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
                <span className={`op job-${j.state}`}>{j.state}</span> {j.op}{" "}
                <span className="mono">{j.artifact}</span>{" "}
                {j.op === "copy" ? `${j.source_tier} → ${j.tier}` : j.op === "download" ? `to ${j.tier}` : `from ${j.tier}`} ·{" "}
                {gb(j.bytes_total)}
                {j.state === "running" && j.bytes_total > 0 && (
                  <span> · {Math.round((100 * j.bytes_done) / j.bytes_total)}%</span>
                )}
                {j.state === "queued" && !j.has_agent && (
                  <span className="muted"> · no agent on that host yet</span>
                )}
                {j.detail && <span className="muted"> · {j.detail}</span>}{" "}
                {(j.state === "queued" || (j.op === "download" && (j.state === "running" || j.state === "failed"))) && (
                  <button onClick={() => jobAction(api.cancelJob(j.id))}>Cancel</button>
                )}
                {j.state === "failed" && <button onClick={() => jobAction(api.retryJob(j.id))}>Retry</button>}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

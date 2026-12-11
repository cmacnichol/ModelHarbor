// Found on disk: model files a scan found on a tier that no copy record covers. Importing
// one adds it to the registry; an agent hashes the files where they are and then moves them
// into the library folder layout on the same tier.
import { useEffect, useState } from "react";
import { api, gb, type FoundModel, type ImportRequest, type Scan, type Tier } from "../api";

const CONFIDENCE: Record<string, string> = {
  likely: "names and sizes agree",
  repository: "repository only",
  none: "no match",
};

const OPEN_KEY = "modelharbor.foundPanel.open";

export default function FoundPanel({ tiers, onChange }: { tiers: Tier[]; onChange: () => void }) {
  const [found, setFound] = useState<FoundModel[]>([]);
  const [scans, setScans] = useState<Scan[]>([]);
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [editing, setEditing] = useState<number | null>(null);
  const [repo, setRepo] = useState("");
  const [variant, setVariant] = useState("");
  const [alias, setAlias] = useState("");
  // Choices for the artifact an import adds: one found model's, and the selected rows'.
  const [assignment, setAssignment] = useState("automatic");
  const [personal, setPersonal] = useState(false);
  const [protect, setProtect] = useState(false);
  const [bulkAssignment, setBulkAssignment] = useState("default");
  const [bulkPersonal, setBulkPersonal] = useState(false);
  const [bulkProtect, setBulkProtect] = useState(false);
  const [showIgnored, setShowIgnored] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [scanTier, setScanTier] = useState<number | "all" | null>(null);
  // Closed unless the user left it open last time.
  const [open, setOpen] = useState(() => localStorage.getItem(OPEN_KEY) === "1");

  const load = () => {
    api.found().then(setFound).catch(() => setFound([]));
    api.scans().then(setScans).catch(() => setScans([]));
  };
  useEffect(load, []);

  // The newest scan of each tier; older ones are history.
  const latest = new Map<number, Scan>();
  for (const s of scans) if (!latest.has(s.tier_id)) latest.set(s.tier_id, s);
  const busy =
    [...latest.values()].some((s) => s.state === "queued" || s.state === "running") ||
    found.some((f) => f.state === "importing" || (f.state === "new" && f.match === null));
  useEffect(() => {
    if (!busy) return;
    const timer = setInterval(() => {
      load();
      onChange();
    }, 3000);
    return () => clearInterval(timer);
  }, [busy]);

  async function run(action: Promise<unknown>) {
    setNote(null);
    try {
      const out = await action;
      const warning = (out as { warning?: string | null } | undefined)?.warning;
      if (warning) setNote(warning);
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    }
    load();
    onChange();
  }

  async function importPicked() {
    setNote(null);
    try {
      const out = await api.importFoundMany([...picked], {
        ...(bulkAssignment === "default" ? {} : { assignment: toAssignment(bulkAssignment) }),
        ...(bulkPersonal ? { personal_use: true } : {}),
        ...(bulkProtect ? { protected: true } : {}),
      });
      const failed = out.filter((i) => !i.ok);
      setNote(
        `Importing ${out.length - failed.length}` +
          (failed.length ? `; not imported: ${failed.map((i) => i.error).join("; ")}` : ""),
      );
      setPicked(new Set());
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    }
    load();
    onChange();
  }

  function edit(f: FoundModel) {
    setEditing(editing === f.id ? null : f.id);
    setRepo(f.match?.repo ?? f.repo ?? "");
    setVariant(f.match?.variant ?? f.key);
    setAlias("");
    // What an import does when nothing is chosen: automatic, or the archive tier it is on.
    const on = tiers.find((t) => t.id === f.tier_id);
    setAssignment(on?.role === "archive" ? String(on.id) : "automatic");
    setPersonal(false);
    setProtect(false);
  }

  const toAssignment = (value: string): number | "automatic" => (value === "automatic" ? "automatic" : Number(value));
  // An artifact already in the registry keeps its assignment and flags, so none are sent.
  const choices = (): ImportRequest => ({
    assignment: toAssignment(assignment),
    personal_use: personal,
    protected: protect,
  });
  const noArchive = !tiers.some((t) => t.role === "archive");

  const toggle = (id: number) => {
    const next = new Set(picked);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setPicked(next);
  };

  // The storage to scan: the user's choice while that tier exists, else the first tier.
  const target: number | "all" | null =
    scanTier === "all" && tiers.length > 1
      ? "all"
      : (tiers.find((t) => t.id === scanTier)?.id ?? tiers[0]?.id ?? null);

  // Only an agent on a tier's host reads or changes its files.
  const agentOn = (tierId: number) => tiers.find((t) => t.id === tierId)?.has_agent ?? false;
  const canScan = target === "all" ? tiers.some((t) => t.has_agent) : target !== null && agentOn(target);
  const noAgent = tiers.filter((t) => !t.has_agent && (target === "all" || t.id === target));

  const shown = found.filter((f) => f.state === "new" || f.state === "importing" || (showIgnored && f.state === "ignored"));
  const ignored = found.filter((f) => f.state === "ignored").length;
  const columns = 6;

  // What the closed section still says: models waiting for a decision, and scans under way.
  const waitingCount = found.filter((f) => f.state === "new").length;
  const importing = found.filter((f) => f.state === "importing").length;
  const scanning = [...latest.values()].filter((s) => s.state === "queued" || s.state === "running").length;
  const status = [
    waitingCount > 0 && `${waitingCount} found`,
    importing > 0 && `${importing} importing`,
    scanning > 0 && "scanning…",
  ].filter(Boolean);

  return (
    <details
      className="found-panel"
      open={open}
      onToggle={(e) => {
        const next = (e.currentTarget as HTMLDetailsElement).open;
        setOpen(next);
        localStorage.setItem(OPEN_KEY, next ? "1" : "0");
      }}
    >
      <summary>
        <h3>Found on disk</h3>
        <span className="muted small">{status.length > 0 ? status.join(" · ") : "Scan storage for models the Library does not know"}</span>
      </summary>
      <div className="row toolbar">
        <label>
          Storage{" "}
          <select
            value={target === "all" ? "all" : (target ?? "")}
            onChange={(e) => setScanTier(e.target.value === "all" ? "all" : Number(e.target.value))}
          >
            {tiers.map((t) => {
              const waiting = found.filter((f) => f.tier_id === t.id && f.state === "new").length;
              return (
                <option key={t.id} value={t.id}>
                  {t.name}
                  {waiting > 0 ? ` (${waiting} found)` : ""}
                </option>
              );
            })}
            {tiers.length > 1 && <option value="all">All storage</option>}
          </select>
        </label>
        <button
          disabled={!canScan}
          title={
            canScan
              ? "List the model files on the selected storage that the Library does not know. A scan changes no file."
              : "No agent works on this storage's host, so nothing can scan it."
          }
          onClick={() => run(api.scan(target === "all" ? null : target))}
        >
          Scan
        </button>
        {picked.size > 0 && (
          <>
            <label title="For the artifacts this adds. One already in the registry keeps its assignment.">
              Keep them on{" "}
              <select value={bulkAssignment} onChange={(e) => setBulkAssignment(e.target.value)}>
                <option value="default">Default</option>
                <option value="automatic">Automatic</option>
                {tiers.map((t) => (
                  <option key={t.id} value={t.id}>
                    {t.name}
                  </option>
                ))}
              </select>
            </label>
            <label className="check">
              <input type="checkbox" checked={bulkPersonal} onChange={(e) => setBulkPersonal(e.target.checked)} />
              Personal use only
            </label>
            <label className="check">
              <input type="checkbox" checked={bulkProtect} onChange={(e) => setBulkProtect(e.target.checked)} />
              Protected
            </label>
            <button className="primary" onClick={importPicked}>
              Import {picked.size} selected
            </button>
          </>
        )}
      </div>
      {note && <div className="note">{note}</div>}
      {noAgent.length > 0 && (
        <p className="muted small">
          No agent works on {[...new Set(noAgent.map((t) => t.host))].join(", ")} (
          {noAgent.map((t) => t.name).join(", ")}): scans and imports there wait. To have this service do
          the file work for a tier whose path it can reach, tick <em>Local agent</em> for that tier on the
          Tiers page.
        </p>
      )}
      {[...latest.values()]
        .filter((s) => s.state !== "done" && s.state !== "cancelled")
        .map((s) => (
          <p key={s.id} className="muted small">
            {s.tier}:{" "}
            {s.state === "failed"
              ? `the scan failed: ${s.detail}`
              : s.state === "waiting"
                ? (s.detail ?? "the scan waits for an agent on that host")
                : s.state === "running"
                  ? "scanning…"
                  : "queued…"}{" "}
            {s.state !== "failed" && <button onClick={() => run(api.cancelScan(s.id))}>Cancel scan</button>}
          </p>
        ))}
      {shown.length > 0 && (
        <table className="library">
          <thead>
            <tr>
              <th></th>
              <th>Tier and folder</th>
              <th>Format</th>
              <th className="num">Size</th>
              <th>Match</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {shown.map((f) => {
              const m = f.match;
              const hasAgent = agentOn(f.tier_id);
              const ready = f.state === "new" && m?.confidence === "likely" && hasAgent;
              return (
                <>
                  <tr key={f.id}>
                    <td>
                      {ready && (
                        <input
                          type="checkbox"
                          aria-label={`Select ${f.display_path || f.files[0]?.path}`}
                          checked={picked.has(f.id)}
                          onChange={() => toggle(f.id)}
                        />
                      )}
                    </td>
                    <td className="small">
                      {f.tier} · <span className="mono">{f.display_path || "(tier folder)"}</span>
                      <div className="muted">{f.files.map((x) => x.path).join(", ")}</div>
                    </td>
                    <td>
                      {f.format}
                      {f.quantization && <span className="muted"> · {f.quantization}</span>}
                    </td>
                    <td className="num">{gb(f.total_bytes)}</td>
                    <td className="small">
                      {f.state === "importing" ? (
                        <span className="muted">importing…</span>
                      ) : m === null ? (
                        <span className="muted">matching…</span>
                      ) : (
                        <span title={m.reason}>
                          {m.repo ?? "—"}
                          {m.revision && <span className="mono muted"> @{m.revision.slice(0, 8)}</span>}{" "}
                          <span className={`badge ${m.confidence === "likely" ? "lib" : "warn"}`}>
                            {CONFIDENCE[m.confidence] ?? m.confidence}
                          </span>
                          {m.alias && <span className="muted"> · in the registry as {m.alias}</span>}
                        </span>
                      )}
                    </td>
                    <td>
                      {f.state === "new" && (
                        <>
                          {ready && (
                            <button className="primary" onClick={() => run(api.importFound(f.id, {}))}>
                              Import
                            </button>
                          )}
                          {!hasAgent && <span className="muted small">no agent on that host </span>}
                          <button onClick={() => edit(f)}>{editing === f.id ? "Close" : "Options"}</button>
                          <button onClick={() => run(api.ignoreFound(f.id))}>Ignore</button>
                        </>
                      )}
                      {f.state === "ignored" && <button onClick={() => run(api.restoreFound(f.id))}>Restore</button>}
                    </td>
                  </tr>
                  {editing === f.id && f.state === "new" && (
                    <tr key={`${f.id}-edit`}>
                      <td></td>
                      <td colSpan={columns - 1} className="small">
                        <div className="row">
                          <input
                            aria-label="Repository"
                            placeholder="owner/repository"
                            value={repo}
                            onChange={(e) => setRepo(e.target.value)}
                          />
                          <input
                            aria-label="Variant"
                            placeholder="variant, e.g. Q4_K_M"
                            value={variant}
                            onChange={(e) => setVariant(e.target.value)}
                          />
                          <button
                            disabled={!repo.includes("/")}
                            onClick={() => run(api.matchFound(f.id, { repo, variant: variant || null }))}
                          >
                            Set match
                          </button>
                          <button onClick={() => run(api.matchFound(f.id, {}))}>Match again</button>
                        </div>
                        {m && m.confidence !== "none" && f.candidates.length > 1 && (
                          <div className="muted">
                            Other candidates:{" "}
                            {f.candidates.slice(1).map((c) => (
                              <button key={c.repo} onClick={() => run(api.matchFound(f.id, { repo: c.repo, variant: c.variant }))}>
                                {c.repo}
                              </button>
                            ))}
                          </div>
                        )}
                        <div className="row">
                          <input
                            aria-label="Alias"
                            placeholder="alias (optional)"
                            value={alias}
                            onChange={(e) => setAlias(e.target.value)}
                          />
                          <label>
                            Keep it on{" "}
                            <select value={assignment} onChange={(e) => setAssignment(e.target.value)}>
                              <option value="automatic">Automatic</option>
                              {tiers.map((t) => (
                                <option key={t.id} value={t.id}>
                                  {t.name}
                                  {t.id === f.tier_id ? " (where it is)" : ""}
                                </option>
                              ))}
                            </select>
                          </label>
                          <label className="check" title="Its licence permits only private use: route it only to local-only gateway routes">
                            <input type="checkbox" checked={personal} onChange={(e) => setPersonal(e.target.checked)} />
                            Personal use only
                          </label>
                          <label className="check" title="Cannot be downloaded again: always keeps a verified copy on the archive tier">
                            <input type="checkbox" checked={protect} onChange={(e) => setProtect(e.target.checked)} />
                            Protected
                          </label>
                        </div>
                        <div className="row">
                          {ready && (
                            <button
                              className="primary"
                              onClick={() => run(api.importFound(f.id, m?.alias ? {} : { ...choices(), alias: alias || null }))}
                            >
                              Import as {m?.alias ?? (alias || "suggested alias")}
                            </button>
                          )}
                          <button
                            disabled={!hasAgent}
                            title="No source: the files' own hashes become its lock, and it cannot be downloaded again"
                            onClick={() => run(api.importFound(f.id, { ...choices(), local: true, alias: alias || null }))}
                          >
                            Import as a local artifact
                          </button>
                        </div>
                        {m?.license && <div className="muted">Licence at the source: {m.license}</div>}
                        {m?.alias && (
                          <div className="muted">
                            {m.alias} is already in the registry and keeps its assignment and flags; the choices
                            above apply only to an import as a local artifact.
                          </div>
                        )}
                        {protect && noArchive && (
                          <div className="warn-text">
                            There is no archive tier, so a protected artifact has nowhere to keep its archive copy.
                          </div>
                        )}
                        {m && <div className="muted">{m.reason}</div>}
                      </td>
                    </tr>
                  )}
                </>
              );
            })}
          </tbody>
        </table>
      )}
      <p className="muted small">
        An agent on the tier's host scans it: the scan lists model files the Library does not know and changes nothing. Importing
        adds the model to the registry; its files are hashed where they are and, when they agree with the
        source, moved into the library folder on the same tier.{" "}
        {ignored > 0 && (
          <button onClick={() => setShowIgnored(!showIgnored)}>
            {showIgnored ? "Hide" : "Show"} {ignored} ignored
          </button>
        )}
      </p>
    </details>
  );
}

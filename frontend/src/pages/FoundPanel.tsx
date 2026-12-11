// Found on disk: model files a scan found on a tier that no copy record covers. Importing
// one adds it to the registry; an agent hashes the files where they are and then moves them
// into the library folder layout on the same tier.
import { useEffect, useState } from "react";
import { api, gb, type FoundModel, type Scan, type Tier } from "../api";

const CONFIDENCE: Record<string, string> = {
  likely: "names and sizes agree",
  repository: "repository only",
  none: "no match",
};

export default function FoundPanel({ tiers, onChange }: { tiers: Tier[]; onChange: () => void }) {
  const [found, setFound] = useState<FoundModel[]>([]);
  const [scans, setScans] = useState<Scan[]>([]);
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [editing, setEditing] = useState<number | null>(null);
  const [repo, setRepo] = useState("");
  const [variant, setVariant] = useState("");
  const [alias, setAlias] = useState("");
  const [showIgnored, setShowIgnored] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  const load = () => {
    api.found().then(setFound).catch(() => setFound([]));
    api.scans().then(setScans).catch(() => setScans([]));
  };
  useEffect(load, []);

  // The newest scan of each tier; older ones are history.
  const latest = new Map<number, Scan>();
  for (const s of scans) if (!latest.has(s.tier_id)) latest.set(s.tier_id, s);
  const busy =
    [...latest.values()].some((s) => (s.state === "queued" && s.has_agent) || s.state === "running") ||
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
      const out = await api.importFoundMany([...picked]);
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
  }

  const toggle = (id: number) => {
    const next = new Set(picked);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setPicked(next);
  };

  const shown = found.filter((f) => f.state === "new" || f.state === "importing" || (showIgnored && f.state === "ignored"));
  const ignored = found.filter((f) => f.state === "ignored").length;
  const columns = 6;

  return (
    <>
      <div className="row toolbar">
        <h3>Found on disk</h3>
        {tiers.map((t) => {
          const s = latest.get(t.id);
          const waiting = found.filter((f) => f.tier_id === t.id && f.state === "new").length;
          return (
            <button
              key={t.id}
              title={s?.detail ?? `List the model files on ${t.name} that the Library does not know. A scan changes no file.`}
              onClick={() => run(api.scan(t.id))}
            >
              Scan {t.name}
              {s && (s.state === "queued" || s.state === "running") && " …"}
              {waiting > 0 && ` (${waiting})`}
            </button>
          );
        })}
        {tiers.length > 1 && <button onClick={() => run(api.scan(null))}>Scan all</button>}
        {picked.size > 0 && (
          <button className="primary" onClick={importPicked}>
            Import {picked.size} selected
          </button>
        )}
      </div>
      {note && <div className="note">{note}</div>}
      {[...latest.values()]
        .filter((s) => s.state === "failed" || (s.state === "queued" && !s.has_agent))
        .map((s) => (
          <p key={s.id} className="muted small">
            {s.tier}: {s.state === "failed" ? `the scan failed: ${s.detail}` : "the scan waits for an agent on that host"}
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
              const ready = f.state === "new" && m?.confidence === "likely";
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
                          {ready && (
                            <button className="primary" onClick={() => run(api.importFound(f.id, { alias: alias || null }))}>
                              Import as {m?.alias ?? (alias || "suggested alias")}
                            </button>
                          )}
                          <button
                            title="No source: the files' own hashes become its lock, and it cannot be downloaded again"
                            onClick={() => run(api.importFound(f.id, { local: true, alias: alias || null }))}
                          >
                            Import as a local artifact
                          </button>
                          <button
                            title="Local, and always keeps a verified copy on the archive tier"
                            onClick={() => run(api.importFound(f.id, { local: true, protected: true, alias: alias || null }))}
                          >
                            Local and protected
                          </button>
                        </div>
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
        A scan lists model files on a tier that the Library does not know and changes nothing. Importing
        adds the model to the registry; its files are hashed where they are and, when they agree with the
        source, moved into the library folder on the same tier.{" "}
        {ignored > 0 && (
          <button onClick={() => setShowIgnored(!showIgnored)}>
            {showIgnored ? "Hide" : "Show"} {ignored} ignored
          </button>
        )}
      </p>
    </>
  );
}

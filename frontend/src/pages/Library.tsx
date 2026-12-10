// Library: every artifact and its copies per tier (phase 1 fills copies from NAS manifests).
import { useEffect, useState } from "react";
import { api, gb, type Artifact, type Tier } from "../api";

export default function Library() {
  const [rows, setRows] = useState<Artifact[] | null>(null);
  const [tiers, setTiers] = useState<Tier[]>([]);
  const [note, setNote] = useState<string | null>(null);

  const load = () => {
    api.artifacts().then(setRows).catch((e) => setNote(String(e)));
    api.tiers().then(setTiers).catch(() => setTiers([]));
  };
  useEffect(load, []);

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
              <th>Policy</th>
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
                  <span className={`policy policy-${a.storage_policy}`}>{a.storage_policy}</span>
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
        Copy states come from the flash share's model manifests and host agents (phases 1 and 3). Until then
        every column shows "—".
      </p>
    </div>
  );
}

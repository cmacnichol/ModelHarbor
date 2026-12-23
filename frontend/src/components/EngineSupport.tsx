// The engine types a model works with, in the Library inspector: what engines were seen to load
// and what the registry says, with the mark the user sets on a type that does not work
// (docs/host-agent.md, "Engine support"). The service holds the rules.
import { useState } from "react";
import { api, since, type Artifact, type EngineSupport as Support } from "../api";

const MEANING: Record<Support["state"], string> = {
  incompatible: "You marked this type as not working with the model",
  verified: "An engine of this type reported this exact model loaded",
  compatible: "Expected from the registry entry or the model's format; not seen loaded",
  unknown: "Nothing is known; it may still work",
};
const BADGE: Record<Support["state"], string> = {
  incompatible: "badge warn", verified: "badge lib", compatible: "badge", unknown: "badge",
};

export default function EngineSupport({ artifact: a, onSaved }: {
  artifact: Artifact;
  onSaved: (a: Artifact) => void; // the artifact as the service now has it
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const rows = a.engine_support ?? []; // an older service sends none
  if (rows.length === 0 || a.removed) return null;

  async function mark(type: string, on: boolean) {
    const marked = rows.filter((r) => (r.type === type ? on : r.state === "incompatible")).map((r) => r.type);
    setSaving(true);
    setError(null);
    try {
      onSaved(await api.setIncompatibleEngines(a.id, marked));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setSaving(false);
  }

  return (
    <>
      <h4>Engines</h4>
      <ul className="engine-support small" aria-label={`Engine types for ${a.label}`}>
        {rows.map((r) => (
          <li key={r.type}>
            <span className="mono">{r.type}</span>
            <span className={BADGE[r.state]} title={MEANING[r.state]}>{r.state}</span>
            {r.last_seen && <span className="muted" title={r.last_seen}>seen loaded {since(r.last_seen)}</span>}
            <label className="check">
              <input type="checkbox" checked={r.state === "incompatible"} disabled={saving || a.superseded}
                aria-label={`${r.type} does not work with ${a.label}`}
                onChange={(e) => mark(r.type, e.target.checked)} />
              Does not work
            </label>
          </li>
        ))}
      </ul>
      <p className="muted small">
        {a.superseded
          ? "The marks of a superseded revision are read-only."
          : "The front door is told the verified and compatible types and picks the engine. A newer revision keeps your marks."}
      </p>
      {error && <p className="small error-text" role="alert">{error}</p>}
    </>
  );
}

// The engine types a model works with, in the Library inspector: what engines were seen to load
// and what the registry says, with what the user sets for a type: it works, or it does not
// (docs/host-agent.md, "Engine support"). The service holds the rules.
import { useState } from "react";
import { api, since, type Artifact, type EngineSupport as Support } from "../api";
import { chosen, withChoice, type EngineChoice } from "../engineChoice";

const MEANING: Record<Support["state"], string> = {
  incompatible: "You set this type as not working with the model",
  verified: "An engine of this type reported this exact model loaded",
  compatible: "Set by you, or expected from the registry entry or the model's format; not seen loaded",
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

  async function choose(type: string, choice: EngineChoice) {
    const { works, not } = withChoice(rows, type, choice);
    setSaving(true);
    setError(null);
    try {
      onSaved(await api.setEngines(a.id, works, not));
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
            <select value={chosen(r)} disabled={saving || a.superseded}
              aria-label={`Whether ${r.type} works with ${a.label}`}
              onChange={(e) => choose(r.type, e.target.value as EngineChoice)}>
              <option value="auto">Automatic</option>
              <option value="works">Works</option>
              <option value="not">Does not work</option>
            </select>
          </li>
        ))}
      </ul>
      <p className="muted small">
        {a.superseded
          ? "The engine settings of a superseded revision are read-only."
          : "The front door is told the verified and compatible types, with those you set to Works as your suggestion. An engine set in the front door itself comes first. A newer revision keeps your settings."}
      </p>
      {error && <p className="small error-text" role="alert">{error}</p>}
    </>
  );
}

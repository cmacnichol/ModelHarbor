// The engine types a model works with, in the Library inspector: what engines were seen to load
// and what the registry says, with what the user sets for a type: Not set, Allowed or Denied
// (docs/host-agent.md, "Engine support"). The service holds the rules.
import { useState } from "react";
import { api, since, type Artifact, type EngineSupport as Support } from "../api";
import { chosen, withChoice, type EngineChoice } from "../engineChoice";

const MEANING: Record<Support["state"], string> = {
  incompatible: "You set this type to Denied for the model",
  verified: "An engine of this type reported this exact model loaded",
  compatible: "Allowed by you, expected from the registry entry or the model's format, or a linked Splash draft; not seen loaded",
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
      <h3>Engines</h3>
      <ul className="engine-support small" aria-label={`Engine types for ${a.label}`}>
        {rows.map((r) => (
          <li key={r.type}>
            <span className="mono">{r.type}</span>
            <span className={BADGE[r.state]} title={MEANING[r.state]}>{r.state}</span>
            {r.needs_draft && <span className="warn-text">needs a linked DFlash2 draft</span>}
            {r.last_seen && <span className="muted" title={r.last_seen}>seen loaded {since(r.last_seen)}</span>}
            <select value={chosen(r)} disabled={saving || a.superseded}
              aria-label={`Whether ${r.type} is allowed for ${a.label}`}
              onChange={(e) => choose(r.type, e.target.value as EngineChoice)}>
              <option value="auto">Not set</option>
              <option value="works">Allowed</option>
              <option value="not">Denied</option>
            </select>
          </li>
        ))}
      </ul>
      <p className="muted small">
        {a.superseded
          ? "The engine settings of a superseded revision are read-only."
          : "The front door is told the verified and compatible types, with those you set to Allowed as your suggestion, and which types you set to Denied. A newer revision keeps your settings."}
      </p>
      <p className="muted small">
        If several types are Allowed, ModelHarbor does not rank them: the front door chooses, and the order of this
        list makes no difference. Berth takes an engine set there on the workload or as the model's default first.
        Otherwise, among the engines of an Allowed type that serve the model's format and the task, it takes its
        default engine for the format, or else the first in its host config.
      </p>
      {error && <p className="small error-text" role="alert">{error}</p>}
    </>
  );
}

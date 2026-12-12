// The per-artifact part of the Library's detail row: why the model is in use, and the marks the
// user sets on it. Later per-artifact controls (Hold revision, Remove model) belong here too, so
// the Library table itself stays one line per model.
import { useState } from "react";
import { api, type Artifact, type InUse } from "../api";

// One in-use reason in words (CONTEXT.md, "In use").
export function inUseText(r: InUse): string {
  switch (r.kind) {
    case "loaded":
      return `loaded on ${r.name}`;
    case "profile":
      return `the active engine profile ${r.name} points to it`;
    case "workload":
      return `workload ${r.name} points to it`;
    case "dependency":
      return `a dependency of ${r.name}, which is in use`;
  }
}

// The badge's short form: which kinds of reason there are.
export function inUseShort(reasons: InUse[]): string {
  const kinds = [...new Set(reasons.map((r) => r.kind))];
  return kinds.map((k) => (k === "profile" ? "engine profile" : k)).join(", ");
}

const PROTECTED_HELP =
  "Protected marks a model that cannot be downloaded again, such as your own conversion or " +
  "fine-tune. While it is set, the model cannot be removed from the library. It does not change " +
  "where copies live: every model keeps its archive copy, protected or not.";

export default function ArtifactControls({
  artifact: a,
  onChanged,
}: {
  artifact: Artifact;
  onChanged: () => void; // after a change succeeded; the caller reloads
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function setProtected(value: boolean) {
    setSaving(true);
    setError(null);
    try {
      await api.setProtected(a.id, value);
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setSaving(false);
  }

  return (
    <div className="artifact-controls">
      <div className="in-use">
        <strong>{a.in_use.length === 0 ? "Not in use" : "In use"}</strong>
        {a.in_use.length === 0 ? (
          <p className="muted small">
            No engine reports it loaded, and no active engine profile or workload points to it or to a
            model that needs it.
          </p>
        ) : (
          <ul>
            {a.in_use.map((r) => (
              <li key={`${r.kind}:${r.name}`}>{inUseText(r)}</li>
            ))}
          </ul>
        )}
        {a.in_use.length > 0 && (
          <p className="muted small">While it is in use, its copy on the serving tier is not removed: a move that would remove it waits.</p>
        )}
      </div>
      <div className="protect">
        <label className="check" title={a.superseded ? "The mark of a superseded revision is read-only" : undefined}>
          <input
            type="checkbox"
            checked={a.protected}
            disabled={saving || a.superseded}
            onChange={(e) => setProtected(e.target.checked)}
          />
          Protected
        </label>
        <p className="muted small">
          {PROTECTED_HELP}
          {a.superseded && " The mark of a superseded revision is read-only."}
        </p>
        {error && <p className="small error-text">{error}</p>}
      </div>
    </div>
  );
}

// The per-artifact part of the Library's detail row: why the model is in use, the marks the user
// sets on it (Protected, Hold revision) and Remove model, so the Library table itself stays one
// line per model.
import { useState } from "react";
import { api, type Artifact, type InUse } from "../api";
import RemoveModel, { RemovedState } from "./RemoveModel";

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

const HELD_HELP =
  "Hold revision keeps this commit: a download, import or registry import of another commit is " +
  "refused, and you can add that commit as a new alias instead. Clearing it changes nothing else.";

export default function ArtifactControls({
  artifact: a,
  onChanged,
}: {
  artifact: Artifact;
  onChanged: () => void; // after a change succeeded; the caller reloads
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save(change: Promise<unknown>) {
    setSaving(true);
    setError(null);
    try {
      await change;
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setSaving(false);
  }

  // A removed model has none of the marks or tier controls: only what is happening to it.
  if (a.removed) {
    return (
      <div className="artifact-controls">
        <div className="remove-model">
          <strong>{a.removed === "removing" ? "Removing" : "Removed"}</strong>
          <RemovedState artifact={a} />
        </div>
      </div>
    );
  }

  return (
    <div className="artifact-controls">
      <div className="in-use">
        <strong>{a.in_use.length > 0 ? "In use" : a.in_use_unknown ? "Not known" : "Not in use"}</strong>
        {a.in_use.length === 0 && a.in_use_unknown ? (
          <p className="muted small">
            It is not known whether this model is in use: {a.in_use_unknown}. A removal or a demotion still goes
            ahead. <a href="#engines">Engines</a> says what to add.
          </p>
        ) : a.in_use.length === 0 ? (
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
          <p className="muted small">While it is in use, its copy on the serving tier is not removed: a move that would remove it waits. When only the front door has it loaded, an update, Remove model or assigning it to the archive tier has the front door unload it first.</p>
        )}
      </div>
      <div className="protect">
        <label className="check" title={a.superseded ? "The mark of a superseded revision is read-only" : undefined}>
          <input
            type="checkbox"
            checked={a.protected}
            disabled={saving || a.superseded}
            onChange={(e) => save(api.setProtected(a.id, e.target.checked))}
          />
          Protected
        </label>
        <p className="muted small">
          {PROTECTED_HELP}
          {a.superseded && " The mark of a superseded revision is read-only."}
        </p>
        <div className="hold">
          <label
            className="check"
            title={
              a.superseded
                ? "The hold of a superseded revision is read-only"
                : !a.revision
                  ? "Not locked to a commit: there is no revision to hold"
                  : undefined
            }
          >
            <input
              type="checkbox"
              checked={a.held}
              disabled={saving || a.superseded || (!a.held && !a.revision)}
              onChange={(e) => save(api.setHeld(a.id, e.target.checked))}
            />
            Hold revision
          </label>
          <p className="muted small">
            {HELD_HELP}
            {a.revision && (
              <>
                {" "}
                {a.held ? "Held" : "Now"} at <span className="mono">{a.revision.slice(0, 8)}</span>.
              </>
            )}
            {a.superseded && " The hold of a superseded revision is read-only."}
          </p>
        </div>
        {error && <p className="small error-text">{error}</p>}
      </div>
      <RemoveModel artifact={a} onRemoved={onChanged} />
    </div>
  );
}

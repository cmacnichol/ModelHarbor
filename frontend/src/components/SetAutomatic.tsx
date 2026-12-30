// The confirmation of setting several models to Automatic (docs/tiering.md, "Setting several to
// automatic"): the models by name, and what the policy engine would copy and remove because of it.
// The service decides whether it is allowed, and changes all of them or none.
import { useEffect, useRef, useState } from "react";
import { api, gb, type Artifact, type AutomaticPreview } from "../api";
import { byStart, laterNotes, models } from "../setAutomatic";
import { opText } from "../transfers";

export default function SetAutomatic({ chosen, onDone, onCancel }: {
  chosen: Artifact[]; onDone: (labels: string[]) => void; onCancel: () => void;
}) {
  const [preview, setPreview] = useState<AutomaticPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => box.current?.focus(), []);

  // The preview is of exactly the models selected now; another selection, or a copy or an
  // assignment that changed, asks again.
  const signature = chosen
    .map((a) => `${a.id}:${a.assigned_tier_id}:${a.copies.map((c) => c.tier + c.state).join(",")}`).join(";");
  useEffect(() => {
    let live = true;
    setPreview(null);
    setError(null);
    api
      .automaticPreview(chosen.map((a) => a.id))
      .then((p) => live && setPreview(p))
      .catch((e) => live && setError(e instanceof Error ? e.message : String(e)));
    return () => {
      live = false;
    };
  }, [signature]);

  async function confirm() {
    if (!preview) return;
    setBusy(true);
    setError(null);
    try {
      onDone((await api.setAutomatic(preview.models.map((m) => m.id))).models);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  }

  // Never confirm on a preview of other models than those listed.
  const listed = preview?.models.map((m) => m.id).join() === chosen.map((a) => a.id).join();
  const nothing = preview?.allowed && preview.actions.length + preview.blocked.length + preview.withdrawn.length === 0;
  return (
    <div className="set-automatic proposal" role="group" aria-label="Set models to Automatic" tabIndex={-1} ref={box}>
      <strong>Set {models(chosen.length)} to Automatic?</strong>
      <ul className="small set-automatic-models" aria-label="Models to set to Automatic">
        {chosen.map((a) => (
          <li key={a.id}><span className="mono">{a.label}</span> <span className="muted">now {a.assigned_tier}</span></li>
        ))}
      </ul>
      {!preview && !error && <p className="muted small" role="status">Working out what this would copy and remove…</p>}
      {preview && !preview.allowed && (
        <div className="small" role="alert">
          Nothing can be changed now:
          <ul>{preview.refusals.map((r) => <li key={r}>{r}</li>)}</ul>
        </div>
      )}
      {preview?.allowed && (
        <div className="small set-automatic-preview">
          {preview.dependencies.length > 0 && (
            <p>Their dependencies become automatic with them: <span className="mono">{preview.dependencies.join(", ")}</span>.</p>
          )}
          {nothing && <p>As things are now, this copies and removes nothing.</p>}
          {byStart(preview.actions).map((g) => (
            <section key={g.label} aria-label={g.label}>
              <h3>{g.label} ({g.actions.length})</h3>
              <ul>
                {g.actions.map((a) => (
                  <li key={`${a.op}:${a.artifact}:${a.tier}`}>
                    <span className={`op op-${a.op}`}>{opText(a.op)}</span> <span className="mono">{a.artifact}</span>{" "}
                    {a.op === "copy" ? `${a.source_tier} → ${a.tier}` : a.op === "download" ? `to ${a.tier}` : `from ${a.tier}`} ·{" "}
                    {gb(a.bytes)} · <span className="muted">{a.rule}: {a.reason}{a.note && `; ${a.note}`}</span>
                  </li>
                ))}
              </ul>
            </section>
          ))}
          {preview.blocked.length > 0 && (
            <section aria-label="Blocked">
              <h3>Blocked ({preview.blocked.length})</h3>
              <ul>
                {preview.blocked.map((b) => (
                  <li key={`${b.op}:${b.artifact}:${b.tier}`}>
                    <span className="op op-blocked">{opText(b.op)}</span> <span className="mono">{b.artifact}</span> on {b.tier} ·{" "}
                    <span className="muted">{b.rule}: {b.reason}</span>
                  </li>
                ))}
              </ul>
            </section>
          )}
          {preview.withdrawn.length > 0 && (
            <section aria-label="Withdrawn">
              <h3>Withdrawn, no longer wanted ({preview.withdrawn.length})</h3>
              <ul>
                {preview.withdrawn.map((w) => (
                  <li key={`${w.op}:${w.artifact}:${w.tier}`}>
                    <span className="op">{w.state}</span> {opText(w.op)} of <span className="mono">{w.artifact}</span>{" "}
                    {w.op === "copy" || w.op === "download" ? "to" : "from"} {w.tier}
                  </li>
                ))}
              </ul>
            </section>
          )}
          {preview.warnings.map((w) => <p key={w} className="warn-text">{w}</p>)}
          {laterNotes(preview).map((n) => <p key={n}>{n}</p>)}
          <p className="muted">
            A preview of the next evaluation as things are now, not a promise: use, copies and settings can change before it
            runs, and further steps can follow. A queued job still waits for its guards and an agent.
          </p>
        </div>
      )}
      {error && <p className="small error-text" role="alert">{error}</p>}
      <div className="row note-actions">
        <button className="primary" disabled={busy || !preview?.allowed || !listed} onClick={confirm}>
          {busy ? "Saving…" : `Set ${models(chosen.length)} to Automatic`}
        </button>
        <button disabled={busy} onClick={onCancel}>Cancel</button>
      </div>
    </div>
  );
}

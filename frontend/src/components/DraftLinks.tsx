// What a model is (a model or a draft) and which drafts it is served with
// (docs/model-browser.md, "Draft models"). The service holds the rules and offers the
// drafts that can be linked.
import { useEffect, useState } from "react";
import { api, type Artifact, type ModelDrafts } from "../api";

export default function DraftLinks({ artifact: a, onChanged }: { artifact: Artifact; onChanged: () => void }) {
  const [drafts, setDrafts] = useState<ModelDrafts | null>(null);
  const [chosen, setChosen] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const isDraft = a.role === "draft";
  const closed = a.superseded || a.removed !== null;
  const linked = a.dependencies.join("\n"); // read again when the links change

  useEffect(() => {
    let current = true;
    setDrafts(null);
    if (!isDraft && !closed) {
      api.modelDrafts(a.id).then(
        (d) => current && setDrafts(d),
        (e) => current && setError(e instanceof Error ? e.message : String(e)),
      );
    }
    return () => { current = false; };
  }, [a.id, isDraft, closed, linked]);

  async function change(request: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await request();
      setChosen("");
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setBusy(false);
  }

  if (closed) return null;
  return (
    <>
      <h3>Drafts</h3>
      {isDraft && <p className="small muted">This is a draft: it is served only with a model it is linked to.</p>}
      {drafts && (
        <>
          {drafts.linked.length > 0 ? (
            <ul className="small" aria-label={`Drafts of ${a.label}`}>
              {drafts.linked.map((d) => (
                <li key={d.id}>
                  <span className="mono">{d.label}</span>{" "}
                  <button className="link small" disabled={busy} aria-label={`Unlink ${d.label}`}
                    onClick={() => change(() => api.unlinkDraft(a.id, d.id))}>Unlink</button>
                </li>
              ))}
            </ul>
          ) : <p className="small muted">No draft is linked.</p>}
          {drafts.candidates.length > 0 && (
            <div className="row">
              <select value={chosen} disabled={busy} aria-label={`Draft to link to ${a.label}`}
                onChange={(e) => setChosen(e.target.value)}>
                <option value="">Choose a draft…</option>
                {drafts.candidates.map((d) => <option key={d.id} value={d.id}>{d.label}</option>)}
              </select>
              <button disabled={busy || chosen === ""}
                onClick={() => change(() => api.linkDraft(a.id, Number(chosen)))}>Link draft</button>
              <span className="small muted">A linked draft follows this model's tier.</span>
            </div>
          )}
        </>
      )}
      <div className="row">
        <button disabled={busy} onClick={() => change(() => api.setRole(a.id, isDraft ? "target" : "draft"))}>
          {isDraft ? "Not a draft" : "Mark as draft"}
        </button>
      </div>
      {error && <p className="small error-text" role="alert">{error}</p>}
    </>
  );
}

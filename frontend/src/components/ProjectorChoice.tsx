// Choosing one projector (docs/tiering.md, "Choosing one projector"), for a model locked with
// several vision projectors: it is served with one, and the front door is not offered it until
// the user chooses. The confirmation names every file that is removed and the copies it is
// removed from; the service decides whether it is allowed.
import { useEffect, useState } from "react";
import { api, gb, type Artifact, type ProjectorPreview } from "../api";

export default function ProjectorChoice({ artifact: a, onChosen }: { artifact: Artifact; onChosen: () => void }) {
  const [preview, setPreview] = useState<ProjectorPreview | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // `a` is a new object at every reload of the Library: ask again, a job may have ended.
  useEffect(() => {
    let live = true;
    api
      .projectorPreview(a.id)
      .then((p) => live && setPreview(p))
      .catch((e) => live && setError(e instanceof Error ? e.message : String(e)));
    return () => {
      live = false;
    };
  }, [a]);

  const offered = preview?.projectors.length ? preview.projectors : (a.choose_projector ?? []);
  const keep = offered.find((p) => p.path === picked) ?? offered[0];
  if (!keep) return null;
  const gone = offered.filter((p) => p !== keep);
  const names = (paths: string[]) => paths.map((p) => p.split("/").pop()).join(", ");
  // A file another model's copy on the tier needs stays there.
  const copies = (preview?.copies ?? []).map((c) => ({ ...c, kept: gone.map((g) => g.path).filter((p) => c.kept.includes(p)) }));

  async function choose() {
    setBusy(true);
    setError(null);
    try {
      await api.chooseProjector(a.id, keep.path, gone.map((g) => g.path));
      setOpen(false);
      onChosen();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setBusy(false);
  }

  return (
    <div className="remove-model">
      <strong>Vision projector</strong>
      <p className="muted small">
        This model is locked with {offered.length} projectors, and it is served with one: a front door is not offered it
        until you choose the one to keep. The weights are not downloaded again.
      </p>
      <div className="row">
        <select
          aria-label={`Projector to keep for ${a.label}`}
          value={keep.path}
          disabled={busy}
          onChange={(e) => {
            setPicked(e.target.value);
            setOpen(false);
          }}
        >
          {offered.map((p, i) => (
            <option key={p.path} value={p.path} title={p.path}>
              {names([p.path])} · {gb(p.size)}{i === 0 ? " (default)" : ""}
            </option>
          ))}
        </select>
        {!open && (
          <button disabled={busy || !preview?.allowed} onClick={() => setOpen(true)}>
            Keep this one…
          </button>
        )}
      </div>
      {preview && !preview.allowed && (
        <div className="small">
          <span className="muted">Not now:</span>
          <ul>
            {preview.refusals.map((r) => (
              <li key={r}>{r}</li>
            ))}
          </ul>
        </div>
      )}
      {open && preview?.allowed && (
        <div className="remove-confirm" role="group" aria-label={`Keep ${names([keep.path])} for ${a.label}`}>
          <p>
            Keep <span className="mono">{keep.path}</span> and remove{" "}
            <span className="mono">{gone.map((g) => g.path).join(", ")}</span> (
            {gb(gone.reduce((n, g) => n + g.size, 0))} per copy)
            {copies.length === 0 ? "? No copy is recorded: only the lock changes." : " from these copies?"}
          </p>
          {copies.length > 0 && (
            <ul className="small">
              {copies.map((c) => (
                <li key={c.tier}>
                  {c.tier} <span className="muted">{c.role}</span>
                  {c.kept.length > 0 && ` · keeps ${names(c.kept)}, which another model there uses`}
                </li>
              ))}
            </ul>
          )}
          <p className="small muted">
            Transfer jobs delete the files; on the serving tier only once the model is not in use, and on a tier whose agent
            is away once it is back. The model can be served meanwhile. It cannot be undone in ModelHarbor
            {a.repo.startsWith("local/") ? ", and this model has no source to download them from again." : "."}
          </p>
          <div className="row note-actions">
            <button className="danger" disabled={busy} onClick={choose}>
              {busy ? "Saving…" : `Keep ${names([keep.path])}`}
            </button>
            <button disabled={busy} onClick={() => setOpen(false)}>
              Cancel
            </button>
          </div>
        </div>
      )}
      {error && <p className="small error-text">{error}</p>}
    </div>
  );
}

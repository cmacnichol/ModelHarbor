// Remove model (docs/tiering.md, "Removing a model"): the one action that deletes every copy of a
// model, its archive copy included. The service decides whether it is allowed; this shows its
// reasons, and a confirmation that names every copy and the dependencies that go with it.
import { useEffect, useState } from "react";
import { api, gb, type Artifact, type RemovalPreview } from "../api";
import { downloadAgainHref } from "../modelLink";

// The model page of its repository, at the newest commit. Download again opens it at the removed
// model's own commit and variant instead (`downloadAgainHref`). A local artifact has no source.
export const modelHref = (a: Artifact) => `#model/${a.repo}`;
const isLocal = (a: Artifact) => a.repo.startsWith("local/");

// What a removed or removing model shows instead of the control.
export function RemovedState({ artifact: a }: { artifact: Artifact }) {
  if (a.removed === "removing") {
    return (
      <p className="small warn-text">
        Being removed: {a.copies.length} cop{a.copies.length === 1 ? "y" : "ies"} left. Each copy is deleted
        by a transfer job below; the archive copy goes last. A failed job keeps its copy and waits for Retry
        in Transfers; nothing copies the model back meanwhile.
      </p>
    );
  }
  return (
    <p className="small">
      Removed from the library{a.removed_at ? ` on ${new Date(a.removed_at).toLocaleDateString()}` : ""}. Its
      alias, lock, note and tags are kept.{" "}
      {isLocal(a) ? (
        "It has no source to download from: scan a tier and import its files to bring it back."
      ) : (
        <>
          <a href={downloadAgainHref(a)}>Download again</a> to bring it back under the same alias.
        </>
      )}
    </p>
  );
}

export default function RemoveModel({ artifact: a, onRemoved }: { artifact: Artifact; onRemoved: () => void }) {
  const [preview, setPreview] = useState<RemovalPreview | null>(null);
  const [open, setOpen] = useState(false);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // The service is the authority: ask it what would go and why not, whenever the model changes.
  const signature = `${a.id}:${a.protected}:${a.in_use.length}:${a.in_use_unknown ?? ""}:${a.copies.map((c) => c.tier + c.state).join(",")}`;
  useEffect(() => {
    let live = true;
    api
      .removal(a.id)
      .then((p) => live && setPreview(p))
      .catch((e) => live && setError(e instanceof Error ? e.message : String(e)));
    return () => {
      live = false;
    };
  }, [signature]);

  async function remove() {
    if (!preview) return;
    setBusy(true);
    setError(null);
    try {
      await api.removeModel(a.id, preview.artifact);
      setOpen(false);
      onRemoved();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setBusy(false);
  }

  const refusals = preview && !preview.allowed ? preview.refusals : null;
  const refused = refusals !== null;
  const copies = preview?.going.flatMap((g) => g.copies) ?? [];
  const total = copies.reduce((n, c) => n + (c.bytes ?? 0), 0);

  return (
    <div className="remove-model">
      <strong>Remove model</strong>
      <p className="muted small">
        Deletes every copy of this model, its archive copy included. The alias, lock, note and tags stay, so Download
        again restores it.
      </p>
      {!open && (
        <button
          className="danger"
          disabled={preview === null || refused || busy}
          title={refusals ? `Refused: ${refusals.join("; ")}` : undefined}
          onClick={() => {
            setTyped("");
            setOpen(true);
          }}
        >
          Remove model…
        </button>
      )}
      {refusals && (
        <div className="small">
          <span className="muted">Not now:</span>
          <ul>
            {refusals.map((r) => (
              <li key={r}>{r}</li>
            ))}
          </ul>
        </div>
      )}
      {open && preview && preview.allowed && (
        <div className="remove-confirm" role="group" aria-label={`Remove ${preview.artifact}`}>
          <p>
            Remove <span className="mono">{preview.artifact}</span> from the library? These copies are deleted:
          </p>
          {copies.length === 0 ? (
            <p className="muted small">No copy is recorded: nothing is deleted, the model only leaves the library.</p>
          ) : (
            <table className="copies">
              <tbody>
                {preview.going.flatMap((g) =>
                  g.copies.map((c) => (
                    <tr key={`${g.label}:${c.tier}`}>
                      <td className="mono small">{g.label}</td>
                      <td>
                        {c.tier} <span className="muted small">{c.role}</span>
                      </td>
                      <td className="small">{c.state}</td>
                      <td className="num small">{gb(c.bytes)}</td>
                      <td className="mono small path">{c.path}</td>
                    </tr>
                  )),
                )}
              </tbody>
            </table>
          )}
          {preview.going.length > 1 && (
            <p className="small">
              With it go its dependencies no other model uses:{" "}
              <span className="mono">{preview.going.slice(1).map((g) => g.label).join(", ")}</span>.
            </p>
          )}
          {preview.kept.length > 0 && (
            <p className="small muted">
              Kept, because other models need them:{" "}
              {preview.kept.map((k) => `${k.label} (used by ${k.used_by.join(", ")})`).join("; ")}.
            </p>
          )}
          {preview.notes.map((n) => (
            <p key={n} className="small">
              {n}.
            </p>
          ))}
          <p className="small warn-text">
            {gb(total)} in all. The files cannot be recovered from ModelHarbor: the archive copy goes too, and
            the archive keeps no snapshots. Files another model on the same tier also lists are kept.
          </p>
          <label className="small">
            Type <span className="mono">{preview.artifact}</span> to confirm{" "}
            <input
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              aria-label={`Type ${preview.artifact} to confirm`}
              autoComplete="off"
              spellCheck={false}
            />
          </label>
          <div className="row note-actions">
            <button className="danger" disabled={busy || typed !== preview.artifact} onClick={remove}>
              {busy ? "Removing…" : "Remove model"}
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

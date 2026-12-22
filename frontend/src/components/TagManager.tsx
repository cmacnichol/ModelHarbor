// Rename or delete a tag on every model that carries it, superseded and removed ones included
// (docs/model-browser.md, "Tags"). Opened from the Tags filter.
import { useState } from "react";
import { api, type Artifact } from "../api";
import { hasTag, sameTag, tagsInUse } from "../libraryFilter";

export default function TagManager({ rows, onChanged }: {
  rows: Artifact[];
  // `to` is the name the tag has now, or null once deleted.
  onChanged: (tag: string, to: string | null) => void;
}) {
  const [open, setOpen] = useState<{ tag: string; action: "rename" | "delete" } | null>(null);
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const tags = tagsInUse(rows);
  const models = (tag: string) => {
    const n = rows.filter((a) => hasTag(a.tags, tag)).length;
    return `${n} model${n === 1 ? "" : "s"}`;
  };

  function start(tag: string, action: "rename" | "delete") {
    setOpen({ tag, action });
    setName(tag);
    setError(null);
  }

  async function run(change: () => Promise<{ tag: string | null }>, tag: string) {
    setSaving(true);
    setError(null);
    try {
      const out = await change();
      setOpen(null);
      onChanged(tag, out.tag);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setSaving(false);
  }

  const merges = (tag: string) => tags.find((t) => sameTag(t, name) && !sameTag(t, tag));
  return (
    <ul className="tag-manager small" aria-label="Tags in the library">
      {tags.map((t) => (
        <li key={t}>
          <span className="tag">{t}</span>
          {open?.tag !== t ? (
            <>
              <span className="muted">{models(t)}</span>
              <button className="link" aria-label={`Rename tag ${t}`} onClick={() => start(t, "rename")}>Rename</button>
              <button className="link" aria-label={`Delete tag ${t}`} onClick={() => start(t, "delete")}>Delete…</button>
            </>
          ) : open.action === "rename" ? (
            <form className="row" onSubmit={(e) => { e.preventDefault(); void run(() => api.renameTag(t, name), t); }}>
              <input value={name} autoFocus aria-label={`New name for tag ${t}`}
                     onChange={(e) => setName(e.target.value)} />
              <button type="submit" className="primary" disabled={saving || name.trim() === "" || name.trim() === t}>
                {merges(t) ? "Merge" : "Rename"}
              </button>
              <button type="button" disabled={saving} onClick={() => setOpen(null)}>Cancel</button>
              {merges(t) && <span className="muted">Merges {t} into {merges(t)}.</span>}
            </form>
          ) : (
            <span className="row">
              Delete this tag from {models(t)}? The models stay.
              <button disabled={saving} autoFocus onClick={() => run(() => api.deleteTag(t), t)}>Delete tag</button>
              <button disabled={saving} onClick={() => setOpen(null)}>Cancel</button>
            </span>
          )}
          {open?.tag === t && error && <span className="error-text" role="alert">{error}</span>}
        </li>
      ))}
    </ul>
  );
}

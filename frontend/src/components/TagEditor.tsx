// One artifact's tags in the Library inspector: the user adds and removes them here and
// nowhere else (CONTEXT.md, "Tag"; docs/model-browser.md, "Tags"). The service holds the
// rules (limits, one spelling per tag); this shows what it answers.
import { useState } from "react";
import { api, type Artifact } from "../api";
import { hasTag } from "../libraryFilter";

export default function TagEditor({ artifact: a, inUse, onFilter, onSaved }: {
  artifact: Artifact;
  inUse: string[]; // every tag in the library, offered while typing
  onFilter: (tag: string) => void;
  onSaved: (a: Artifact) => void; // the artifact as the service now has it
}) {
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  async function save(tags: string[]) {
    setSaving(true);
    setError(null);
    try {
      onSaved(await api.setTags(a.id, tags));
      setDraft("");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setSaving(false);
  }

  return (
    <div className="tag-editor">
      {a.tags.length > 0 && (
        <ul className="tags" aria-label={`Tags of ${a.label}`}>
          {a.tags.map((t) => (
            <li key={t} className="tag-item">
              <button className="tag" title={`Show the models tagged ${t}`} onClick={() => onFilter(t)}>{t}</button>
              {!a.superseded && (
                <button className="tag-remove" disabled={saving} title="Remove this tag from this model"
                        aria-label={`Remove tag ${t} from ${a.label}`}
                        onClick={() => save(a.tags.filter((x) => x !== t))}>×</button>
              )}
            </li>
          ))}
        </ul>
      )}
      {a.superseded ? (
        <p className="muted small">The tags of a superseded revision are read-only.</p>
      ) : (
        <form className="row" onSubmit={(e) => { e.preventDefault(); void save([...a.tags, draft]); }}>
          <input value={draft} list="tags-in-use" placeholder="Add a tag" autoComplete="off"
                 aria-label={`Add a tag to ${a.label}`}
                 onChange={(e) => { setDraft(e.target.value); setError(null); }} />
          <datalist id="tags-in-use">
            {inUse.filter((t) => !hasTag(a.tags, t)).map((t) => <option key={t} value={t} />)}
          </datalist>
          <button type="submit" disabled={saving || draft.trim() === ""}>Add</button>
        </form>
      )}
      {error && <p className="small error-text" role="alert">{error}</p>}
    </div>
  );
}

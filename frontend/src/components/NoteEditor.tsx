// The editor for one artifact's note: the user's own plain text, saved or cleared through
// PATCH /api/catalog/artifacts/<id>. Used by the Library and the model page, so both behave
// the same (CONTEXT.md, "Note"; docs/model-browser.md, "Model detail page").
import { useState } from "react";
import { api, NOTE_MAX, type Artifact } from "../api";

export interface NoteEditorProps {
  artifact: Artifact;
  onSaved: () => void; // after a save or clear succeeded; the caller reloads and closes
  onClose: () => void;
}

export default function NoteEditor({ artifact: a, onSaved, onClose }: NoteEditorProps) {
  const [draft, setDraft] = useState(a.note ?? "");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  async function save(text: string | null) {
    setSaving(true);
    setError(null);
    try {
      await api.setNote(a.id, text);
      setSaving(false);
      onSaved();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setSaving(false);
    }
  }

  if (a.superseded)
    return (
      <div className="note-editor">
        <p className="note-text">{a.note}</p>
        <p className="muted small">
          The note of a superseded revision is read-only.{" "}
          <button className="link" onClick={onClose}>Close</button>
        </p>
      </div>
    );

  const length = draft.trim().length;
  return (
    <div className="note-editor">
      <textarea
        value={draft}
        rows={4}
        autoFocus
        aria-label={`Note for ${a.label}`}
        placeholder="Your own note about this model. Plain text; only you write it."
        onChange={(e) => setDraft(e.target.value)}
      />
      <div className="row note-actions">
        <button
          className="primary"
          disabled={saving || length > NOTE_MAX || draft.trim() === (a.note ?? "")}
          onClick={() => save(draft)}
        >
          Save
        </button>
        {a.note && (
          <button disabled={saving} onClick={() => save(null)}>Clear note</button>
        )}
        <button disabled={saving} onClick={onClose}>Cancel</button>
        <span className={`small ${length > NOTE_MAX ? "error-text" : "muted"}`}>
          {length} / {NOTE_MAX}
        </span>
        {error && <span className="small error-text">{error}</span>}
      </div>
    </div>
  );
}

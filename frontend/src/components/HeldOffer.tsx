// A download or import refused because the variant's entry is held (CONTEXT.md, "Held"): says
// why, and offers Add as a new alias, which adds the other commit beside the held entry in a
// folder of its own. Shown where the user clicked Download or Import.
import { useState } from "react";
import type { HeldRefusal } from "../api";

export default function HeldOffer({
  refusal,
  busy,
  onAdd,
  onDismiss,
}: {
  refusal: HeldRefusal;
  busy: boolean;
  onAdd: (alias: string) => void;
  onDismiss: () => void;
}) {
  const [alias, setAlias] = useState(refusal.suggested_alias);
  const short = refusal.requested.slice(0, 8);
  return (
    <form
      className="held-offer"
      onSubmit={(e) => {
        e.preventDefault();
        onAdd(alias.trim());
      }}
    >
      <p className="small">
        <span className="mono">{refusal.alias}</span> is held at{" "}
        <span className="mono">{refusal.revision.slice(0, 8)}</span>: untick Hold revision in the Library to update
        it, or add <span className="mono">{short}</span> as a new alias. The new alias keeps its files in a folder of its
        own (<span className="mono">…@{short}</span>); the held model and its copies stay as they are.
      </p>
      <div className="row">
        <label>
          New alias{" "}
          <input
            value={alias}
            onChange={(e) => setAlias(e.target.value)}
            pattern="[a-z0-9][a-z0-9._\-]*"
            maxLength={100}
            required
          />
        </label>
        <button type="submit" className="primary" disabled={busy || !alias.trim()}>
          Add as a new alias
        </button>
        <button type="button" onClick={onDismiss}>
          Cancel
        </button>
      </div>
    </form>
  );
}

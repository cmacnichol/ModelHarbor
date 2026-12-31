// The confirmation of Storage replaced on the Tiers page (docs/tiering.md, "Storage that was
// replaced"): which copies are marked missing, the models with no other copy first, and what is
// copied back. The service decides whether it is allowed.
import { useEffect, useState } from "react";
import { api, gb, type LostCopy, type StorageReplacedPreview, type Tier } from "../api";
import { comesBack, noOtherCopy } from "../storageReplaced";

export default function StorageReplaced({ tier, onDone, onCancel }: {
  tier: Tier; onDone: () => void; onCancel: () => void;
}) {
  const [preview, setPreview] = useState<StorageReplacedPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function load() {
    setPreview(null);
    return api.storageReplacedPreview(tier.id).then(setPreview)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }
  useEffect(() => { void load(); }, [tier.id]);

  async function confirm() {
    if (!preview) return;
    setBusy(true);
    setError(null);
    try {
      await api.storageReplaced(tier.id, preview.tier, preview.token);
      onDone();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      await load();   // it may have changed: confirm what is shown now
      setBusy(false);
    }
  }

  const last = preview ? noOtherCopy(preview.copies) : [];
  const rest = preview ? preview.copies.filter((c) => !last.includes(c)) : [];
  const nothing = preview !== null && preview.copies.length + preview.jobs_ended.length === 0;
  const list = (copies: LostCopy[], label: string) => (
    <ul className="small lost-copies" aria-label={label}>
      {copies.map((c) => (
        <li key={c.artifact_id}>
          <span className="mono">{c.artifact}</span> · {gb(c.bytes)} · <span className="muted">{comesBack(c)}</span>
        </li>
      ))}
    </ul>
  );
  return (
    <div className="remove-confirm" role="group" aria-label={`Storage of ${tier.name} was replaced`}>
      <p className="small">
        For a drive or share that was <strong>replaced or erased</strong>, not one that is only disconnected. ModelHarbor
        marks the copies on <strong>{tier.name}</strong> as missing and puts the models back by their assignments. It
        deletes no file.
      </p>
      {!preview && !error && <p className="muted small" role="status">Looking at what is on this tier…</p>}
      {preview && !preview.allowed && (
        <div className="small" role="alert">
          Not possible now:
          <ul>{preview.refusals.map((r) => <li key={r}>{r}</li>)}</ul>
        </div>
      )}
      {preview?.allowed && nothing && <p className="small">No copy is recorded here: there is nothing to mark.</p>}
      {last.length > 0 && (
        <div>
          <p className="small warn-text">No verified copy on another tier ({last.length}):</p>
          {list(last, "Models with no other copy")}
        </div>
      )}
      {rest.length > 0 && (
        <div>
          <p className="small">{last.length > 0 ? "The others" : "Marked missing"} ({rest.length}):</p>
          {list(rest, "Other models")}
        </div>
      )}
      {preview?.allowed && !nothing && (
        <>
          {preview.jobs_ended.length > 0 && (
            <p className="small muted">Jobs that end, since their files are gone: {preview.jobs_ended.join(", ")}.</p>
          )}
          <p className="small">
            <strong>{gb(preview.bytes_back)}</strong> is copied back without a further approval, once {tier.name} has its
            tier marker again.
          </p>
        </>
      )}
      {error && <p className="small error-text" role="alert">{error}</p>}
      <div className="row note-actions">
        {preview?.allowed && !nothing && (
          <button className="danger" disabled={busy} onClick={confirm}>
            {busy ? "Marking…" : "Mark copies missing"}
          </button>
        )}
        <button disabled={busy} onClick={onCancel}>{preview?.allowed && !nothing ? "Cancel" : "Close"}</button>
      </div>
    </div>
  );
}

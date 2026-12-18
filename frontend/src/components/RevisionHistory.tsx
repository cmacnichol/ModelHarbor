import { useEffect, useState } from "react";
import { api, type Artifact, type RevisionEntry } from "../api";

export default function RevisionHistory({ artifact }: { artifact: Artifact }) {
  const [open, setOpen] = useState(false);
  const [rows, setRows] = useState<RevisionEntry[] | null>(null);
  const [error, setError] = useState(false);

  useEffect(() => {
    if (!open) return;
    let active = true;
    setError(false);
    setRows(null);
    api.revisionHistory(artifact.id).then(
      (entries) => { if (active) setRows(entries); },
      () => { if (active) setError(true); },
    );
    return () => { active = false; };
  }, [open, artifact.id, artifact.revision, artifact.superseded_by]);

  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>Update history for {artifact.alias}</summary>
      {error ? <p role="alert">Could not load update history. Reopen to retry.</p> :
        !rows ? <p role="status">Loading history…</p> :
        <RevisionRows rows={rows} />}
    </details>
  );
}

export function RevisionRows({ rows }: { rows: RevisionEntry[] }) {
  return rows.map(({ revision, became_current }, index) => (
    <p key={index} className="small">
      {index === 0 && <strong>Current · </strong>}
      {became_current ? (
        <time dateTime={became_current}>{new Date(became_current).toLocaleString()}</time>
      ) : "Date unknown"}
      <br />
      <code style={{ overflowWrap: "anywhere" }}>{revision || "Commit unknown"}</code>
    </p>
  ));
}

// Download one variant: choose the alias, the tier it lands on and its tier assignment, then
// follow the download job (docs/model-browser.md, "Download").
import { useEffect, useRef, useState } from "react";
import {
  api,
  gb,
  heldRefusal,
  type Artifact,
  type CodecInfo,
  type DownloadOptions,
  type HeldRefusal,
  type Job,
  type OtherFile,
  type Variant,
} from "../api";
import HeldOffer from "../components/HeldOffer";
import { draftText } from "../draftText";
import { addedText } from "../separateFiles";

const OPEN = ["queued", "running", "cancelling"];

export default function DownloadPanel({
  variant,
  table,
  projector,
  existing,
  lacks,
  onChanged,
}: {
  variant: Variant; // a split build: with its chosen table (variantTable.ts)
  table?: string | null; // a split build: the path of the table chosen for it
  projector?: string | null; // the vision projector to ask for (projectorChoice.ts)
  existing: Artifact | undefined; // this variant's registry entry, when it has one
  lacks: OtherFile[]; // the model files Download brings that the entry does not have
  onChanged: () => void; // the catalog changed: reload the library box
}) {
  const [options, setOptions] = useState<DownloadOptions | null>(null);
  const [alias, setAlias] = useState("");
  const [tierId, setTierId] = useState<number | null>(null);
  const [assignment, setAssignment] = useState<string>("automatic");
  // Whether the user changed "Then keep it on". Only then is an assignment sent: a value
  // the panel preselected never changes an existing artifact's assignment.
  const [chosen, setChosen] = useState(false);
  const [personal, setPersonal] = useState(false);
  const [job, setJob] = useState<Job | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [draft, setDraft] = useState<string | null>(null); // what the last click did about a Splash draft
  const [codec, setCodec] = useState<CodecInfo | null>(null); // what a speech model is served with
  const [codecPath, setCodecPath] = useState("");
  const [codecSaid, setCodecSaid] = useState<string | null>(null); // what the last click did about it
  const [adding, setAdding] = useState(false); // the last click added model files to the copies
  const [held, setHeld] = useState<HeldRefusal | null>(null); // the last click met a held entry
  const [busy, setBusy] = useState(false);
  const artifactId = useRef<number | null>(null);
  const lastState = useRef<string | null>(null); // the job state last seen, to notice it finishing

  // Find this artifact's newest listed download job, so a download started earlier shows here
  // too. A finished one leaves the list in time; an older one that failed on another tier stays.
  async function refreshJob() {
    if (artifactId.current === null) return;
    const all = await api.jobs();
    const mine = all.jobs.find((j) => j.op === "download" && j.artifact_id === artifactId.current);
    const before = lastState.current;
    lastState.current = mine?.state ?? null;
    setJob(mine ?? null);
    if (before && mine && OPEN.includes(before) && !OPEN.includes(mine.state)) onChanged();
  }

  useEffect(() => {
    setJob(null);
    setError(null);
    setHeld(null);
    setDraft(null);
    setCodecSaid(null);
    setAdding(false);
    artifactId.current = existing?.id ?? null;
    setAlias(existing?.alias ?? "");
    setAssignment(existing?.assigned_tier_id ? String(existing.assigned_tier_id) : "automatic");
    setChosen(false);
    setPersonal(existing?.personal_use ?? false);
    api
      .downloadOptions(variant.repo, variant.quantization)
      .then((o) => {
        setOptions(o);
        setTierId((old) => (old !== null && o.tiers.some((t) => t.id === old) ? old : o.default_tier_id));
        if (!existing) setAlias(o.alias);
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
    refreshJob().catch(() => undefined);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [variant.id, existing?.id]);

  // An entry with a codec linked keeps it: the service then reports no need on the entry.
  const architecture = variant.needs === "codec" && !(existing && !existing.needs && existing.dependencies.length > 0)
    ? variant.architecture : null;
  useEffect(() => {
    let current = true;
    setCodec(null);
    setCodecPath("");
    if (architecture) {
      api.codecFor(architecture).then(
        (c) => {
          if (!current) return;
          setCodec(c);
          setCodecPath(c.choices.find((x) => x.default)?.path ?? "");
        },
        (e) => current && setCodecSaid(`Its codec could not be looked up: ${e instanceof Error ? e.message : String(e)}`),
      );
    }
    return () => { current = false; };
  }, [architecture, variant.id]);

  const open = job !== null && OPEN.includes(job.state);
  useEffect(() => {
    if (!open) return;
    const timer = setInterval(() => refreshJob().catch(() => undefined), 2000);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  async function act(fn: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    setHeld(null);
    try {
      await fn();
      await refreshJob();
      onChanged();
    } catch (e) {
      const refusal = heldRefusal(e);
      if (refusal) setHeld(refusal);
      else setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  // `newAlias`: Add as a new alias, after a click met a held entry.
  const start = (newAlias?: string) =>
    act(async () => {
      const out = await api.startDownload({
        repo: variant.repo,
        variant: variant.key,
        revision: variant.revision,
        alias: newAlias ?? (alias || null),
        tier_id: tierId,
        assignment: !chosen ? null : assignment === "automatic" ? "automatic" : Number(assignment),
        personal_use: personal,
        new_alias: newAlias !== undefined,
        table: table ?? null,
        projector: projector ?? null,
        codec: codecPath || null,
      });
      artifactId.current = out.artifact.id;
      lastState.current = out.job.state;
      setJob(out.job);
      setAdding(out.job.op === "repair");
      setDraft(out.draft ? draftText(out.draft) : null);
      setCodecSaid(out.codec ? draftText(out.codec, "codec") : null);
    });

  if (!options) return error ? <div className="error">{error}</div> : <div className="muted small">Loading tiers…</div>;
  if (options.tiers.length === 0)
    return <p className="muted small">Add a serving or ready tier on the Tiers page to download.</p>;

  const tier = options.tiers.find((t) => t.id === tierId) ?? options.tiers[0];
  // The entry's copy counts as "already there" only for the variant's own commit. Another
  // commit goes to the service: it supersedes, or, for a held entry, is refused with the
  // Add as a new alias offer.
  const sameCommit = !variant.revision || !existing?.revision || existing.revision === variant.revision;
  const heldElsewhere = !!existing?.held && !sameCommit;
  // Another commit of an entry that is not held or removed supersedes it: the download is an
  // update, and replaces the older revision in place on each tier it reaches.
  const updating = !!existing && !sameCommit && !existing.held && !existing.removed;
  const oldCopies = updating ? existing.copies.filter((c) => c.state === "verified").map((c) => c.tier) : [];
  const have = sameCommit
    ? existing?.copies.find((c) => c.tier === tier.name && c.state === "verified")
    : undefined;
  // Every copy of an entry at this commit gets the model files it lacks, whatever tier is chosen.
  const verified = existing?.copies.filter((c) => c.state === "verified").map((c) => c.tier) ?? [];
  const added = existing && !heldElsewhere ? addedText(lacks, existing.alias, sameCommit ? verified : null, gb) : "";
  const tooBig = tier.free_bytes !== null && variant.total_bytes > tier.free_bytes;
  const archive = options.tiers.find((t) => t.role === "archive");
  // A download straight to the archive tier starts a model that is not in the library yet
  // retired there (the service does the same when no assignment is sent). A model that
  // already has a verified copy keeps its assignment unless the user changes it.
  const isNew = !existing?.copies.some((c) => c.state === "verified");
  const current = existing?.assigned_tier_id ? String(existing.assigned_tier_id) : "automatic";
  const chooseTier = (id: number) => {
    const next = options.tiers.find((t) => t.id === id);
    if (!chosen) setAssignment(next?.role === "archive" && isNew ? String(id) : current);
    setTierId(id);
  };
  // Update approves the copies too: once the download verifies, the new revision replaces the
  // older one on every other tier that holds it (docs/tiering.md, "Applying an update").
  const replaced = oldCopies.filter((t) => t !== tier.name);
  const percent = job && job.bytes_total > 0 ? Math.floor((100 * job.bytes_done) / job.bytes_total) : 0;

  return (
    <div className="download">
      {!open && (
        <form
          className="tier-form"
          onSubmit={(e) => {
            e.preventDefault();
            start();
          }}
        >
          <label>
            Alias
            <input
              value={alias}
              onChange={(e) => setAlias(e.target.value)}
              readOnly={!!existing}
              title={existing ? "This variant is already in the registry under this alias" : undefined}
              pattern="[a-z0-9][a-z0-9._\-]*"
              maxLength={100}
              required
            />
          </label>
          <label>
            Download to
            <select value={tier.id} onChange={(e) => chooseTier(Number(e.target.value))}>
              {options.tiers.map((t) => (
                <option key={t.id} value={t.id}>
                  Tier {t.level} · {t.name}
                  {t.role === "archive" ? " (archive)" : ""}
                  {t.id === options.default_tier_id ? " (default)" : ""}
                </option>
              ))}
            </select>
          </label>
          <label>
            Then keep it on
            <select
              value={assignment}
              onChange={(e) => {
                setAssignment(e.target.value);
                setChosen(true);
              }}
            >
              <option value="automatic">Automatic</option>
              {options.tiers.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name}
                </option>
              ))}
            </select>
          </label>
          <label className="check">
            <input type="checkbox" checked={personal} onChange={(e) => setPersonal(e.target.checked)} />
            Personal-use licence (local-only routes)
          </label>
          <p className="small muted wide">
            {gb(have && added ? lacks.reduce((sum, f) => sum + f.size, 0) : variant.total_bytes)} to <span className="mono">{tier.name}</span>
            {tier.free_bytes !== null && ` · ${gb(Math.max(tier.free_bytes, 0))} ${tier.role === "archive" ? "left on it (its budget, and the free space an agent reports)" : "free under its budget"}`}
            {assignment !== "automatic" && Number(assignment) !== tier.id && " · copied to the assigned tier once verified"}
            {archive && tier.id !== archive.id && (
              <> · then copied to <span className="mono">{archive.name}</span>, the archive tier; usable before that copy is done</>
            )}
          </p>
          {codec?.library && (
            <p className="small muted wide">
              Served with the codec <span className="mono">{codec.library}</span>, which the library has: Download links it.
            </p>
          )}
          {codec && codec.choices.length > 0 && (
            <label className="wide">
              Its codec, downloaded with it
              <select value={codecPath} onChange={(e) => setCodecPath(e.target.value)}>
                {codecPath === "" && <option value="">Choose a codec…</option>}
                {codec.choices.map((c) => (
                  <option key={c.path} value={c.path}>
                    {c.path} · {gb(c.bytes)}{c.default ? " (default)" : ""}
                  </option>
                ))}
              </select>
              <span className="small muted">From {codec.repo}, stored once for all models that use it.</span>
            </label>
          )}
          {added && <p className="small warn-text wide">{added}</p>}
          {tooBig && !have && (
            <p className="small warn-text wide">
              {oldCopies.includes(tier.name)
                ? "This does not fit the tier's budget as a whole. The download will wait unless the files that changed fit."
                : "This does not fit the tier's budget. The download will wait until there is room."}
            </p>
          )}
          {heldElsewhere && existing?.revision && variant.revision && (
            <p className="small muted wide">
              <span className="mono">{existing.alias}</span> is held at{" "}
              <span className="mono">{existing.revision.slice(0, 8)}</span>: this commit (
              <span className="mono">{variant.revision.slice(0, 8)}</span>) is not downloaded over it. Download offers to
              add it as a new alias instead.
            </p>
          )}
          {updating && existing?.revision && variant.revision && (
            <p className="small muted wide">
              This updates <span className="mono">{existing.alias}</span> from{" "}
              <span className="mono">{existing.revision.slice(0, 8)}</span> to{" "}
              <span className="mono">{variant.revision.slice(0, 8)}</span>: it downloads to{" "}
              <span className="mono">{tier.name}</span>
              {replaced.length > 0 ? (
                <>
                  , and once it verifies the new revision replaces the older one on every other tier that holds it (
                  <span className="mono">{replaced.join(", ")}</span>), each waiting while the model is in use.
                </>
              ) : (
                "; once it verifies it replaces the older revision there."
              )}
              {existing.in_use.length > 0 && " It is in use now, so the replacements wait until nothing points to it."}{" "}
              To keep this revision, tick Hold revision in the Library first.
            </p>
          )}
          {!tier.has_agent && (
            <p className="small warn-text wide">
              No agent serves <span className="mono">{tier.host}</span> yet. The download will wait in the queue.
            </p>
          )}
          <div className="row wide">
            <button type="submit" className="primary" disabled={busy || (!!have && !added)}>
              {have && !added ? `Already on ${tier.name}` : busy ? "Starting…" : updating ? "Update" : "Download"}
            </button>
          </div>
        </form>
      )}

      {job && job.state !== "done" && (
        <div className="download-job">
          <div className="row">
            <span className={`op job-${job.state}`}>{job.state}</span>
            <span>
              to <span className="mono">{job.tier}</span> · {gb(job.bytes_done)} of {gb(job.bytes_total)}
              {job.state === "running" && ` · ${percent}%`}
            </span>
            {job.state !== "cancelled" && job.state !== "cancelling" && (
              <button disabled={busy} onClick={() => act(() => api.cancelJob(job.id))}>
                Cancel
              </button>
            )}
            {job.state === "failed" && (
              <button disabled={busy} onClick={() => act(() => api.retryJob(job.id))}>
                Retry
              </button>
            )}
          </div>
          {open && (
            <div className="bar" role="progressbar" aria-valuenow={percent} aria-valuemin={0} aria-valuemax={100}>
              <div className="fill" style={{ width: `${percent}%` }} />
            </div>
          )}
          {job.state === "queued" && !job.agent && (job.waits_for || !job.has_agent) && (
            <p className="small muted">{job.waits_for ?? "Waiting: no agent works on that tier yet."}</p>
          )}
          {job.agent && (
            <p className="small muted">Run by {job.agent === "local" ? "the local agent" : job.agent}.</p>
          )}
          {job.detail && <p className={`small ${job.state === "failed" ? "error" : "muted"}`}>{job.detail}</p>}
        </div>
      )}
      {job?.state === "done" && (
        <p className="note">
          Downloaded to <span className="mono">{job.tier}</span> and verified.
        </p>
      )}
      {adding && <p className="note">The model files are being added to every copy; the Library shows when it is done.</p>}
      {draft && <p className="small muted">{draft}</p>}
      {codecSaid && <p className="small muted">{codecSaid}</p>}
      {held && (
        <HeldOffer
          key={held.requested}
          refusal={held}
          busy={busy}
          onAdd={(name) => start(name)}
          onDismiss={() => setHeld(null)}
        />
      )}
      {error && <div className="error">{error}</div>}
    </div>
  );
}

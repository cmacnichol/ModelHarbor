// Found on disk: model files a scan found on a tier that no copy record covers. Importing
// one adds it to the registry; an agent hashes the files where they are and then moves them
// into the library folder layout on the same tier.
import { useEffect, useState } from "react";
import HeldOffer from "../components/HeldOffer";
import VariantPicker from "../components/VariantPicker";
import {
  api,
  gb,
  heldRefusal,
  type FoundModel,
  type HeldRefusal,
  type ImportRequest,
  type ModelDetail,
  type ModelSummary,
  type Scan,
  type Tier,
  type Variant,
} from "../api";

const CONFIDENCE: Record<string, string> = {
  likely: "names and sizes agree",
  repository: "repository only",
  none: "no match",
};

const OPEN_KEY = "modelharbor.foundPanel.open";

export default function FoundPanel({ tiers, onChange }: { tiers: Tier[]; onChange: () => void }) {
  const [found, setFound] = useState<FoundModel[]>([]);
  const [scans, setScans] = useState<Scan[]>([]);
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [editing, setEditing] = useState<number | null>(null);
  const [settingMatch, setSettingMatch] = useState(false);
  const [alias, setAlias] = useState("");
  // An import as a local artifact: its name and quantization, from the GGUF header if any.
  const [localName, setLocalName] = useState("");
  const [localQuant, setLocalQuant] = useState("");
  // Choices for the artifact an import adds: one found model's, and the selected rows'.
  const [assignment, setAssignment] = useState("automatic");
  const [personal, setPersonal] = useState(false);
  const [protect, setProtect] = useState(false);
  const [bulkAssignment, setBulkAssignment] = useState("default");
  const [bulkPersonal, setBulkPersonal] = useState(false);
  const [bulkProtect, setBulkProtect] = useState(false);
  const [showIgnored, setShowIgnored] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  // An import that met a held registry entry: offered as a new alias at that row.
  const [heldFor, setHeldFor] = useState<{ id: number; refusal: HeldRefusal } | null>(null);
  const [scanTier, setScanTier] = useState<number | "all" | null>(null);
  // Closed unless the user left it open last time.
  const [open, setOpen] = useState(() => localStorage.getItem(OPEN_KEY) === "1");

  const load = () => {
    api.found().then(setFound).catch(() => setFound([]));
    api.scans().then(setScans).catch(() => setScans([]));
  };
  useEffect(load, []);

  // The newest scan of each tier; older ones are history.
  const latest = new Map<number, Scan>();
  for (const s of scans) if (!latest.has(s.tier_id)) latest.set(s.tier_id, s);
  const busy =
    [...latest.values()].some((s) => s.state === "queued" || s.state === "running") ||
    found.some(
      (f) =>
        f.state === "importing" ||
        (f.state === "new" && (f.match === null || f.hash_check?.state === "searching")),
    );
  useEffect(() => {
    if (!busy) return;
    const timer = setInterval(() => {
      load();
      onChange();
    }, 3000);
    return () => clearInterval(timer);
  }, [busy]);

  // `foundId`: an import of that found model, whose held refusal is shown at its row.
  async function run(action: Promise<unknown>, foundId?: number): Promise<boolean> {
    setNote(null);
    let ok = true;
    try {
      const out = await action;
      const warning = (out as { warning?: string | null } | undefined)?.warning;
      if (warning) setNote(warning);
      if (foundId !== undefined) setHeldFor(null);
    } catch (e) {
      const refusal = heldRefusal(e);
      if (refusal && foundId !== undefined) setHeldFor({ id: foundId, refusal });
      else setNote(e instanceof Error ? e.message : String(e));
      ok = false;
    }
    load();
    onChange();
    return ok;
  }

  async function importPicked() {
    setNote(null);
    try {
      const out = await api.importFoundMany([...picked], {
        ...(bulkAssignment === "default" ? {} : { assignment: toAssignment(bulkAssignment) }),
        ...(bulkPersonal ? { personal_use: true } : {}),
        ...(bulkProtect ? { protected: true } : {}),
      });
      const failed = out.filter((i) => !i.ok);
      setNote(
        `Importing ${out.length - failed.length}` +
          (failed.length ? `; not imported: ${failed.map((i) => i.error).join("; ")}` : ""),
      );
      setPicked(new Set());
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    }
    load();
    onChange();
  }

  function edit(f: FoundModel) {
    setEditing(editing === f.id ? null : f.id);
    setSettingMatch(false);
    setAlias("");
    setLocalName(f.local_name);
    setLocalQuant(f.local_quantization ?? "");
    // What an import does when nothing is chosen: automatic, or the archive tier it is on.
    const on = tiers.find((t) => t.id === f.tier_id);
    setAssignment(on?.role === "archive" ? String(on.id) : "automatic");
    setPersonal(false);
    setProtect(false);
  }

  const toAssignment = (value: string): number | "automatic" => (value === "automatic" ? "automatic" : Number(value));
  // An artifact already in the registry keeps its assignment and flags, so none are sent.
  const choices = (): ImportRequest => ({
    assignment: toAssignment(assignment),
    personal_use: personal,
    protected: protect,
  });

  const toggle = (id: number) => {
    const next = new Set(picked);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setPicked(next);
  };

  // The storage to scan: the user's choice while that tier exists, else the first tier.
  const target: number | "all" | null =
    scanTier === "all" && tiers.length > 1
      ? "all"
      : (tiers.find((t) => t.id === scanTier)?.id ?? tiers[0]?.id ?? null);

  // Only the tier's agent (a host agent, or the local agent) reads or changes its files. A scan
  // only reads, so a tier its agent has read-only can be scanned (can_scan); an import writes.
  const agentOn = (tierId: number) => tiers.find((t) => t.id === tierId)?.has_agent ?? false;
  const scanOn = (tierId: number) => tiers.find((t) => t.id === tierId)?.can_scan ?? false;
  const canScan = target === "all" ? tiers.some((t) => t.can_scan) : target !== null && scanOn(target);
  const noAgent = tiers.filter((t) => !t.can_scan && (target === "all" || t.id === target));

  const shown = found.filter((f) => f.state === "new" || f.state === "importing" || (showIgnored && f.state === "ignored"));
  const ignored = found.filter((f) => f.state === "ignored").length;
  const columns = 6;

  // What the closed section still says: models waiting for a decision, and scans under way.
  const waitingCount = found.filter((f) => f.state === "new").length;
  const importing = found.filter((f) => f.state === "importing").length;
  const scanning = [...latest.values()].filter((s) => s.state === "queued" || s.state === "running").length;
  const status = [
    waitingCount > 0 && `${waitingCount} found`,
    importing > 0 && `${importing} importing`,
    scanning > 0 && "scanning…",
  ].filter(Boolean);

  return (
    <details
      className="found-panel"
      open={open}
      onToggle={(e) => {
        const next = (e.currentTarget as HTMLDetailsElement).open;
        setOpen(next);
        localStorage.setItem(OPEN_KEY, next ? "1" : "0");
      }}
    >
      <summary>
        <h3>Found on disk</h3>
        <span className="muted small">{status.length > 0 ? status.join(" · ") : "Scan storage for models the Library does not know"}</span>
      </summary>
      <div className="row toolbar">
        <label>
          Storage{" "}
          <select
            value={target === "all" ? "all" : (target ?? "")}
            onChange={(e) => setScanTier(e.target.value === "all" ? "all" : Number(e.target.value))}
          >
            {tiers.map((t) => {
              const waiting = found.filter((f) => f.tier_id === t.id && f.state === "new").length;
              return (
                <option key={t.id} value={t.id}>
                  {t.name}
                  {waiting > 0 ? ` (${waiting} found)` : ""}
                </option>
              );
            })}
            {tiers.length > 1 && <option value="all">All storage</option>}
          </select>
        </label>
        <button
          disabled={!canScan}
          title={
            canScan
              ? "List the model files on the selected storage that the Library does not know. A scan changes no file."
              : "No agent can work on this storage now, so nothing can scan it."
          }
          onClick={() => run(api.scan(target === "all" ? null : target))}
        >
          Scan
        </button>
        {picked.size > 0 && (
          <>
            <label title="For the artifacts this adds. One already in the registry keeps its assignment.">
              Keep them on{" "}
              <select value={bulkAssignment} onChange={(e) => setBulkAssignment(e.target.value)}>
                <option value="default">Default</option>
                <option value="automatic">Automatic</option>
                {tiers.map((t) => (
                  <option key={t.id} value={t.id}>
                    {t.name}
                  </option>
                ))}
              </select>
            </label>
            <label className="check">
              <input type="checkbox" checked={bulkPersonal} onChange={(e) => setBulkPersonal(e.target.checked)} />
              Personal use only
            </label>
            <label className="check" title="Cannot be downloaded again: it will not be removed from the library while this is set">
              <input type="checkbox" checked={bulkProtect} onChange={(e) => setBulkProtect(e.target.checked)} />
              Protected
            </label>
            <button className="primary" onClick={importPicked}>
              Import {picked.size} selected
            </button>
          </>
        )}
      </div>
      {note && <div className="note">{note}</div>}
      {noAgent.length > 0 && (
        <p className="muted small">
          No agent can work on {noAgent.map((t) => t.name).join(", ")} now: scans and imports there wait,
          and each says which agent it waits for. Choose the tier's agent on the Tiers page, or tick{" "}
          <em>Local agent</em> for a tier whose path this service reaches.
        </p>
      )}
      {[...latest.values()]
        // A finished scan shows only when it says something: found models it did not record.
        .filter((s) => s.state !== "cancelled" && (s.state !== "done" || s.detail))
        .map((s) => (
          <p key={s.id} className="muted small">
            {s.tier}:{" "}
            {s.state === "failed"
              ? `the scan failed: ${s.detail}`
              : s.state === "done"
                ? `the scan finished; ${s.detail}`
                : s.state === "waiting"
                  ? (s.detail ?? "the scan waits for the tier's agent")
                  : s.state === "running"
                    ? "scanning…"
                    : "queued…"}{" "}
            {s.state !== "failed" && s.state !== "done" && <button onClick={() => run(api.cancelScan(s.id))}>Cancel scan</button>}
          </p>
        ))}
      {shown.length > 0 && (
        <table className="library">
          <thead>
            <tr>
              <th></th>
              <th>Tier and folder</th>
              <th>Format</th>
              <th className="num">Size</th>
              <th>Match</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {shown.map((f) => {
              const m = f.match;
              const hasAgent = agentOn(f.tier_id);
              const ready = f.state === "new" && m?.confidence === "likely" && hasAgent && !f.filename_problem;
              return (
                <>
                  <tr key={f.id}>
                    <td>
                      {ready && (
                        <input
                          type="checkbox"
                          aria-label={`Select ${f.display_path || f.files[0]?.path}`}
                          checked={picked.has(f.id)}
                          onChange={() => toggle(f.id)}
                        />
                      )}
                    </td>
                    <td className="small">
                      {f.tier} · <span className="mono">{f.display_path || "(the tier's model folder)"}</span>
                      <div className="muted">{f.files.map((x) => x.path).join(", ")}</div>
                    </td>
                    <td>
                      {f.format}
                      {f.quantization && <span className="muted"> · {f.quantization}</span>}
                      {f.hint && (f.hint.name || f.hint.file_type) && (
                        <div className="muted small" title="What the file's GGUF header says it is: a hint for the match, not proof">
                          {f.hint.name ?? f.hint.basename}
                          {(f.hint.name ?? f.hint.basename) && f.hint.file_type && " · "}
                          {f.hint.file_type}
                          {f.hint.quantized_by && ` · by ${f.hint.quantized_by}`}
                        </div>
                      )}
                    </td>
                    <td className="num">{gb(f.total_bytes)}</td>
                    <td className="small">
                      {f.state === "importing" ? (
                        <span className="muted">importing…</span>
                      ) : m === null ? (
                        <span className="muted">matching…</span>
                      ) : (
                        <span title={m.reason}>
                          {m.repo ?? "—"}
                          {m.revision && <span className="mono muted"> @{m.revision.slice(0, 8)}</span>}{" "}
                          <span className={`badge ${m.confidence === "likely" ? "lib" : "warn"}`}>
                            {m.by_hash ? "hashes agree" : (CONFIDENCE[m.confidence] ?? m.confidence)}
                          </span>
                          {m.alias && <span className="muted"> · in the registry as {m.alias}</span>}
                        </span>
                      )}
                      {m?.confidence === "repository" && !f.hash_check && (
                        <div className="warn-text small">{m.reason}</div>
                      )}
                      {f.filename_problem && (
                        <div className="warn-text small">Cannot import — {f.filename_problem}</div>
                      )}
                      {f.state === "new" && f.import_error && (
                        <div className="error small">The last import failed: {f.import_error}</div>
                      )}
                      {f.state === "new" && f.hash_check && (
                        <HashCheckNote
                          found={f}
                          onUse={(c) => run(api.matchFound(f.id, c))}
                          onSearch={() => run(api.hashCheckFound(f.id))}
                        />
                      )}
                    </td>
                    <td>
                      {f.state === "new" && (
                        <>
                          {ready && (
                            <button className="primary" onClick={() => run(api.importFound(f.id, {}), f.id)}>
                              Import
                            </button>
                          )}
                          {!hasAgent && <span className="muted small">no agent on that host </span>}
                          <button disabled={!!f.filename_problem} onClick={() => edit(f)}>
                            {editing === f.id ? "Close" : "Options"}
                          </button>
                          <button onClick={() => run(api.ignoreFound(f.id))}>Ignore</button>
                        </>
                      )}
                      {f.state === "ignored" && <button onClick={() => run(api.restoreFound(f.id))}>Restore</button>}
                    </td>
                  </tr>
                  {heldFor?.id === f.id && f.state === "new" && (
                    <tr key={`${f.id}-held`}>
                      <td></td>
                      <td colSpan={columns - 1}>
                        <HeldOffer
                          key={heldFor.refusal.requested}
                          refusal={heldFor.refusal}
                          busy={false}
                          onAdd={(name) =>
                            run(
                              api.importFound(f.id, {
                                ...(editing === f.id ? choices() : {}),
                                alias: name,
                                new_alias: true,
                              }),
                              f.id,
                            )
                          }
                          onDismiss={() => setHeldFor(null)}
                        />
                      </td>
                    </tr>
                  )}
                  {editing === f.id && f.state === "new" && (
                    <tr key={`${f.id}-edit`}>
                      <td></td>
                      <td colSpan={columns - 1} className="small">
                        <div className="row">
                          <button aria-expanded={settingMatch} onClick={() => setSettingMatch(!settingMatch)}>
                            {settingMatch ? "Close Set match" : "Set match"}
                          </button>
                          <button onClick={() => run(api.matchFound(f.id, {}))}>Match again</button>
                        </div>
                        {settingMatch && (
                          <MatchEditor
                            found={f}
                            onConfirm={(body) =>
                              run(api.matchFound(f.id, body)).then((ok) => ok && setSettingMatch(false))
                            }
                          />
                        )}
                        {m && m.confidence !== "none" && f.candidates.length > 1 && (
                          <div className="muted">
                            Other candidates:{" "}
                            {f.candidates.slice(1).map((c) => (
                              <button key={c.repo} onClick={() => run(api.matchFound(f.id, { repo: c.repo, variant: c.variant }))}>
                                {c.repo}
                              </button>
                            ))}
                          </div>
                        )}
                        <div className="row">
                          <input
                            aria-label="Alias"
                            placeholder="alias (optional)"
                            value={alias}
                            onChange={(e) => setAlias(e.target.value)}
                          />
                          <label>
                            Keep it on{" "}
                            <select value={assignment} onChange={(e) => setAssignment(e.target.value)}>
                              <option value="automatic">Automatic</option>
                              {tiers.map((t) => (
                                <option key={t.id} value={t.id}>
                                  {t.name}
                                  {t.id === f.tier_id ? " (where it is)" : ""}
                                </option>
                              ))}
                            </select>
                          </label>
                          <label className="check" title="Its licence permits only private use: route it only to local-only gateway routes">
                            <input type="checkbox" checked={personal} onChange={(e) => setPersonal(e.target.checked)} />
                            Personal use only
                          </label>
                          <label className="check" title="Cannot be downloaded again: it will not be removed from the library while this is set">
                            <input type="checkbox" checked={protect} onChange={(e) => setProtect(e.target.checked)} />
                            Protected
                          </label>
                        </div>
                        <div className="row">
                          <input
                            aria-label="Local artifact name"
                            title="A local artifact's name: its repository is local/<name>"
                            placeholder="name"
                            value={localName}
                            onChange={(e) => setLocalName(e.target.value)}
                          />
                          <input
                            aria-label="Local artifact quantization"
                            placeholder="quantization"
                            value={localQuant}
                            onChange={(e) => setLocalQuant(e.target.value)}
                          />
                          {ready && (
                            <button
                              className="primary"
                              onClick={() =>
                                run(api.importFound(f.id, m?.alias ? {} : { ...choices(), alias: alias || null }), f.id)
                              }
                            >
                              Import as {m?.alias ?? (alias || "suggested alias")}
                            </button>
                          )}
                          <button
                            disabled={!hasAgent}
                            title="No source: the files' own hashes become its lock, and it cannot be downloaded again"
                            onClick={() =>
                              run(
                                api.importFound(f.id, {
                                  ...choices(),
                                  local: true,
                                  alias: alias || null,
                                  name: localName.trim() || null,
                                  quantization: localQuant.trim() || null,
                                }),
                              )
                            }
                          >
                            Import as a local artifact
                          </button>
                        </div>
                        {m?.license && <div className="muted">Licence at the source: {m.license}</div>}
                        {m?.alias && (
                          <div className="muted">
                            {m.alias} is already in the registry and keeps its assignment and flags; the choices
                            above apply only to an import as a local artifact.
                          </div>
                        )}
                        {m && <div className="muted">{m.reason}</div>}
                      </td>
                    </tr>
                  )}
                </>
              );
            })}
          </tbody>
        </table>
      )}
      <p className="muted small">
        An agent on the tier's host scans it: the scan lists model files the Library does not know and changes nothing. Importing
        adds the model to the registry; its files are hashed where they are and, when they agree with the
        source, moved into the library folder on the same tier.{" "}
        {ignored > 0 && (
          <button onClick={() => setShowIgnored(!showIgnored)}>
            {showIgnored ? "Hide" : "Show"} {ignored} ignored
          </button>
        )}
      </p>
    </details>
  );
}

// After an import failed because the files' hashes disagreed with the matched commit: what the
// search for the commit they came from has found, and the next step. Import stays a click.
function HashCheckNote({
  found,
  onUse,
  onSearch,
}: {
  found: FoundModel;
  onUse: (c: { repo: string; variant: string | null; revision: string }) => void;
  onSearch: () => void;
}) {
  const h = found.hash_check!;
  const failed = h.failed ? ` @${h.failed.slice(0, 8)}` : "";
  if (h.state === "searching")
    return (
      <div className="muted">
        The import's hashes disagreed with {h.repo}
        {failed}; looking for the commit these files came from…
      </div>
    );
  if (h.state === "error")
    return (
      <div className="warn-text">
        Could not look for the commit these files came from: {h.reason}{" "}
        <button onClick={onSearch}>Search again</button>
      </div>
    );
  if (h.state === "none")
    return (
      <div className="warn-text">
        {h.unchecked > 0
          ? // The source lists no sha256 for these files at some commits: the reason says how many.
            `The import's hashes disagreed with ${h.repo}${failed}; ${h.reason}.`
          : `The import's hashes agree with no commit of ${h.repo} checked.`}{" "}
        Set the match by hand, or import the files as a local artifact (Options).
      </div>
    );
  // Found. A match the user set by hand is not replaced: the commit is offered beside it.
  if (!h.repo || !h.revision || found.match?.revision === h.revision) return null;
  return (
    <div className="muted">
      Hashes agree with {h.repo} <span className="mono">@{h.revision.slice(0, 8)}</span>, not with the match set by
      hand.{" "}
      <button onClick={() => onUse({ repo: h.repo!, variant: h.variant, revision: h.revision! })}>
        Use this commit
      </button>
    </div>
  );
}

// The picker previews weight sizes. The service checks the full file list on Set match.
const WEIGHT = /\.(safetensors|bin|gguf|npz|pt|pth|onnx)$/i;

type Agreement = { state: "all" | "some" | "none"; agree: number; of: number };

// How a variant's weight files compare with the files found on disk, by size only: a match
// set by hand accepts a renamed file of the right size.
function agreement(found: FoundModel, v: Variant): Agreement {
  const want = [...v.files, ...v.dependencies].filter((x) => WEIGHT.test(x.path));
  const sizes = new Set(found.files.map((x) => x.size));
  const agree = want.filter((x) => x.size != null && sizes.has(x.size)).length;
  const state = want.length > 0 && agree === want.length ? "all" : agree > 0 ? "some" : "none";
  return { state, agree, of: want.length };
}

const AGREEMENT_BADGE: Record<Agreement["state"], { className: string; text: (a: Agreement) => string }> = {
  all: { className: "badge lib", text: () => "sizes agree" },
  some: { className: "badge warn", text: (a) => `${a.agree} of ${a.of} sizes agree` },
  none: { className: "badge", text: () => "no sizes agree" },
};

// Set match: find a repository with the source search Discover uses, then pick its variant.
function MatchEditor({
  found,
  onConfirm,
}: {
  found: FoundModel;
  onConfirm: (body: { repo: string; variant: string | null; revision: string | null }) => void;
}) {
  const start = found.match?.repo ?? found.repo ?? found.hint?.repos[0] ?? "";
  const [query, setQuery] = useState(start);
  const [hits, setHits] = useState<ModelSummary[]>([]);
  const [searching, setSearching] = useState(false);
  const [repo, setRepo] = useState<string | null>(start.includes("/") ? start : null);
  const [detail, setDetail] = useState<ModelDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [chosen, setChosen] = useState<string | null>(null);
  const [revision, setRevision] = useState("");
  // The revision the variant list is loaded at, a moment after the user stops typing; empty
  // is the newest commit.
  const [at, setAt] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setAt(revision.trim()), 500);
    return () => clearTimeout(timer);
  }, [revision]);

  // Search as the user types, unless the text is the repository already shown.
  useEffect(() => {
    const q = query.trim();
    if (q.length < 2 || q === repo) {
      setHits([]);
      return;
    }
    let stale = false;
    const timer = setTimeout(() => {
      setSearching(true);
      api
        .search({ query: q, formats: [], sort: "best", max_gb: null }, 8)
        .then((r) => !stale && setHits(r))
        .catch(() => !stale && setHits([]))
        .finally(() => !stale && setSearching(false));
    }, 350);
    return () => {
      stale = true;
      clearTimeout(timer);
    };
  }, [query, repo]);

  // The chosen repository's variants at the revision given, or at its newest commit.
  useEffect(() => {
    setDetail(null);
    setError(null);
    setChosen(null);
    if (!repo) return;
    let stale = false;
    api
      .detail(repo, at || null)
      .then((d) => {
        if (stale) return;
        setDetail(d);
        const agreeing = d.variants.filter((v) => agreement(found, v).state === "all");
        const pick =
          agreeing.find((v) => v.key === found.key) ??
          agreeing[0] ??
          d.variants.find((v) => v.repo === found.match?.repo && v.key === found.match?.variant);
        setChosen(pick?.id ?? null);
      })
      .catch((e) => {
        if (stale) return;
        // The server names the repository and, for an unknown revision, the revision.
        setError(e instanceof Error ? e.message : String(e));
      });
    return () => {
      stale = true;
    };
  }, [repo, at]);

  const open = (r: string) => {
    setQuery(r);
    setHits([]);
    setRepo(r);
  };
  const variants = detail?.variants ?? [];
  const agreements = new Map(variants.map((v) => [v.id, agreement(found, v)]));
  const anyAgrees = [...agreements.values()].some((a) => a.state === "all");
  const picked = variants.find((v) => v.id === chosen) ?? null;

  return (
    <div className="match-editor">
      <div className="row">
        <input
          aria-label="Repository"
          placeholder="search the source, or owner/repository"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && query.trim().includes("/")) open(query.trim());
          }}
        />
        <button disabled={!query.trim().includes("/") || query.trim() === repo} onClick={() => open(query.trim())}>
          Show variants
        </button>
        {searching && <span className="muted">searching…</span>}
      </div>
      {hits.length > 0 && (
        <ul className="match-hits" aria-label="Search results">
          {hits.map((h) => (
            <li key={h.repo}>
              <button className="link" onClick={() => open(h.repo)}>
                {h.members.length > 1 ? h.family : h.repo}
              </button>{" "}
              <span className="muted">
                {h.formats.join(", ")}
                {h.quantizations.length > 0 && ` · ${h.quantizations.length} quantizations`}
                {h.members.length > 1 && ` · ${h.members.length} repositories`}
              </span>
            </li>
          ))}
        </ul>
      )}
      {repo && (
        <div className="row">
          <input
            aria-label="Revision"
            className="mono"
            placeholder="revision (optional): newest commit"
            value={revision}
            onChange={(e) => setRevision(e.target.value)}
          />
          <span className="muted">
            {at ? `Variants at ${at.slice(0, 12)}` : "Variants at the newest commit"}
          </span>
        </div>
      )}
      {error && <div className="error">{error}</div>}
      {repo && !detail && !error && <div className="muted">Loading {repo}{at ? ` at ${at.slice(0, 12)}` : ""}…</div>}
      {detail && (
        <>
          {variants.length === 0 ? (
            <div className="warn-text">
              {repo} has no downloadable weights to match{at ? ` at ${at.slice(0, 12)}` : ""}.
            </div>
          ) : (
            !anyAgrees &&
            (at ? (
              <div className="warn-text">
                No variant of {repo} at {at.slice(0, 12)} has the sizes of these files: the match will be repository
                only and Import is not offered.
              </div>
            ) : (
              <div className="warn-text">
                No variant of {repo} at its newest commit has the sizes of these files. Setting the match still
                checks up to 20 older commits; if none agrees, the match is repository only and Import is not offered.
                A variant that only an older commit has is listed when that commit is entered as the revision.
              </div>
            ))
          )}
          <VariantPicker
            label="Variants to match"
            variants={variants}
            chosen={chosen}
            onChoose={setChosen}
            keep={(v) => agreements.get(v.id)?.state !== "none"}
            tags={(v) => {
              const a = agreements.get(v.id);
              if (!a) return null;
              const badge = AGREEMENT_BADGE[a.state];
              return (
                <span className={badge.className} title="Weight file sizes compared with the files found">
                  {badge.text(a)}
                </span>
              );
            }}
          />
          <div className="row">
            <button
              className="primary"
              // The list shown must be the one at the revision typed.
              disabled={(variants.length > 0 && !picked) || revision.trim() !== at}
              onClick={() =>
                onConfirm({
                  repo: picked?.repo || repo!,
                  variant: picked?.key ?? null,
                  revision: at || null,
                })
              }
            >
              {picked ? `Match ${picked.quantization ?? picked.key} of ${picked.repo || repo}` : `Match ${repo}`}
              {at ? ` at ${at.slice(0, 12)}` : ""}
            </button>
          </div>
          <div className="muted">
            Without a revision, the newest commit is checked first and then older ones. The files are hashed when
            they are imported.
          </div>
        </>
      )}
    </div>
  );
}

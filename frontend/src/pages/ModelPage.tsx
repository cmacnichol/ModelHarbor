// Model detail page: one source repository, modelled on LM Studio's model page
// (docs/model-browser.md, "Model detail page").
import { useEffect, useMemo, useRef, useState } from "react";
import Markdown from "react-markdown";
import rehypeRaw from "rehype-raw";
import rehypeSanitize from "rehype-sanitize";
import remarkGfm from "remark-gfm";
import DownloadPanel from "./DownloadPanel";
import { cardHeadings } from "../cardHeadings";
import MeasuredSpeed from "../components/MeasuredSpeed";
import NoteEditor from "../components/NoteEditor";
import VariantPicker from "../components/VariantPicker";
import { inMemory, MEMORY_TITLE } from "../memorySize";
import { isRecordedAs, pickVariant, type ModelAt } from "../modelLink";
import { initialProjector, lockedProjectors, projectorFixed, projectorReads, requestedProjector, withProjector } from "../projectorChoice";
import { MODEL_TYPE_HINT, modelTypeLabel } from "../modelType";
import { otherVersionsText, separateFilesText, stillLacked } from "../separateFiles";
import { soundNotices } from "../soundLabels";
import { appliesItself, asksFirstText, missingFiles, missingText, updateWarning } from "../updateText";
import { initialTable, tableName, withTable } from "../variantTable";
import { api, ago, compact, gb, since, type Artifact, type Mode, type ModelDetail, type Usage, type Variant } from "../api";

const CAPABILITY: Record<string, { label: string; hint: string }> = {
  vision: { label: "Vision", hint: "Accepts images" },
  tools: { label: "Tool use", hint: "The chat template supports tool calls" },
  reasoning: { label: "Reasoning", hint: "The chat template has a thinking mode" },
  embedding: { label: "Embedding", hint: "Produces embeddings or rankings, not chat" },
};

function params(n: number | null): string | null {
  if (!n) return null;
  if (n >= 1e9) return `${(n / 1e9).toFixed(n >= 1e10 ? 0 : 1)}B`;
  return `${Math.round(n / 1e6)}M`;
}

function tokens(n: number | null): string | null {
  if (!n) return null;
  return n >= 1024 ? `${Math.round(n / 1024)}K tokens` : `${n} tokens`;
}

// `at`: the commit and variant the address asks for (the Library's Download again of a removed
// model). The page then shows that commit of this repository alone, with that variant selected;
// nothing downloads until the user clicks Download. The Library's Model card link also asks for
// the card, which the page then scrolls to.
export default function ModelPage({ repo, at, onBack }: { repo: string; at: ModelAt; onBack: () => void }) {
  const [detail, setDetail] = useState<ModelDetail | null>(null);
  const [card, setCard] = useState<string | null>(null);
  const [library, setLibrary] = useState<Artifact[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [chosen, setChosen] = useState<string | null>(null);
  const [revealRequest, setRevealRequest] = useState(0);
  // The companion table the user chose for a split build, by variant id; a variant not in
  // it shows its initial selection (variantTable.ts).
  const [tables, setTables] = useState<Record<string, string>>({});
  // The projector the user chose, by variant id, in the same way (projectorChoice.ts).
  const [projectors, setProjectors] = useState<Record<string, string>>({});
  const [advice, setAdvice] = useState<string | null>(null);
  const [summary, setSummary] = useState<Awaited<ReturnType<typeof api.summarize>> | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // The update rule's mode, for what "A newer revision is on the source" says (null: unknown).
  const [updateMode, setUpdateMode] = useState<Mode | null>(null);

  useEffect(() => {
    api
      .automation()
      .then((s) => setUpdateMode(s.settings.update ?? null))
      .catch(() => setUpdateMode(null));
  }, []);

  useEffect(() => {
    setDetail(null);
    setCard(null);
    setLibrary(null);
    setError(null);
    setChosen(null);
    setTables({});
    setProjectors({});
    setAdvice(null);
    setSummary(null);
    api
      .detail(repo, at.revision)
      .then((d) => {
        setDetail(d);
        setChosen(
          pickVariant(d.variants, repo, at)?.id ?? d.best_fit ?? (d.variants.length === 1 ? d.variants[0].id : null),
        );
        loadLibrary(d.repos);
        // Opening the page refreshes the update check of its library models (docs/tiering.md,
        // "Update check"); the page's own read changes nothing, so it asks for it.
        api
          .checkUpdatesFor(d.repos)
          .then((out) => out.checked.length > 0 && loadLibrary(d.repos))
          .catch(() => undefined);
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
    api.card(repo, at.revision).then(setCard).catch(() => setCard(""));
    // `at` is a new object on every address change: its fields are what count.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [repo, at.revision, at.format, at.quantization]);

  // The address asks for the card: bring it into view once it has loaded, and keep it there while
  // the parts above it (the download form, the library box) load, until the user does something.
  const cardSection = useRef<HTMLElement>(null);
  const showCard = at.show === "card" && detail !== null && card !== null;
  useEffect(() => {
    const section = cardSection.current;
    const page = section?.closest(".model-page");
    if (!showCard || !section || !page) return;
    section.scrollIntoView();
    const resized = new ResizeObserver(() => section.scrollIntoView());
    resized.observe(page);
    const stop = () => resized.disconnect();
    const input = ["wheel", "touchstart", "pointerdown", "keydown"];
    input.forEach((e) => window.addEventListener(e, stop, { passive: true }));
    return () => {
      stop();
      input.forEach((e) => window.removeEventListener(e, stop));
    };
  }, [showCard]);

  // The library box covers every repository on the page.
  function loadLibrary(repos: string[]) {
    Promise.all(repos.map((r) => api.byRepo(r)))
      .then((rows) => setLibrary(rows.flat()))
      .catch(() => setLibrary([]));
  }

  // Every variant as it would download: with its chosen projector and, for a split build, its
  // chosen table, so its row, size, fit and files count them. The entry already in the
  // library decides the first selection (what it is locked with).
  const variants = useMemo(() => {
    const entries = (v: Variant) =>
      (library ?? []).filter(
        (a) => !a.superseded && a.repo === v.repo && (a.quantization ?? "default") === (v.quantization ?? "default"),
      );
    const locked = (v: Variant) => entries(v).flatMap((a) => (a.files ?? []).map((f) => f.path));
    // As `inLibrary` below: the entry at this commit, else the one a new commit goes to.
    const entry = (v: Variant) => {
      const same = entries(v);
      return (
        same.find((a) => v.revision && a.revision === v.revision) ?? same.find((a) => !a.folder.includes("@")) ?? same[0]
      );
    };
    return (detail?.variants ?? [])
      .map((v) => withProjector(v, projectors[v.id] ?? initialProjector(v, entry(v))))
      .map((v) => withTable(v, tables[v.id] ?? initialTable(v, locked(v))));
  }, [detail, library, tables, projectors]);
  const chosenVariant = useMemo(() => variants.find((v) => v.id === chosen) ?? null, [variants, chosen]);
  // The table that makes the chosen variant what it is shown as (null: it takes none).
  const chosenTable = chosenVariant?.tables?.find((t) => chosenVariant.include.includes(t.path))?.path ?? null;

  const chosenMemory = chosenVariant && inMemory(chosenVariant);

  async function run<T>(label: string, fn: () => Promise<T>, done: (v: T) => void) {
    setBusy(label);
    try {
      done(await fn());
    } catch (e) {
      setAdvice(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  }

  const back = (
    <button className="back" onClick={onBack}>
      ← Results
    </button>
  );
  if (error)
    return (
      <div className="model-page">
        {back}
        <h1 className="visually-hidden">{repo}</h1>
        <div className="error">{error}</div>
        {at.revision && (
          <p className="small">
            The page was asked for commit <span className="mono">{at.revision.slice(0, 10)}</span>.{" "}
            <a href={`#model/${repo}`}>Open the newest commit</a> instead.
          </p>
        )}
      </div>
    );
  if (!detail)
    return (
      <div className="model-page">
        {back}
        <h1 className="visually-hidden">{repo}</h1>
        <div className="muted">Loading {repo}…</div>
      </div>
    );

  const s = detail.summary;
  const combined = detail.repos.length > 1;
  const [author, name] = (combined ? s.family || repo : repo).split("/");
  // A family page spans repositories: the header shows the selected variant's commit.
  const commit = combined ? chosenVariant?.revision : detail.revision;
  const current = library?.filter((a) => !a.superseded) ?? [];
  const perRepo = (r: string) => detail.variants.filter((v) => v.repo === r).length;
  // A variant can have more than one entry when a commit was added as a new alias beside a held
  // one: the entry at the variant's commit, else the one a new commit goes to (the service's order).
  const inLibrary = (v: Variant) => {
    const same = current.filter(
      (a) =>
        a.repo === v.repo &&
        isRecordedAs(v, a.format) &&
        (perRepo(v.repo) === 1 || (a.quantization ?? "default") === (v.quantization ?? "default")),
    );
    return (
      same.find((a) => v.revision && a.revision === v.revision) ??
      same.find((a) => !a.folder.includes("@")) ??
      same[0]
    );
  };
  const chosenEntry = chosenVariant ? inLibrary(chosenVariant) : undefined;
  const separateFiles =
    chosenVariant &&
    separateFilesText(
      chosenVariant.separate_files,
      gb(chosenVariant.total_bytes),
      chosenEntry?.revision === chosenVariant.revision && chosenEntry?.copies.some((c) => c.state === "verified"),
    );
  const video = s.model_type === "video"; // its size does not tell the memory it needs: no fit
  const facts: [string, string | null][] = [
    ["Parameters", params(detail.parameters)],
    ["Architecture", detail.architecture],
    ["Context", tokens(detail.context_length)],
    ["Format", s.formats.join(", ") || null],
    ["Task", s.pipeline_tag],
    ["License", detail.license],
    ["Languages", detail.languages.slice(0, 6).join(", ") || null],
    ["Base model", detail.base_model.join(", ") || null],
    ["Published", s.last_modified || detail.created_at ? ago(detail.created_at ?? s.last_modified) : null],
    ["Updated", ago(s.last_modified)],
  ];

  return (
    <div className="model-page">
      {back}
      <header className="model-head">
        <div className="crumbs">{author}</div>
        <h1>{name}</h1>
        <div className="badges">
          {s.formats.map((f) => (
            <span key={f} className={`badge fmt-${f}`}>{f}</span>
          ))}
          <span className="badge type" title={MODEL_TYPE_HINT}>{modelTypeLabel(s.model_type)}</span>
          {detail.capabilities.map((c) => (
            <span key={c} className="badge cap" title={CAPABILITY[c]?.hint}>
              {CAPABILITY[c]?.label ?? c}
            </span>
          ))}
          {s.gated ? <span className="badge warn" title="Needs HF_TOKEN with access">gated</span> : null}
          {current.some((a) => !a.removed) && <span className="badge lib">in library</span>}
        </div>
        <div className="result-meta">
          <span title="downloads">↓ {compact(s.downloads)}</span>
          <span title="likes">♥ {compact(s.likes)}</span>
          <span>updated {ago(s.last_modified)}</span>
          {commit && (
            <span className="mono" title={`The commit a lock would pin${combined ? ` (${chosenVariant?.repo})` : ""}`}>
              @{commit.slice(0, 10)}
            </span>
          )}
          <a href={`https://huggingface.co/${repo}`} target="_blank" rel="noreferrer">
            Hugging Face ↗
          </a>
        </div>
      </header>

      <div className="model-body">
        <div className="model-main">
          <section>
            <div className="row section-head">
              <h2>Download options</h2>
              <button
                disabled={busy !== null}
                onClick={() =>
                  run("recommend", () => api.recommend(repo), (r) => {
                    if (r.variant) {
                      setChosen(r.variant);
                      setRevealRequest((n) => n + 1);
                    }
                    const pick = detail.variants.find((v) => v.id === r.variant);
                    const label = pick ? (pick.quantization ?? pick.key) : r.variant;
                    setAdvice(r.valid ? `Assistant suggests ${label}: ${r.reason}` : `No valid pick: ${r.reason}`);
                  })
                }
              >
                {busy === "recommend" ? "Thinking…" : "Ask the assistant"}
              </button>
            </div>
            {at.revision && (
              <p className="note small">
                Showing commit <span className="mono">{at.revision.slice(0, 10)}</span>, the commit of the model you
                came from, not necessarily the newest.{" "}
                {at.format && !pickVariant(detail.variants, repo, at) && "Its variant is not at this commit. "}
                <a href={`#model/${repo}`}>Open the newest commit</a>.
              </p>
            )}
            {advice && <div className="note">{advice}</div>}
            {detail.variants.length === 0 && <p className="muted">This repository has no downloadable weights.</p>}
            <VariantPicker
              key={repo}
              label="Download options"
              groupByFormat
              revealRequest={revealRequest}
              variants={variants}
              family={s.family}
              chosen={chosen}
              onChoose={setChosen}
              bestFit={detail.best_fit}
              keep={(v) => inLibrary(v) !== undefined}
              tags={(v) => {
                const have = inLibrary(v);
                // A removed model keeps its entry: downloading this variant again restores it.
                return (
                  have && (
                    <>
                      {have.removed ? (
                        <span className="badge" title={`Alias ${have.alias}: removed from the library; download it to bring it back`}>
                          {have.removed}
                        </span>
                      ) : (
                        <span className="badge lib" title={`Alias ${have.alias}`}>in library</span>
                      )}
                      {have.note && <span className="badge" title={have.note}>note</span>}
                    </>
                  )
                );
              }}
            />
            <p className="muted small">
              {combined && `Combined from ${detail.repos.length} repositories that hold this model in different quantizations or formats. `}
              {video
                ? "The memory a video model needs depends on the length and the picture size of the video. The file size does not show it, so there is no fit here."
                : "Fit compares size × 1.1 with the memory budget set in Settings; context length changes the real need." +
                  (variants.some((v) => inMemory(v) !== null) ? " Where a size in memory is given, fit goes by that: it holds for llama.cpp." : "")}
            </p>

            {/* Wait for the Library alias before asking for a new download suggestion. */}
            {chosenVariant && library !== null && (
              <div className="add-panel">
                <div className="row">
                  <strong className="mono">{chosenVariant.quantization ?? chosenVariant.key}</strong>
                  <span className="muted">
                    {combined && <span className="mono">{chosenVariant.repo} · </span>}
                    {chosenVariant.format} · {gb(chosenVariant.total_bytes)}
                    {chosenMemory !== null && (
                      <span title={MEMORY_TITLE}> on disk, {gb(chosenMemory)} in memory with llama.cpp</span>
                    )}{" "}
                    ·{" "}
                    {chosenVariant.files.length + chosenVariant.dependencies.length} files
                  </span>
                </div>
                {soundNotices(chosenVariant).map(({ text, warn }) => (
                  <p key={text} className={`small ${warn ? "warn-text" : "muted"}`}>{text}</p>
                ))}
                {separateFiles && <p className="small warn-text">{separateFiles}</p>}
                {(chosenVariant.tables?.length ?? 0) > 0 && (
                  <label className="table-choice small">
                    Companion table
                    <select
                      value={chosenTable ?? ""}
                      onChange={(e) => setTables({ ...tables, [chosenVariant.id]: e.target.value })}
                    >
                      {chosenVariant.tables?.map((t) => (
                        <option key={t.path} value={t.path} title={t.path}>
                          {tableName(t.path)} · {gb(t.size)}
                        </option>
                      ))}
                    </select>
                    <span className="muted">
                      A split build is served with one table from its repository. It downloads with the model; the{" "}
                      {video ? "size above includes" : "size and fit above include"} it.
                    </span>
                  </label>
                )}
                {(chosenVariant.projectors?.length ?? 0) > 1 && (
                  <label className="table-choice small">
                    Projector
                    <select
                      value={chosenVariant.projector ?? ""}
                      disabled={projectorFixed(chosenVariant, inLibrary(chosenVariant))}
                      onChange={(e) => setProjectors({ ...projectors, [chosenVariant.id]: e.target.value })}
                    >
                      {chosenVariant.projectors?.map((p, i) => (
                        <option key={p.path} value={p.path} title={p.path}>
                          {[tableName(p.path), gb(p.size), projectorReads(p)].filter(Boolean).join(" · ")}{i === 0 ? " (default)" : ""}
                        </option>
                      ))}
                    </select>
                    <span className="muted">
                      {!projectorFixed(chosenVariant, inLibrary(chosenVariant))
                        ? `The model uses one projector, for images or sound. Only this one downloads; the ${video ? "size above includes" : "size and fit above include"} it.`
                        : lockedProjectors(inLibrary(chosenVariant)).length > 1
                          ? "The model in your library is locked at this commit with several projectors: choose one in the Library."
                          : "The model in your library is locked at this commit, with the projector it has."}
                    </span>
                  </label>
                )}
                <DownloadPanel
                  variant={chosenVariant}
                  table={chosenTable}
                  projector={requestedProjector(chosenVariant, inLibrary(chosenVariant))}
                  existing={chosenEntry}
                  lacks={stillLacked(chosenVariant.library_lacks, chosenEntry)}
                  onChanged={() => loadLibrary(detail.repos)}
                />
                {(() => {
                  const have = inLibrary(chosenVariant);
                  // Keyed by artifact: switching variants closes an open editor.
                  return have && <VariantNote key={have.id} artifact={have} onSaved={() => loadLibrary(detail.repos)} />;
                })()}
                <details>
                  <summary>Files</summary>
                  <table className="files">
                    <tbody>
                      {[...chosenVariant.files, ...chosenVariant.dependencies].map((f) => (
                        <tr key={f.path}>
                          <td className="mono small">{f.path}</td>
                          <td className="num small">{gb(f.size)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </details>
              </div>
            )}
          </section>

          <section ref={cardSection}>
            <div className="row section-head">
              <h2>Model card</h2>
              <button
                disabled={busy !== null || !card}
                onClick={() => run("summarize", () => api.summarize(repo), setSummary)}
              >
                {busy === "summarize" ? "Summarizing…" : "Summarize"}
              </button>
            </div>
            {summary && (
              <div className="summary">
                <p>{summary.summary}</p>
                {summary.strengths.length > 0 && <List title="Strengths" items={summary.strengths} />}
                {summary.use_cases.length > 0 && <List title="Use cases" items={summary.use_cases} />}
                {summary.cautions.length > 0 && <List title="Cautions" items={summary.cautions} />}
              </div>
            )}
            <article className="card">
              {card === null ? (
                <div className="muted">Loading card…</div>
              ) : card ? (
                // Cards are untrusted: their HTML is rendered only after sanitizing.
                <Markdown remarkPlugins={[remarkGfm]} rehypePlugins={[rehypeRaw, rehypeSanitize, cardHeadings]}>
                  {stripFrontMatter(card)}
                </Markdown>
              ) : (
                <div className="muted">This repository has no model card.</div>
              )}
            </article>
          </section>
        </div>

        <aside className="model-side">
          <section className="side-box">
            <h2 className="label">Details</h2>
            <dl className="facts">
              {facts
                .filter(([, v]) => v)
                .map(([k, v]) => (
                  <div key={k}>
                    <dt>{k}</dt>
                    <dd>{v}</dd>
                  </div>
                ))}
            </dl>
          </section>
          <section className="side-box">
            <h2 className="label">In your library</h2>
            {library?.length === 0 && <p className="muted small">Not in the catalog yet.</p>}
            {library?.map((a) => (
              <div key={a.label} className="lib-entry">
                <div className="mono">
                  {a.label}
                  {a.superseded && <span className="badge">superseded</span>}
                  {a.removed && (
                    <span className="badge" title="Removed from the library: download this variant again to bring it back under the same alias">
                      {a.removed}
                    </span>
                  )}
                  {a.held && (
                    <span className="badge lib" title="Hold revision is ticked in the Library">
                      held
                    </span>
                  )}
                </div>
                <div className="small muted">
                  {a.quantization ?? a.format} · {gb(a.total_bytes)} · {a.assigned_tier ?? "automatic"}
                </div>
                {!a.superseded && !a.removed && missingFiles(a) && (
                  <div className="small warn-text">
                    {missingText(missingFiles(a) ?? [])}{" "}
                    {appliesItself(a, updateMode)
                      ? "The update rule adds what is missing to every copy."
                      : `Update in the Library adds what is missing to every copy. ${asksFirstText(a, updateMode)} ${updateWarning(a)}`}
                  </div>
                )}
                {!a.superseded && !a.removed && a.update && !missingFiles(a) && ["available", "held", "retired"].includes(a.update.state) && (
                  <div
                    className="small warn-text"
                    title={
                      `Locked at ${(a.revision ?? "").slice(0, 10)}; newer commit ${(a.update.latest_revision ?? "").slice(0, 10)}` +
                      (a.update.files.length ? `. Files changed: ${a.update.files.join(", ")}` : "")
                    }
                  >
                    A newer revision is on the source.
                    {a.update.state === "available" &&
                      (appliesItself(a, updateMode)
                        ? ` The update rule applies it automatically: it downloads the newer commit, then replaces ${a.alias} in place on every tier that holds it, each waiting while the model is in use. Tick Hold revision in the Library to keep this revision instead.`
                        : ` Update in the Library, or Download this variant, applies it: the new files replace ${a.alias} in place on every tier that holds it, each waiting while the model is in use. Tick Hold revision in the Library to keep this revision instead. ${asksFirstText(a, updateMode)} ${updateWarning(a)}`)}
                    {a.update.state === "held" &&
                      ` Held at ${(a.revision ?? "").slice(0, 8)}: it is not updated in place. Untick Hold revision in the Library to update it, or download the newer commit as a new alias.`}
                    {a.update.state === "retired" &&
                      ` ${a.alias} is retired: the update rule leaves it. Update in the Library downloads the newer commit to the archive tier.`}
                  </div>
                )}
                {!a.superseded && !a.removed && !!a.update?.other_files?.length && (
                  <div className="small muted">{otherVersionsText(a.update.other_files, gb)}</div>
                )}
                <div className="small muted">
                  Last used {since(a.last_used)} · {a.requests_30d} requests in 30 days
                  {a.loaded_on.length > 0 && <span className="badge lib">loaded · {a.loaded_on.join(", ")}</span>}
                </div>
                <div className="small">
                  {a.copies.length === 0 ? (
                    <span className="muted">no copies recorded</span>
                  ) : (
                    a.copies.map((c) => (
                      <span key={c.tier} className={`copy copy-${c.state}`} title={c.state}>
                        {c.tier}{c.state === "missing" && " (missing)"}
                      </span>
                    ))
                  )}
                </div>
                <UsageDetails id={a.id} />
              </div>
            ))}
          </section>
          <MeasuredSpeed repos={detail.repos} library={library ?? []} />
        </aside>
      </div>
    </div>
  );
}

// The note of the chosen variant's current artifact, shown as plain text and edited with the
// same editor as the Library's.
function VariantNote({ artifact: a, onSaved }: { artifact: Artifact; onSaved: () => void }) {
  const [editing, setEditing] = useState(false);
  return (
    <div className="variant-note">
      <div className="row">
        <strong className="small">Note</strong>
        {!editing && (
          <button
            className="link small"
            aria-label={`${a.note ? "Edit the note" : "Add a note"} for ${a.label}`}
            onClick={() => setEditing(true)}
          >
            {a.note ? "Edit" : "+ note"}
          </button>
        )}
      </div>
      {editing ? (
        <NoteEditor
          artifact={a}
          onClose={() => setEditing(false)}
          onSaved={() => {
            setEditing(false);
            onSaved();
          }}
        />
      ) : a.note ? (
        <p className="note-text">{a.note}</p>
      ) : (
        <p className="small muted">No note on {a.alias}.</p>
      )}
    </div>
  );
}

// Requests by hour of day and by day, loaded when the box is opened.
function UsageDetails({ id }: { id: number }) {
  const [usage, setUsage] = useState<Usage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = (open: boolean) => {
    if (!open || usage) return;
    api.usage(id).then(setUsage).catch((e) => setError(e instanceof Error ? e.message : String(e)));
  };
  return (
    <details className="usage" onToggle={(e) => load((e.target as HTMLDetailsElement).open)}>
      <summary className="small">Usage</summary>
      {error && <p className="small error">{error}</p>}
      {!usage && !error && <p className="small muted">Loading…</p>}
      {usage && (
        <>
          <p className="small muted">
            {usage.estimated ? "Estimated counts: some engines report no request counter. " : ""}
            Loaded {hours(usage.seconds_loaded)} in total.
            {usage.tests > 0 && ` Requests of ModelKnots' tests, not counted: ${usage.tests}.`}
          </p>
          <Bars
            title="Requests by hour of day (UTC), last 30 days"
            values={usage.by_hour}
            labels={usage.by_hour.map((_, h) => `${String(h).padStart(2, "0")}:00`)}
            ticks={["00", "06", "12", "18", "23"]}
            estimated={usage.estimated}
          />
          <Bars
            title="Requests by day, last 30 days"
            values={usage.by_day.map((d) => d.requests)}
            labels={usage.by_day.map((d) => d.day)}
            ticks={[usage.by_day[0]?.day.slice(5) ?? "", usage.by_day.at(-1)?.day.slice(5) ?? ""]}
            estimated={usage.estimated}
          />
        </>
      )}
    </details>
  );
}

function hours(seconds: number): string {
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  return `${(seconds / 3600).toFixed(seconds < 36_000 ? 1 : 0)} h`;
}

function Bars({
  title, values, labels, ticks, estimated,
}: {
  title: string;
  values: number[];
  labels: string[];
  ticks: string[];
  estimated: boolean;
}) {
  const max = Math.max(1, ...values);
  const total = values.reduce((x, y) => x + y, 0);
  const unit = estimated ? "requests (estimate)" : "requests";
  return (
    <figure className="bars">
      <figcaption className="small muted">
        {title} · {estimated ? "~" : ""}{total}
      </figcaption>
      <div className="bars-plot" role="img" aria-label={`${title}: ${total} ${unit}`}>
        {values.map((v, i) => (
          <div key={i} className="bars-col" title={`${labels[i]}: ${estimated ? "~" : ""}${v} ${unit}`}>
            <div className="bars-bar" style={{ height: `${(100 * v) / max}%` }} />
          </div>
        ))}
      </div>
      <div className="bars-ticks small muted">
        {ticks.map((t, i) => (
          <span key={i}>{t}</span>
        ))}
      </div>
    </figure>
  );
}

function List({ title, items }: { title: string; items: string[] }) {
  return (
    <div>
      <h3>{title}</h3>
      <ul>
        {items.map((i) => (
          <li key={i}>{i}</li>
        ))}
      </ul>
    </div>
  );
}

function stripFrontMatter(md: string): string {
  return md.startsWith("---") ? md.replace(/^---[\s\S]*?\n---\s*\n/, "") : md;
}

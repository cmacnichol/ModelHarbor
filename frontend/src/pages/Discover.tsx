// Discover: LM Studio–style model browser (docs/model-browser.md).
import { useEffect, useRef, useState } from "react";
import {
  api,
  ago,
  compact,
  gb,
  type Format,
  type LibraryEntry,
  type ModelSummary,
  type SearchFilters,
  type Sort,
} from "../api";
import type { ModelAt } from "../modelLink";
import { MODEL_TYPE_HINT, TYPE_FILTERS, knownTypeLabel, type TypeFilter } from "../modelType";
import SoundBadges from "../components/SoundBadges";
import ModelPage from "./ModelPage";

// A search for a type costs up to 33 requests to the source, which limits how many it takes:
// wait until the user has stopped typing.
const TYPED_WAIT_MS = 1000;

const FORMATS: { value: Format; label: string }[] = [
  { value: "mlx", label: "MLX" },
  { value: "gguf", label: "GGUF" },
  { value: "safetensors", label: "Safetensors" },
];
const DEFAULT_FORMATS: Format[] = ["mlx", "gguf"];
const SORTS: { value: Sort; label: string }[] = [
  { value: "best", label: "Best match" },
  { value: "downloads", label: "Most downloads" },
  { value: "likes", label: "Most likes" },
  { value: "updated", label: "Recently updated" },
  { value: "trending", label: "Trending" },
];
const formatLabel = (f: Format) => FORMATS.find((x) => x.value === f)?.label ?? f;
const toggle = (list: Format[], f: Format) =>
  list.includes(f) ? list.filter((x) => x !== f) : FORMATS.map((x) => x.value).filter((x) => x === f || list.includes(x));
const sizeValue = (text: string) => {
  const n = Number(text);
  return text.trim() && n > 0 ? n : null;
};

// `repo` is the model whose detail page is open (from the URL), or null for the results; `at` is
// the commit and variant the URL asks the page to open at.
export default function Discover({
  repo,
  at,
  onOpen,
}: {
  repo: string | null;
  at: ModelAt;
  onOpen: (repo: string | null) => void;
}) {
  const [query, setQuery] = useState("");
  const [formats, setFormats] = useState<Format[]>(DEFAULT_FORMATS);
  const [sort, setSort] = useState<Sort>("downloads");
  const [maxGb, setMaxGb] = useState<number | null>(null);
  const [type, setType] = useState<TypeFilter>("any");
  const [results, setResults] = useState<ModelSummary[]>([]);
  const [inLibrary, setInLibrary] = useState<Record<string, LibraryEntry[]>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [askText, setAskText] = useState("");
  const [asking, setAsking] = useState(false);
  const [askError, setAskError] = useState<string | null>(null);
  // The assistant's suggested filters, waiting for the user to edit and confirm them.
  const [draft, setDraft] = useState<SearchFilters | null>(null);
  const seq = useRef(0);
  const formatKey = formats.join(",");

  useEffect(() => {
    const id = ++seq.current;
    const t = setTimeout(async () => {
      setLoading(true);
      setError(null);
      try {
        const r = await api.search({ query, formats, sort, max_gb: maxGb, type });
        if (id !== seq.current) return;
        setResults(r);
        api.lookup(r.flatMap((m) => m.members)).then(setInLibrary).catch(() => setInLibrary({}));
      } catch (e) {
        if (id === seq.current) setError(String(e));
      } finally {
        if (id === seq.current) setLoading(false);
      }
    }, type === "any" ? 300 : TYPED_WAIT_MS);
    return () => clearTimeout(t);
  }, [query, formatKey, sort, maxGb, type]); // formatKey stands for formats

  // The assistant only fills the chips; nothing runs until the user confirms them.
  async function ask() {
    if (!askText.trim()) return;
    setAsking(true);
    setAskError(null);
    try {
      setDraft(await api.parseSearch(askText));
    } catch (e) {
      setAskError(String(e));
    } finally {
      setAsking(false);
    }
  }

  function applyDraft() {
    if (!draft) return;
    setQuery(draft.query);
    setFormats(draft.formats);
    setSort(draft.sort);
    setMaxGb(draft.max_gb);
    setType("any"); // the suggestion names no type, so it must not run with one it does not show
    setDraft(null);
  }

  return (
    <div className="discover">
      {repo && (
        <section className="detail-pane">
          <ModelPage repo={repo} at={at} onBack={() => onOpen(null)} />
        </section>
      )}
      {/* Kept mounted while a model page is open, so the search and scroll position survive. */}
      <section className="results-pane" hidden={!!repo}>
        <h1 className="visually-hidden">Discover</h1>
        <div className="searchbar">
          <input
            autoFocus={!repo}
            placeholder="Search Hugging Face models…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <div className="row">
            <div className="segmented" role="group" aria-label="Formats">
              <button
                className={formats.length === 0 ? "on" : ""}
                aria-pressed={formats.length === 0}
                title="Every format"
                onClick={() => setFormats([])}
              >
                Any
              </button>
              {FORMATS.map((f) => (
                <button
                  key={f.value}
                  className={formats.includes(f.value) ? "on" : ""}
                  aria-pressed={formats.includes(f.value)}
                  onClick={() => setFormats(toggle(formats, f.value))}
                >
                  {f.label}
                </button>
              ))}
            </div>
            <select
              aria-label="Model type"
              title={MODEL_TYPE_HINT}
              value={type}
              onChange={(e) => setType(e.target.value as TypeFilter)}
            >
              {TYPE_FILTERS.map((t) => (
                <option key={t.value} value={t.value}>
                  {t.label}
                </option>
              ))}
            </select>
            <select value={sort} onChange={(e) => setSort(e.target.value as Sort)}>
              {SORTS.map((s) => (
                <option key={s.value} value={s.value}>
                  {s.label}
                </option>
              ))}
            </select>
            <label className="size-limit" title="Only models with a variant of at most this size">
              Under
              <input
                type="number"
                min={1}
                step="any"
                placeholder="any"
                value={maxGb ?? ""}
                onChange={(e) => setMaxGb(sizeValue(e.target.value))}
              />
              GB
            </label>
          </div>
          {type !== "any" && (
            <div className="muted small" role="status">
              Models that name no task on Hugging Face are not shown while a type is chosen.
            </div>
          )}
          <form
            className="row ask"
            onSubmit={(e) => {
              e.preventDefault();
              ask();
            }}
          >
            <input
              placeholder="Or describe it: “a coding model for MLX under 40 GB”"
              value={askText}
              onChange={(e) => setAskText(e.target.value)}
            />
            <button type="submit" disabled={asking}>
              {asking ? "Asking…" : "Ask"}
            </button>
          </form>
          {askError && <div className="error">{askError}</div>}
          {draft && <DraftFilters draft={draft} onChange={setDraft} onApply={applyDraft} onDiscard={() => setDraft(null)} />}
        </div>
        <div className="results">
          {error && <div className="error">{error}</div>}
          {loading && results.length === 0 && <div className="muted pad">Searching…</div>}
          {!loading && !error && results.length === 0 && <div className="muted pad">No models found.</div>}
          {results.map((m) => {
            // A family (one model in several quantizations or formats) is one entry.
            const [author, name] = (m.family || m.repo).split("/");
            const lib = m.members.flatMap((r) => inLibrary[r] ?? []);
            const grouped = m.members.length > 1;
            const type = knownTypeLabel(m.model_type);
            return (
              <button
                key={m.repo}
                className="result"
                onClick={() => onOpen(m.repo)}
              >
                <div className="result-title">
                  <span className="name">{name}</span>
                  <LibraryBadge entries={lib} />
                </div>
                <div className="result-meta">
                  <span className="author">{author}</span>
                  <span title="downloads">↓ {compact(m.downloads)}</span>
                  <span title="likes">♥ {compact(m.likes)}</span>
                  <span title="last modified">{ago(m.last_modified)}</span>
                  {m.smallest_bytes != null && <span title="smallest variant">from {gb(m.smallest_bytes)}</span>}
                </div>
                <div className="badges">
                  {m.formats.map((f) => (
                    <span key={f} className={`badge fmt-${f}`}>{f}</span>
                  ))}
                  {grouped
                    ? m.quantizations.map((q) => (
                        <span key={q} className="badge quant">{q}</span>
                      ))
                    : null}
                  {type && <span className="badge type" title={MODEL_TYPE_HINT}>{type}</span>}
                  <SoundBadges facts={m} />
                  {m.gated ? <span className="badge warn">gated</span> : null}
                </div>
              </button>
            );
          })}
        </div>
      </section>
    </div>
  );
}

// In the Library: the tiers holding a verified copy, or a plain mark when none does yet.
function LibraryBadge({ entries }: { entries: LibraryEntry[] }) {
  if (entries.length === 0) return null;
  const tiers = [...new Set(entries.flatMap((e) => e.tiers))];
  const title = entries.map((e) => `${e.alias}: ${e.tiers.join(", ") || "no verified copy"}`).join("\n");
  return (
    <span className="badge lib" title={title}>
      {tiers.length ? `on ${tiers.join(" · ")}` : "in library, no verified copy"}
    </span>
  );
}

// The assistant's suggestion as editable chips. Every change stays local until Search.
function DraftFilters({
  draft,
  onChange,
  onApply,
  onDiscard,
}: {
  draft: SearchFilters;
  onChange: (d: SearchFilters) => void;
  onApply: () => void;
  onDiscard: () => void;
}) {
  const set = (patch: Partial<SearchFilters>) => onChange({ ...draft, ...patch });
  const missing = FORMATS.filter((f) => !draft.formats.includes(f.value));
  return (
    <div className="draft" role="group" aria-label="Suggested filters">
      <div className="muted">Suggested filters. Edit or remove any, then search.</div>
      <div className="chips">
        <span className="chip">
          Search
          <input
            aria-label="Search text"
            value={draft.query}
            placeholder="any"
            onChange={(e) => set({ query: e.target.value })}
          />
          {draft.query && (
            <button type="button" aria-label="Remove search text" onClick={() => set({ query: "" })}>×</button>
          )}
        </span>
        {draft.formats.length === 0 && <span className="chip">Any format</span>}
        {draft.formats.map((f) => (
          <span key={f} className="chip">
            {formatLabel(f)}
            <button
              type="button"
              aria-label={`Remove ${formatLabel(f)}`}
              onClick={() => set({ formats: draft.formats.filter((x) => x !== f) })}
            >
              ×
            </button>
          </span>
        ))}
        {missing.map((f) => (
          <button key={f.value} type="button" className="chip add" onClick={() => set({ formats: toggle(draft.formats, f.value) })}>
            + {f.label}
          </button>
        ))}
        <span className="chip">
          <select aria-label="Sort" value={draft.sort} onChange={(e) => set({ sort: e.target.value as Sort })}>
            {SORTS.map((s) => (
              <option key={s.value} value={s.value}>
                {s.label}
              </option>
            ))}
          </select>
        </span>
        {draft.max_gb != null ? (
          <span className="chip">
            Under
            <input
              aria-label="Size limit in GB"
              type="number"
              min={1}
              step="any"
              value={draft.max_gb}
              onChange={(e) => set({ max_gb: sizeValue(e.target.value) })}
            />
            GB
            <button type="button" aria-label="Remove size limit" onClick={() => set({ max_gb: null })}>×</button>
          </span>
        ) : (
          <button type="button" className="chip add" onClick={() => set({ max_gb: 40 })}>
            + size limit
          </button>
        )}
      </div>
      <div className="row">
        <button type="button" className="primary" onClick={onApply}>
          Search with these
        </button>
        <button type="button" onClick={onDiscard}>
          Discard
        </button>
      </div>
    </div>
  );
}

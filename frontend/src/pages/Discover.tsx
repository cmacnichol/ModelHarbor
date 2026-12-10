// Discover: LM Studio–style model browser (docs/model-browser.md).
import { useEffect, useRef, useState } from "react";
import { api, ago, compact, type Format, type ModelSummary, type Sort } from "../api";
import ModelPage from "./ModelPage";

const FORMATS: { value: Format; label: string }[] = [
  { value: "any", label: "Any" },
  { value: "gguf", label: "GGUF" },
  { value: "mlx", label: "MLX" },
  { value: "safetensors", label: "Safetensors" },
];
const SORTS: { value: Sort; label: string }[] = [
  { value: "best", label: "Best match" },
  { value: "downloads", label: "Most downloads" },
  { value: "likes", label: "Most likes" },
  { value: "updated", label: "Recently updated" },
  { value: "trending", label: "Trending" },
];

// `repo` is the model whose detail page is open (from the URL), or null for the results.
export default function Discover({ repo, onOpen }: { repo: string | null; onOpen: (repo: string | null) => void }) {
  const [query, setQuery] = useState("");
  const [format, setFormat] = useState<Format>("mlx");
  const [sort, setSort] = useState<Sort>("downloads");
  const [results, setResults] = useState<ModelSummary[]>([]);
  const [inLibrary, setInLibrary] = useState<Record<string, string[]>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [askText, setAskText] = useState("");
  const [askNote, setAskNote] = useState<string | null>(null);
  const seq = useRef(0);

  useEffect(() => {
    const id = ++seq.current;
    const t = setTimeout(async () => {
      setLoading(true);
      setError(null);
      try {
        const r = await api.search(query, format, sort);
        if (id !== seq.current) return;
        setResults(r);
        api.lookup(r.flatMap((m) => m.members)).then(setInLibrary).catch(() => setInLibrary({}));
      } catch (e) {
        if (id === seq.current) setError(String(e));
      } finally {
        if (id === seq.current) setLoading(false);
      }
    }, 300);
    return () => clearTimeout(t);
  }, [query, format, sort]);

  async function ask() {
    if (!askText.trim()) return;
    setAskNote("Asking the assistant…");
    try {
      const f = await api.parseSearch(askText);
      setQuery(f.query);
      setFormat(f.format);
      setSort(f.sort);
      setAskNote(
        `Filters: "${f.query}" · ${f.format} · ${f.sort}` +
          (f.max_gb ? ` · under ${f.max_gb} GB (check variant sizes)` : ""),
      );
    } catch (e) {
      setAskNote(String(e));
    }
  }

  return (
    <div className="discover">
      {repo && (
        <section className="detail-pane">
          <ModelPage repo={repo} onBack={() => onOpen(null)} />
        </section>
      )}
      {/* Kept mounted while a model page is open, so the search and scroll position survive. */}
      <section className="results-pane" hidden={!!repo}>
        <div className="searchbar">
          <input
            autoFocus={!repo}
            placeholder="Search Hugging Face models…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <div className="row">
            <div className="segmented">
              {FORMATS.map((f) => (
                <button
                  key={f.value}
                  className={format === f.value ? "on" : ""}
                  onClick={() => setFormat(f.value)}
                >
                  {f.label}
                </button>
              ))}
            </div>
            <select value={sort} onChange={(e) => setSort(e.target.value as Sort)}>
              {SORTS.map((s) => (
                <option key={s.value} value={s.value}>
                  {s.label}
                </option>
              ))}
            </select>
          </div>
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
            <button type="submit">Ask</button>
          </form>
          {askNote && <div className="note">{askNote}</div>}
        </div>
        <div className="results">
          {error && <div className="error">{error}</div>}
          {loading && results.length === 0 && <div className="muted pad">Searching…</div>}
          {!loading && !error && results.length === 0 && <div className="muted pad">No models found.</div>}
          {results.map((m) => {
            // Sibling repos that differ only in quantization are one entry.
            const [author, name] = (m.family || m.repo).split("/");
            const lib = m.members.flatMap((r) => inLibrary[r] ?? []);
            const grouped = m.members.length > 1;
            return (
              <button
                key={m.repo}
                className="result"
                onClick={() => onOpen(m.repo)}
              >
                <div className="result-title">
                  <span className="name">{name}</span>
                  {lib.length > 0 && <span className="badge lib" title={lib.join(", ")}>in library</span>}
                </div>
                <div className="result-meta">
                  <span className="author">{author}</span>
                  <span title="downloads">↓ {compact(m.downloads)}</span>
                  <span title="likes">♥ {compact(m.likes)}</span>
                  <span title="last modified">{ago(m.last_modified)}</span>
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
                  {m.pipeline_tag && <span className="badge">{m.pipeline_tag}</span>}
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

// Discover: LM Studio–style model browser (docs/model-browser.md).
import { useEffect, useMemo, useRef, useState } from "react";
import Markdown from "react-markdown";
import { api, ago, compact, gb, type Format, type ModelDetail, type ModelSummary, type Sort } from "../api";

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

export default function Discover() {
  const [query, setQuery] = useState("");
  const [format, setFormat] = useState<Format>("mlx");
  const [sort, setSort] = useState<Sort>("downloads");
  const [results, setResults] = useState<ModelSummary[]>([]);
  const [inLibrary, setInLibrary] = useState<Record<string, string[]>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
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
        api.lookup(r.map((m) => m.repo)).then(setInLibrary).catch(() => setInLibrary({}));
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
      <section className="results-pane">
        <div className="searchbar">
          <input
            autoFocus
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
            const [author, name] = m.repo.split("/");
            const lib = inLibrary[m.repo];
            return (
              <button
                key={m.repo}
                className={`result ${selected === m.repo ? "selected" : ""}`}
                onClick={() => setSelected(m.repo)}
              >
                <div className="result-title">
                  <span className="name">{name}</span>
                  {lib && <span className="badge lib" title={lib.join(", ")}>in library</span>}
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
                  {m.pipeline_tag && <span className="badge">{m.pipeline_tag}</span>}
                  {m.gated ? <span className="badge warn">gated</span> : null}
                </div>
              </button>
            );
          })}
        </div>
      </section>
      <section className="detail-pane">
        {selected ? <Detail repo={selected} /> : <Empty />}
      </section>
    </div>
  );
}

function Empty() {
  return (
    <div className="empty">
      <h2>Discover models</h2>
      <p className="muted">
        Search Hugging Face on the left, pick a result, then choose a variant. MLX and GGUF variants
        show size and whether they fit the inference host's memory budget.
      </p>
    </div>
  );
}

function Detail({ repo }: { repo: string }) {
  const [detail, setDetail] = useState<ModelDetail | null>(null);
  const [card, setCard] = useState<string | null>(null);
  const [tab, setTab] = useState<"variants" | "card">("variants");
  const [error, setError] = useState<string | null>(null);
  const [chosen, setChosen] = useState<string | null>(null);
  const [yaml, setYaml] = useState<string | null>(null);
  const [advice, setAdvice] = useState<string | null>(null);
  const [summary, setSummary] = useState<Awaited<ReturnType<typeof api.summarize>> | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  useEffect(() => {
    setDetail(null);
    setCard(null);
    setError(null);
    setChosen(null);
    setYaml(null);
    setAdvice(null);
    setSummary(null);
    api.detail(repo).then(setDetail).catch((e) => setError(String(e)));
    api.card(repo).then(setCard).catch(() => setCard(""));
  }, [repo]);

  const chosenVariant = useMemo(
    () => detail?.variants.find((v) => v.key === chosen) ?? null,
    [detail, chosen],
  );

  async function run<T>(label: string, fn: () => Promise<T>, done: (v: T) => void) {
    setBusy(label);
    try {
      done(await fn());
    } catch (e) {
      setAdvice(String(e));
    } finally {
      setBusy(null);
    }
  }

  if (error) return <div className="error pad">{error}</div>;
  if (!detail) return <div className="muted pad">Loading {repo}…</div>;

  const s = detail.summary;
  return (
    <div className="detail">
      <header>
        <div className="crumbs">{s.author}</div>
        <h2>{repo.split("/")[1]}</h2>
        <div className="result-meta">
          <span>↓ {compact(s.downloads)}</span>
          <span>♥ {compact(s.likes)}</span>
          <span>updated {ago(s.last_modified)}</span>
          {detail.license && <span className="badge">license: {detail.license}</span>}
          {detail.revision && (
            <span className="mono" title="commit a lock would pin">@{detail.revision.slice(0, 10)}</span>
          )}
          <a href={`https://huggingface.co/${repo}`} target="_blank" rel="noreferrer">
            Hugging Face ↗
          </a>
        </div>
        {detail.base_model.length > 0 && (
          <div className="muted small">Base: {detail.base_model.join(", ")}</div>
        )}
      </header>

      <div className="tabs">
        <button className={tab === "variants" ? "on" : ""} onClick={() => setTab("variants")}>
          Variants ({detail.variants.length})
        </button>
        <button className={tab === "card" ? "on" : ""} onClick={() => setTab("card")}>
          Model card
        </button>
      </div>

      {tab === "variants" && (
        <div>
          <div className="row toolbar">
            <button
              disabled={busy !== null}
              onClick={() =>
                run("recommend", () => api.recommend(repo), (r) => {
                  if (r.variant) setChosen(r.variant);
                  setAdvice(r.valid ? `Assistant suggests ${r.variant}: ${r.reason}` : `No valid pick: ${r.reason}`);
                })
              }
            >
              {busy === "recommend" ? "Thinking…" : "Recommend a variant"}
            </button>
            <span className="muted small">Fit is against the configured memory budget; context length changes the real need.</span>
          </div>
          {advice && <div className="note">{advice}</div>}
          <table className="variants">
            <thead>
              <tr>
                <th>Variant</th>
                <th>Format</th>
                <th className="num">Size</th>
                <th>Fit</th>
                <th className="num">Files</th>
                <th>Dependencies</th>
              </tr>
            </thead>
            <tbody>
              {detail.variants.map((v) => (
                <tr
                  key={v.key}
                  className={chosen === v.key ? "selected" : ""}
                  onClick={() => {
                    setChosen(v.key);
                    setYaml(null);
                  }}
                >
                  <td className="mono">{v.quantization ?? v.key}</td>
                  <td>{v.format}</td>
                  <td className="num">{gb(v.total_bytes)}</td>
                  <td>
                    <span className={`fit fit-${v.fit}`}>{v.fit.replace("-", " ")}</span>
                  </td>
                  <td className="num">{v.files.length}</td>
                  <td className="small">{v.dependencies.map((d) => d.path).join(", ") || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {chosenVariant && (
            <div className="add-panel">
              <div className="row">
                <strong>{chosenVariant.quantization ?? chosenVariant.key}</strong>
                <span className="muted">{gb(chosenVariant.total_bytes)}</span>
                <button
                  className="primary"
                  disabled={busy !== null}
                  onClick={() => run("yaml", () => api.registryEntry(repo, chosenVariant.key), setYaml)}
                >
                  Prepare registry entry
                </button>
              </div>
              <p className="muted small">
                Phase 0: paste this into the registry, <code>storage/models.yml</code>, then run{" "}
                <code>hfsync.py plan</code>. "Add to registry" arrives in phase 2.
              </p>
              {yaml && (
                <div className="yaml">
                  <button className="copy" onClick={() => navigator.clipboard.writeText(yaml)}>
                    Copy
                  </button>
                  <pre>{yaml}</pre>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {tab === "card" && (
        <div>
          <div className="row toolbar">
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
              <Markdown>{stripFrontMatter(card)}</Markdown>
            ) : (
              <div className="muted">This repository has no model card.</div>
            )}
          </article>
        </div>
      )}
    </div>
  );
}

function List({ title, items }: { title: string; items: string[] }) {
  return (
    <div>
      <h4>{title}</h4>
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

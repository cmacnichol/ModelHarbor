// The model page's address: #model/<owner>/<repo>, optionally followed by the commit and the
// variant to open it at (`?revision=<commit>&format=<format>&quantization=<label>`). The Library's
// Download again link uses it so the page opens at the removed model's own commit and variant,
// and one click on Download restores that same artifact entry (issue 104). Opening the page
// never starts a download: the click on Download is the approval. The Library's Model card link
// uses the same form with `show=card`, which scrolls the page to the model card (issue 283).

// The commit and variant an address asks for, and the part of the page to show; null fields are
// not asked for.
export interface ModelAt {
  revision: string | null;
  format: string | null;
  quantization: string | null;
  show: "card" | null;
}

// Only the fields the link reads.
interface Entry {
  repo: string;
  revision: string | null;
  format: string;
  quantization: string | null;
}

interface VariantLike {
  id: string;
  repo: string;
  revision: string | null;
  format: string;
  quantization: string | null;
  library_format?: string | null;
}

const COMMIT = /^[0-9a-f]{40}$/i;

export const noModelAt = (): ModelAt => ({ revision: null, format: null, quantization: null, show: null });

// Download again: the model page of an artifact at its own commit and variant, when it has a commit.
export function downloadAgainHref(a: Entry): string {
  const base = `#model/${a.repo}`;
  if (!a.revision) return base;
  const q = new URLSearchParams({ revision: a.revision, format: a.format });
  if (a.quantization) q.set("quantization", a.quantization);
  return `${base}?${q}`;
}

// Model card: the model page of an artifact at its own commit and variant, scrolled to the card.
// Without a commit it is the newest one. Null for a local artifact, which has no source.
export function modelCardHref(a: Entry): string | null {
  if (a.repo.startsWith("local/")) return null;
  const q = new URLSearchParams();
  if (a.revision) q.set("revision", a.revision);
  q.set("format", a.format);
  if (a.quantization) q.set("quantization", a.quantization);
  q.set("show", "card");
  return `#model/${a.repo}?${q}`;
}

// What the part of the address after "?" asks for. A revision that is not a full commit is
// ignored, so a hand-typed address cannot ask the source for an arbitrary branch or tag.
// An unknown `show` is ignored too.
export function parseModelAt(query: string): ModelAt {
  const q = new URLSearchParams(query);
  const revision = q.get("revision");
  return {
    revision: revision && COMMIT.test(revision) ? revision.toLowerCase() : null,
    format: q.get("format") || null,
    quantization: q.get("quantization") || null,
    show: q.get("show") === "card" ? "card" : null,
  };
}

const same = (a: string | null, b: string | null) => (a ?? "").toLowerCase() === (b ?? "").toLowerCase();

// Whether an entry recorded with `format` can be this variant: the source's label for it, or the
// one its entry in the library has when the source labels the same files otherwise. The service
// decides which entry that is (docs/tiering.md, "Update check"), as it does for a download.
export function isRecordedAs(v: Pick<VariantLike, "format" | "library_format">, format: string): boolean {
  return format === v.format || format === v.library_format;
}

// The variant the address asks for: the repository's own, with that format and quantization
// (compared as the update check compares them), at that commit when the variant names one.
// Undefined when the address asks for no variant or the page has none like it.
export function pickVariant<V extends VariantLike>(variants: V[], repo: string, at: ModelAt): V | undefined {
  if (!at.format) return undefined;
  return variants.find(
    (v) =>
      (v.repo === "" || v.repo === repo) &&
      isRecordedAs(v, at.format!) &&
      same(v.quantization, at.quantization) &&
      (!at.revision || !v.revision || v.revision === at.revision),
  );
}

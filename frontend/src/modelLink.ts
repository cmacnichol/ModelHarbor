// The model page's address: #model/<owner>/<repo>, optionally followed by the commit and the
// variant to open it at (`?revision=<commit>&format=<format>&quantization=<label>`). The Library's
// Download again link uses it so the page opens at the removed model's own commit and variant,
// and one click on Download restores that same artifact entry (issue 104). Opening the page
// never starts a download: the click on Download is the approval.

// The commit and variant an address asks for; null fields are not asked for.
export interface ModelAt {
  revision: string | null;
  format: string | null;
  quantization: string | null;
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
}

const COMMIT = /^[0-9a-f]{40}$/i;

export const noModelAt = (): ModelAt => ({ revision: null, format: null, quantization: null });

// Download again: the model page of an artifact at its own commit and variant, when it has a commit.
export function downloadAgainHref(a: Entry): string {
  const base = `#model/${a.repo}`;
  if (!a.revision) return base;
  const q = new URLSearchParams({ revision: a.revision, format: a.format });
  if (a.quantization) q.set("quantization", a.quantization);
  return `${base}?${q}`;
}

// What the part of the address after "?" asks for. A revision that is not a full commit is
// ignored, so a hand-typed address cannot ask the source for an arbitrary branch or tag.
export function parseModelAt(query: string): ModelAt {
  const q = new URLSearchParams(query);
  const revision = q.get("revision");
  return {
    revision: revision && COMMIT.test(revision) ? revision.toLowerCase() : null,
    format: q.get("format") || null,
    quantization: q.get("quantization") || null,
  };
}

const same = (a: string | null, b: string | null) => (a ?? "").toLowerCase() === (b ?? "").toLowerCase();

// The variant the address asks for: the repository's own, with that format and quantization
// (compared as the update check compares them), at that commit when the variant names one.
// Undefined when the address asks for no variant or the page has none like it.
export function pickVariant<V extends VariantLike>(variants: V[], repo: string, at: ModelAt): V | undefined {
  if (!at.format) return undefined;
  return variants.find(
    (v) =>
      (v.repo === "" || v.repo === repo) &&
      v.format === at.format &&
      same(v.quantization, at.quantization) &&
      (!at.revision || !v.revision || v.revision === at.revision),
  );
}

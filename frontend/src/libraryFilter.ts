// The Library's structured filters (issue 142): a pure module, so the rules are unit-tested
// (`npm test`) and the page only renders them. Within one filter a model matches any chosen
// value (two formats: either); across filters it must match every one.
import type { Artifact } from "./api";
import { worksWith } from "./engineChoice.ts";
import { MODEL_TYPES, isModelType, knownTypeLabel, type ModelType } from "./modelType.ts";

export type Flag = "protected" | "in_use" | "held" | "update" | "draft" | "superseded" | "removed";

export const FLAGS: { id: Flag; label: string; hint: string }[] = [
  { id: "protected", label: "Protected", hint: "Cannot be downloaded again; cannot be removed until the mark is cleared" },
  { id: "in_use", label: "In use", hint: "An engine has it loaded, or a profile or workload points to it" },
  { id: "held", label: "Held", hint: "Its revision is fixed with Hold revision" },
  { id: "update", label: "Update available", hint: "The update check found a newer commit with different files" },
  { id: "draft", label: "Draft", hint: "A speculative-decoding draft: served only with a model it is linked to" },
  { id: "superseded", label: "Superseded", hint: "Its alias moved to a newer revision" },
  { id: "removed", label: "Removed", hint: "Removed from the library, or being removed (shows removed models)" },
];

export interface Filters {
  text: string; // alias, repository, note or a tag contains this, ignoring case
  formats: string[];
  quants: string[];
  tiers: string[]; // a tier holding a verified copy
  policies: string[]; // storage policy
  engines: string[]; // an engine type it is known to work with (verified or compatible)
  types: ModelType[]; // its model type; "unknown" for a model without one
  tags: string[]; // the user's tags, compared ignoring case
  showSuperseded: boolean;
  flags: Flag[]; // every chosen flag must hold
  minGb: number | null; // total size, decimal GB
  maxGb: number | null;
}

export const emptyFilters = (): Filters => ({
  text: "", formats: [], quants: [], tiers: [], policies: [], engines: [], types: [], tags: [],
  showSuperseded: false, flags: [], minGb: null, maxGb: null,
});

// Tags compare ignoring case and extra white space, by the same key as the service's
// (`key` in catalog/tags.py): what it holds to be one tag is one tag here.
export const tagKey = (tag: string) => tag.trim().split(/\s+/).join(" ").toLowerCase();
export const sameTag = (a: string, b: string) => tagKey(a) === tagKey(b);
export const hasTag = (tags: string[], tag: string) => tags.some((t) => sameTag(t, tag));
export const tagsInUse = (rows: Artifact[]) => distinct(rows.flatMap((a) => a.tags));

export const toggleTag = (f: Filters, tag: string): Filters => ({
  ...f, tags: hasTag(f.tags, tag) ? f.tags.filter((t) => !sameTag(t, tag)) : [...f.tags, tag],
});

// After a tag was renamed (`to`: its name now) or deleted (null) across the library: a filter
// on it follows the new name, once, or drops it.
export function followTag(f: Filters, tag: string, to: string | null): Filters {
  if (!hasTag(f.tags, tag)) return f;
  const rest = f.tags.filter((t) => !sameTag(t, tag) && !(to !== null && sameTag(t, to)));
  return { ...f, tags: to === null ? rest : [...rest, to] };
}

// A type the service did not send, or one this page does not know, is unknown, as its badge says.
const typeOf = (a: Artifact): ModelType => (a.model_type && isModelType(a.model_type) ? a.model_type : "unknown");
export const typeName = (type: ModelType) => knownTypeLabel(type) ?? "Unknown";
export const typesInUse = (rows: Artifact[]) => MODEL_TYPES.filter((t) => rows.some((a) => typeOf(a) === t));

const FLAG_TEST: Record<Flag, (a: Artifact) => boolean> = {
  protected: (a) => a.protected,
  in_use: (a) => a.in_use.length > 0,
  held: (a) => a.held,
  update: (a) => a.update?.state === "available",
  draft: (a) => a.role === "draft",
  superseded: (a) => a.superseded,
  removed: (a) => a.removed !== null,
};

const textMatches = (a: Artifact, text: string) =>
  [a.label, a.repo, a.note ?? "", ...a.tags].some((s) => s.toLowerCase().includes(text));

// Who published the model: the owner part of its repository name. A local artifact has no
// source, so no author.
export function authorOf(a: Artifact): string | null {
  const slash = a.repo.indexOf("/");
  return slash > 0 && !a.repo.startsWith("local/") ? a.repo.slice(0, slash) : null;
}
// A model without an author sorts as an empty one, as a model of unknown size sorts smallest.
export const byAuthor = (a: Artifact, b: Artifact) => (authorOf(a) ?? "").localeCompare(authorOf(b) ?? "");

// Visibility is applied separately so the page can also count the models before filtering.
export function matches(a: Artifact, f: Filters): boolean {
  const text = f.text.trim().toLowerCase();
  if (text && !textMatches(a, text)) return false;
  if (f.formats.length && !f.formats.includes(a.format)) return false;
  if (f.quants.length && !(a.quantization !== null && f.quants.includes(a.quantization))) return false;
  if (f.policies.length && !f.policies.includes(a.storage_policy)) return false;
  if (f.engines.length && !worksWith(a).some((t) => f.engines.includes(t))) return false;
  if (f.types.length && !f.types.includes(typeOf(a))) return false;
  if (f.tags.length && !f.tags.some((t) => hasTag(a.tags, t))) return false;
  if (f.tiers.length && !a.copies.some((c) => c.state === "verified" && f.tiers.includes(c.tier))) return false;
  if (f.minGb !== null || f.maxGb !== null) {
    if (a.total_bytes === null) return false; // no known size cannot be in a range
    const gb = a.total_bytes / 1e9;
    if (f.minGb !== null && gb < f.minGb) return false;
    if (f.maxGb !== null && gb > f.maxGb) return false;
  }
  return f.flags.every((flag) => FLAG_TEST[flag](a));
}

// A removed model is listed when asked for with Show removed or the Removed flag; one still
// being removed is always listed, so a model never looks gone while a copy of it is left.
export const visible = (a: Artifact, showRemoved: boolean, f: Filters) =>
  (!a.superseded || f.showSuperseded || f.flags.includes("superseded")) &&
  (showRemoved || f.flags.includes("removed") || a.removed !== "removed");

export function apply(rows: Artifact[], f: Filters, showRemoved: boolean): Artifact[] {
  return rows.filter((a) => visible(a, showRemoved, f) && matches(a, f));
}

export function quickViews(rows: Artifact[], filters: Filters, showRemoved: boolean) {
  const base = apply(rows, { ...filters, flags: [] }, showRemoved);
  const views: [string, Flag?][] = [
    ["All models"], ["In use", "in_use"], ["Updates", "update"], ["Protected", "protected"], ["Held", "held"],
  ];
  return views.map(([label, flag]) => ({
    label,
    filters: { ...filters, flags: flag ? [flag] : [] },
    count: flag ? base.filter(FLAG_TEST[flag]).length : base.length,
  }));
}

export const activeCount = (f: Filters) =>
  (f.text.trim() ? 1 : 0) + f.formats.length + f.quants.length + f.tiers.length + f.policies.length +
  f.engines.length + f.types.length + f.tags.length +
  Number(f.showSuperseded) + f.flags.length + (f.minGb !== null ? 1 : 0) + (f.maxGb !== null ? 1 : 0);

// The distinct values a filter can offer, from the catalog itself.
export const distinct = (values: (string | null)[]) =>
  [...new Set(values.filter((v): v is string => v !== null && v !== ""))].sort((a, b) => a.localeCompare(b));

// ---- the URL: `#library?format=gguf&tier=nas-flash&is=held&min=10&sort=size&desc=1`
export type SortKey = "alias" | "author" | "size" | "last_used" | "requests";
export interface SortState { key: SortKey; desc: boolean }
const SORT_KEYS: SortKey[] = ["alias", "author", "size", "last_used", "requests"];

export function toQuery(f: Filters, sort: SortState | null, showRemoved = false): string {
  const p = new URLSearchParams();
  if (f.text.trim()) p.set("q", f.text.trim());
  for (const v of f.formats) p.append("format", v);
  for (const v of f.quants) p.append("quant", v);
  for (const v of f.tiers) p.append("tier", v);
  for (const v of f.policies) p.append("policy", v);
  for (const v of f.engines) p.append("engine", v);
  for (const v of f.types) p.append("type", v);
  for (const v of f.tags) p.append("tag", v);
  if (f.showSuperseded) p.set("showSuperseded", "1");
  if (showRemoved) p.set("showRemoved", "1");
  for (const v of f.flags) p.append("is", v);
  if (f.minGb !== null) p.set("min", String(f.minGb));
  if (f.maxGb !== null) p.set("max", String(f.maxGb));
  if (sort) {
    p.set("sort", sort.key);
    if (sort.desc) p.set("desc", "1");
  }
  const s = p.toString();
  return s ? `?${s}` : "";
}

const num = (v: string | null) => {
  if (v === null || v.trim() === "") return null;
  const n = Number(v);
  return Number.isFinite(n) && n >= 0 ? n : null;
};

// Reads what toQuery wrote; anything unknown or malformed is ignored.
export function fromQuery(query: string): { filters: Filters; sort: SortState | null; showRemoved: boolean } {
  const p = new URLSearchParams(query.startsWith("?") ? query.slice(1) : query);
  const known = new Set<string>(FLAGS.map((x) => x.id));
  const key = p.get("sort") as SortKey | null;
  return {
    filters: {
      text: p.get("q") ?? "",
      formats: p.getAll("format"),
      quants: p.getAll("quant"),
      tiers: p.getAll("tier"),
      policies: p.getAll("policy"),
      engines: p.getAll("engine"),
      types: p.getAll("type").filter(isModelType).filter((v, i, all) => all.indexOf(v) === i),
      tags: p.getAll("tag").filter((v, i, all) => v.trim() !== "" && all.findIndex((x) => sameTag(x, v)) === i),
      showSuperseded: p.get("showSuperseded") === "1",
      flags: p.getAll("is").filter((v): v is Flag => known.has(v)),
      minGb: num(p.get("min")),
      maxGb: num(p.get("max")),
    },
    sort: key && SORT_KEYS.includes(key) ? { key, desc: p.get("desc") === "1" } : null,
    showRemoved: p.get("showRemoved") === "1",
  };
}

// One removable chip per active filter value, for the page to list.
export interface Chip { label: string; remove: (f: Filters) => Filters }
export function chips(f: Filters): Chip[] {
  const out: Chip[] = [];
  if (f.text.trim()) out.push({ label: `"${f.text.trim()}"`, remove: (x) => ({ ...x, text: "" }) });
  for (const v of f.formats) out.push({ label: `format ${v}`, remove: (x) => ({ ...x, formats: x.formats.filter((y) => y !== v) }) });
  for (const v of f.quants) out.push({ label: `quant ${v}`, remove: (x) => ({ ...x, quants: x.quants.filter((y) => y !== v) }) });
  for (const v of f.tiers) out.push({ label: `on ${v}`, remove: (x) => ({ ...x, tiers: x.tiers.filter((y) => y !== v) }) });
  for (const v of f.policies) out.push({ label: `policy ${v}`, remove: (x) => ({ ...x, policies: x.policies.filter((y) => y !== v) }) });
  for (const v of f.engines) out.push({ label: `engine ${v}`, remove: (x) => ({ ...x, engines: x.engines.filter((y) => y !== v) }) });
  for (const v of f.types) out.push({ label: `type ${typeName(v)}`, remove: (x) => ({ ...x, types: x.types.filter((y) => y !== v) }) });
  for (const v of f.tags) out.push({ label: `tag ${v}`, remove: (x) => ({ ...x, tags: x.tags.filter((y) => y !== v) }) });
  if (f.showSuperseded) out.push({ label: "Show superseded", remove: (x) => ({ ...x, showSuperseded: false }) });
  for (const v of f.flags) {
    const label = FLAGS.find((x) => x.id === v)?.label ?? v;
    out.push({ label, remove: (x) => ({ ...x, flags: x.flags.filter((y) => y !== v) }) });
  }
  if (f.minGb !== null) out.push({ label: `at least ${f.minGb} GB`, remove: (x) => ({ ...x, minGb: null }) });
  if (f.maxGb !== null) out.push({ label: `at most ${f.maxGb} GB`, remove: (x) => ({ ...x, maxGb: null }) });
  return out;
}

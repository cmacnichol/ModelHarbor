// Which repository a variant comes from, said briefly, on a page that combines a model
// family's repositories (docs/model-browser.md, "Model families"). Two repositories of one
// family can hold the same quantization, so a row names its own.

export interface SourcedVariant {
  repo: string;
  key: string;
  format: string;
  quantization: string | null;
}

// What the repository's name adds to the family's (`GGUF`, `RCO-Imatrix-GGUF`), its whole
// name when it is not named after the family, or the variant's format when the name adds
// nothing (the family's base repository). Null when every variant is from one repository,
// or when it would only repeat the quantization the row already shows (`Model-4bit`).
export function variantSource(v: SourcedVariant, family: string, variants: SourcedVariant[]): string | null {
  if (!variants.some((o) => o.repo !== v.repo)) return null;
  const name = v.repo.split("/")[1] ?? v.repo;
  const head = family.split("/")[1] ?? "";
  const named = head !== "" && name.toLowerCase().startsWith(head.toLowerCase());
  const added = named ? name.slice(head.length).replace(/^[-_.]+/, "") : name;
  const source = added || v.format;
  return source.toLowerCase() === (v.quantization ?? v.key).toLowerCase() ? null : source;
}

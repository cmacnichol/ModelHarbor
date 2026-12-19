// The badge for what a variant brings with it: a GGUF projector (`mmproj`), a split build's
// companion table (`ngram`, `engram`), or a build folder's `-mtp` drafter
// (docs/model-browser.md, "Variant parsing").
const TABLE = /(^|[^a-z0-9])e?ngram([^a-z0-9]|$)/i;

export function dependencyBadge(v: { dependencies: { path: string }[] }): string {
  const names = v.dependencies.map((d) => d.path.split("/").pop() ?? "");
  const parts = [];
  if (names.some((n) => n.toLowerCase().includes("mmproj"))) parts.push("projector");
  if (names.some((n) => TABLE.test(n))) parts.push("table");
  return `+ ${parts.join(" + ") || "drafter"}`;
}

// The badge for what a variant brings with it: a GGUF projector (`mmproj`), a build
// folder's `-mtp` drafter, a split build's companion table (`ngram`, `engram`), or a Strata
// build's shared table (`PLE`) and expert profile (docs/model-browser.md, "Variant
// parsing"). Each kind is named once.
const TABLE = /(?<![a-z0-9])(ple|e?ngram)(?![a-z0-9])/;

function kind(path: string): string {
  const name = (path.split("/").pop() ?? "").toLowerCase();
  if (name.includes("mmproj")) return "projector";
  if (name === "expert-profile.bin") return "profile";
  if (name.endsWith(".gguf") && TABLE.test(name)) return "table";
  return "drafter";
}

export function dependencyBadge(v: { dependencies: { path: string }[] }): string {
  const kinds = new Set(v.dependencies.map((d) => kind(d.path)));
  const named = ["table", "profile", "projector", "drafter"].filter((k) => kinds.has(k));
  return `+ ${named.join(", ")}`;
}

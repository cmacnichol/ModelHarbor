// The badge for what a variant brings with it: a GGUF projector (`mmproj`), or a build
// folder's `-mtp` drafter (docs/model-browser.md, "Variant parsing").
export function dependencyBadge(v: { dependencies: { path: string }[] }): string {
  const projector = v.dependencies.some((d) => (d.path.split("/").pop() ?? "").toLowerCase().includes("mmproj"));
  return projector ? "+ projector" : "+ drafter";
}

import type { Tier } from "./api";

export function removalPrompt(t: Pick<Tier, "level" | "name" | "copies">, force: boolean): string {
  const tier = `${t.name} (Tier ${t.level})`;
  if (!force) return `Remove tier ${tier}? It holds no copies.`;
  const count = `${t.copies} ${t.copies === 1 ? "copy" : "copies"}`;
  return `Force Remove ${tier}? ModelHarbor will forget this tier and stop tracking ${count}. ` +
    "Files will remain on disk. Each copy must be verified on a separate archive tier.";
}

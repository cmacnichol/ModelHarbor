// What the Library says about a model whose copy on the archive tier is only partial: a
// transfer there stopped part way, so there are files but no verified archive copy
// (docs/tiering.md, "A partial archive copy"). Null for every other model.
import type { Artifact, Tier } from "./api";

export function partialArchive(
  a: Pick<Artifact, "archive"> & { copies: { tier: string; state: string }[] },
  tiers: Pick<Tier, "name" | "role">[],
): string | null {
  // No archive state: no archive tier, or a superseded or removed model, which needs no copy.
  if (!a.archive || a.archive.state === "archived") return null;
  const archive = tiers.find((t) => t.role === "archive");
  if (a.copies.find((c) => c.tier === archive?.name)?.state !== "partial") return null;
  return `No verified archive copy: ${a.archive.detail ?? "the copy there is partial"}.`;
}

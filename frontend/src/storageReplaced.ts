// The words of the Tiers page's Storage replaced confirmation, and of the Library for a copy
// that was marked missing by it (docs/tiering.md, "Storage that was replaced").
import type { Artifact, LostCopy } from "./api";

// Models with no other verified copy; one being removed from the library is not lost.
export const noOtherCopy = (copies: LostCopy[]) => copies.filter((c) => c.others.length === 0 && !c.removed);

export function comesBack(c: LostCopy): string {
  if (c.removed) return "is being removed from the library: nothing brings it back";
  const from = c.source ? `copied from ${c.source}` : "downloaded from its source";
  if (c.back === "now") return `${from} without a further approval`;
  if (c.back === "approval") return `${from} after your approval in Transfers`;
  if (c.back === "later") return `not yet: ${c.note ?? "its rule waits"}`;
  if (c.back === "waits") return `cannot come back now: ${c.note ?? "no reason given"}`;
  if (c.others.length > 0) return `on ${c.others.join(", ")}; comes back when it is requested`;
  return c.local ? "cannot be downloaded again" : "download it again to get it back";
}

export function missingCopies(
  a: Pick<Artifact, "removed"> & { copies: { tier: string; state: string }[] },
): { label: string; text: string } | null {
  const gone = a.copies.filter((c) => c.state === "missing").map((c) => c.tier);
  if (gone.length === 0 || a.removed) return null;
  const why = `Its files on ${gone.join(", ")} are gone: the storage was replaced or emptied.`;
  return a.copies.some((c) => c.state === "verified")
    ? { label: "copy missing", text: why }
    : { label: "no verified copy", text: `${why} No verified copy is left on another tier.` };
}

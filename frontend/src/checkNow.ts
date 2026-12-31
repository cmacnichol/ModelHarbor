// What Check now did, for the line above the Library (docs/tiering.md, "Update check"): the
// models checked, and at a rate limit those it did not reach, which keep their previous result.
// Pure, so the text is unit-tested.
import type { Artifact, UpdateCheck } from "./api";
import { missingFiles } from "./updateText.ts";

const models = (n: number) => `${n} model${n === 1 ? "" : "s"}`;
const names = (rows: Artifact[]) => rows.map((x) => x.label).join(", ");

export function waitText(seconds: number): string {
  const s = Math.max(1, Math.ceil(seconds));
  if (s <= 90) return `${s} second${s === 1 ? "" : "s"}`;
  return `${Math.ceil(s / 60)} minutes`;
}

// `one`: the model Check now was clicked for; without it, every model was asked for.
export function checkedMessage(out: UpdateCheck, one?: Artifact | null): string {
  const wait = out.retry_after === null ? "" : ` It asks to wait ${waitText(out.retry_after)}.`;
  const found = out.checked.filter((x) => ["available", "held", "retired"].includes(x.update?.state ?? ""));
  const failed = out.checked.filter((x) => x.update?.state === "error");
  if (one) {
    if (out.not_reached.length) return `${one.label}: not checked: the source is limiting requests.${wait}`;
    if (found.length && missingFiles(found[0]))
      return `${one.label}: the source lists files this model lacks at its own commit.`;
    if (found.length) return `${one.label}: an update is on the source.`;
    if (failed.length) return `${one.label}: not checked: ${failed[0].update?.error ?? "the source did not answer"}.`;
    return `${one.label}: no update.`;
  }
  const checked =
    `Checked ${models(out.checked.length)}: ${found.length} with an update` +
    (failed.length ? `, ${failed.length} not checked (${names(failed)})` : "") +
    ".";
  if (!out.rate_limited) return checked;
  const left = out.not_reached.length;
  return (
    `${checked} The source is limiting requests` +
    (left ? `: ${models(left)} ${left === 1 ? "was" : "were"} not checked (${names(out.not_reached)}).` : ".") +
    wait
  );
}

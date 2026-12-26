// What the Library and the model page say about an update that was found
// (docs/model-browser.md, "Updates in the Library").
import type { Artifact, Mode } from "./api";

type Updated = Pick<Artifact, "update" | "model_type">;

const REBUILD =
  "Indexes built with the older revision may have to be rebuilt, even when the vector size is the same.";

// Whether the update rule applies this update without the user. `mode` is the rule's; null when
// it is not known. An older service sends no `asks_first`, and applies every update.
export function appliesItself(a: Updated, mode: Mode | null): boolean {
  return mode === "auto" && a.update?.state === "available" && !a.update.asks_first;
}

// Why the rule, although automatic, leaves this update to the user; "" when it does not.
export function asksFirstText(a: Updated, mode: Mode | null): string {
  if (mode !== "auto" || a.update?.state !== "available" || !a.update.asks_first) return "";
  return a.model_type === "embedding"
    ? "The update rule does not apply it by itself: this is an embedding model, so it waits for your approval."
    : "The update rule does not apply it by itself: the source has not settled what type of model this is, " +
        "so it waits for your approval.";
}

// The warning beside Update: for an embedding model only.
export function updateWarning(a: Updated): string {
  return a.model_type === "embedding" ? REBUILD : "";
}

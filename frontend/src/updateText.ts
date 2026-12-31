// What the Library and the model page say about an update that was found
// (docs/model-browser.md, "Updates in the Library").
import type { Artifact, Mode } from "./api";

type Updated = Pick<Artifact, "update" | "model_type">;
type Locked = Pick<Artifact, "update" | "revision">;

const REBUILD =
  "Indexes built with the older revision may have to be rebuilt, even when the vector size is the same.";
const REBUILD_FILES =
  "The added files can change how text is split into tokens, so indexes built without them may have to be rebuilt.";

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
export function updateWarning(a: Updated & Partial<Locked>): string {
  if (a.model_type !== "embedding") return "";
  return missingFiles(a) ? REBUILD_FILES : REBUILD;
}

// The files the source lists at the model's own commit and its entry lacks: Update adds them to
// every copy, and nothing else changes. null for an update to another commit, and for none.
export function missingFiles(a: Partial<Locked>): string[] | null {
  const u = a.update;
  if (!u || !["available", "retired"].includes(u.state) || !u.files.length) return null;
  return u.latest_revision && u.latest_revision === a.revision ? u.files : null;
}

export function missingText(files: string[]): string {
  const more = files.length > 8 ? ` and ${files.length - 8} more` : "";
  return (
    `The source lists ${files.length === 1 ? "a file" : `${files.length} files`} this model lacks at its own commit: ` +
    `${files.slice(0, 8).join(", ")}${more}.`
  );
}

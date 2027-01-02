import type { Draft } from "./api";

/** What to say about the Splash draft, or the codec, that goes with a model. */
export function draftText(draft: Draft, what = "Splash draft"): string {
  if (draft.note) return draft.note;
  return draft.job
    ? `Downloading its ${what}, ${draft.alias}, too.`
    : `The library has its ${what}, ${draft.alias}.`;
}

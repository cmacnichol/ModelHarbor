import type { Draft } from "./api";

/** What to say about the Splash draft that goes with a model. */
export function draftText(draft: Draft): string {
  if (draft.note) return draft.note;
  return draft.job
    ? `Downloading its Splash draft, ${draft.alias}, too.`
    : `The library has its Splash draft, ${draft.alias}.`;
}

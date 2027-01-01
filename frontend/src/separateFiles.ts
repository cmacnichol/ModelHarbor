// What the model page says before a download about a variant that holds several separate model
// files (docs/model-browser.md, "Variant parsing"; issue 457). They can be parts of one model,
// so the text never calls the variant broken. Pure, so it is unit-tested (`npm test`).

import type { Artifact, OtherFile } from "./api";

// `size` is the variant's total as the page shows it. Null when there is nothing to say.
// `have`: the library has this variant at this commit, and addedText says what Download fetches.
export function separateFilesText(count: number | undefined, size: string, have = false): string | null {
  if (!count || count < 2) return null;
  return (
    `This variant holds ${count} separate model files. They can be parts of one model, or different models: ` +
    `ModelHarbor cannot tell from their names. ` +
    (have ? "" : `Download fetches all of them, ${size} in total. `) +
    "See Files below and the model card."
  );
}

function named(files: OtherFile[], size: (bytes: number) => string): string {
  const more = files.length > 5 ? ` and ${files.length - 5} more` : "";
  const shown = files.slice(0, 5).map((f) => `${f.path}${f.parts > 1 ? ` (${f.parts} parts)` : ""}, ${size(f.size)}`);
  return shown.join("; ") + more;
}

const total = (files: OtherFile[]) => files.reduce((sum, f) => sum + f.size, 0);

// What the Library and the model page say about model files the source has beside the entry's own
// (docs/tiering.md, "An entry's own model files"). "" when there are none.
export function otherVersionsText(files: OtherFile[] | undefined, size: (bytes: number) => string): string {
  if (!files?.length) return "";
  const one = files.length === 1;
  return (
    `The source has ${one ? "another model file" : `${files.length} other model files`} of this variant: ${named(files, size)}. ` +
    `${one ? "It is another version, or a part" : "They are other versions, or parts"} this model needs. ` +
    `An update never fetches ${one ? "it" : "them"}; Download on the model page does.`
  );
}

// The files of `lacks` that `entry` does not have by now: one added since the page was read is out.
export function stillLacked(lacks: OtherFile[] | undefined, entry: Pick<Artifact, "files"> | undefined): OtherFile[] {
  const have = new Set((entry?.files ?? []).map((f) => f.path));
  return (lacks ?? []).filter((f) => !have.has(f.path));
}

// What a Download brings to an entry that lacks model files. `copies`: the tiers with a verified
// copy, when the entry is at the same commit, where the files are added to each; null for a
// download of another commit, or of a model without a copy.
export function addedText(
  files: OtherFile[], alias: string, copies: string[] | null, size: (bytes: number) => string,
): string {
  if (!files.length) return "";
  const what = files.length === 1 ? "a model file" : `${files.length} model files`;
  return (
    `Download also fetches ${what} that ${alias} does not have: ${named(files, size)}. ` +
    (copies?.length
      ? `${size(total(files))} is added to every copy (${copies.join(", ")}), and nothing there is replaced. `
      : "") +
    "From then on updates follow " + (files.length === 1 ? "it" : "them") + " too."
  );
}

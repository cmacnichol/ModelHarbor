// What the model page says before a download about a variant that holds several separate model
// files (docs/model-browser.md, "Variant parsing"; issue 457). They can be parts of one model,
// so the text never calls the variant broken. Pure, so it is unit-tested (`npm test`).

// `size` is the variant's total as the page shows it. Null when there is nothing to say.
export function separateFilesText(count: number | undefined, size: string): string | null {
  if (!count || count < 2) return null;
  return (
    `This variant holds ${count} separate model files. They can be parts of one model, or different models: ` +
    `ModelHarbor cannot tell from their names. Download fetches all of them, ${size} in total. ` +
    "See Files below and the model card."
  );
}

import assert from "node:assert/strict";
import { test } from "node:test";
import { separateFilesText } from "./separateFiles.ts";

test("several separate model files are counted, with the total size and both readings", () => {
  const text = separateFilesText(65, "138.0 GB") ?? "";
  assert.match(text, /65 separate model files/);
  assert.match(text, /138\.0 GB in total/);
  assert.match(text, /parts of one model, or different models/);
});

test("one model file, or an older service that does not say, gives no text", () => {
  assert.equal(separateFilesText(0, "4.00 GB"), null);
  assert.equal(separateFilesText(1, "4.00 GB"), null);
  assert.equal(separateFilesText(undefined, "4.00 GB"), null);
});

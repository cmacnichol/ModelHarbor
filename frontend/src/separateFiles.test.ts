import assert from "node:assert/strict";
import { test } from "node:test";
import { addedText, otherVersionsText, separateFilesText, stillLacked } from "./separateFiles.ts";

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

const gb = (n: number) => `${n} GB`;
const ud = { path: "m-UD-Q4.gguf", size: 36, parts: 1 };
const set = { path: "x-Q4-00001-of-00003.gguf", size: 90, parts: 3 };

test("other model files are named with their size, and are no update", () => {
  const text = otherVersionsText([ud], gb);
  assert.match(text, /another model file of this variant: m-UD-Q4\.gguf, 36 GB\./);
  assert.match(text, /another version, or a part this model needs/);
  assert.match(text, /never fetches it/);
  assert.match(otherVersionsText([ud, set], gb), /2 other model files.*x-Q4-00001-of-00003\.gguf \(3 parts\), 90 GB/);
  assert.match(otherVersionsText(Array(41).fill(ud), gb), /and 36 more/);
  assert.equal(otherVersionsText([], gb), "");
  assert.equal(otherVersionsText(undefined, gb), "");
});

test("a download says what it adds to the model in the library", () => {
  const same = addedText([ud, set], "m", ["ssd", "flash"], gb);
  assert.match(same, /also fetches 2 model files that m does not have/);
  assert.match(same, /126 GB is added to every copy \(ssd, flash\)/);
  assert.doesNotMatch(addedText([ud], "m", null, gb), /every copy/);
  assert.equal(addedText([], "m", ["ssd"], gb), "");
  assert.doesNotMatch(separateFilesText(2, "74 GB", true) ?? "", /Download fetches/);
});

test("a file the entry got since is no longer said", () => {
  assert.deepEqual(stillLacked([ud, set], { files: [{ path: ud.path, size: 36, sha256: null }] }), [set]);
  assert.deepEqual(stillLacked(undefined, undefined), []);
});

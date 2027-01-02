import assert from "node:assert/strict";
import { test } from "node:test";
import { soundLabels, soundNotices } from "./soundLabels.ts";

const texts = (f: Parameters<typeof soundLabels>[0]) => soundLabels(f).map((l) => l.text);

test("a speech model names its engine and the codec it needs", () => {
  assert.deepEqual(texts({ engines: ["crispasr"], needs: "codec" }), ["for CrispASR", "needs a codec"]);
  assert.deepEqual(texts({ engines: ["crispasr"], needs: "more" }), ["for CrispASR", "may need more files"]);
  assert.deepEqual(texts({ engines: ["crispasr"], needs: null }), ["for CrispASR"]);
  assert.deepEqual(texts({ engines: ["omlx", "new-engine"] }), ["for oMLX or new-engine"]);
});

test("a codec or voice file is said to be no model, and nothing else", () => {
  assert.deepEqual(texts({ engines: [], part: "codec" }), ["codec, not a model"]);
  assert.deepEqual(texts({ engines: ["crispasr"], part: "voice", needs: "more" }), ["voice file, not a model"]);
});

test("nothing is said of a model no engine is known for", () => {
  assert.deepEqual(texts({ engines: [] }), []);
  assert.deepEqual(texts({}), []); // an older service
});

test("the page says in words what to do about a codec, and nothing for a complete model", () => {
  const [said, ...rest] = soundNotices({ engines: ["crispasr"], needs: "codec" });
  assert.equal(said.warn, false);
  assert.match(said.text, /^Needs a codec\. .*Download brings the codec too and links it/);
  assert.deepEqual(rest, []);
  assert.deepEqual(soundNotices({ engines: ["crispasr"] }), []);
});

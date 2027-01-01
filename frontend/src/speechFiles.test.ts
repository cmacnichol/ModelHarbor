import assert from "node:assert/strict";
import test from "node:test";
import type { SpeechFile } from "./api.ts";
import { shownSpeechFiles } from "./speechFiles.ts";

const file = (over: Partial<SpeechFile>): SpeechFile => ({
  kind: "codec", linked: null, candidates: [], warning: null, ...over,
});
const named = { id: 1, label: "codec", named: true };
const plain = { id: 2, label: "chat", named: false };
const shown = (model_type: "speech" | "text", over: Partial<SpeechFile>) =>
  shownSpeechFiles({ model_type }, [file(over)]).length;

test("a speech model is offered any file, another one only when a file is named as a codec", () => {
  assert.equal(shown("speech", { candidates: [plain] }), 1);
  assert.equal(shown("text", { candidates: [plain] }), 0);
  assert.equal(shown("text", { candidates: [named, plain] }), 1);
});

test("a linked file is always shown, and nothing when there is nothing to choose", () => {
  assert.equal(shown("text", { linked: named }), 1);
  assert.equal(shown("speech", {}), 0);
});

import assert from "node:assert/strict";
import { test } from "node:test";
import type { Engine } from "./api";
import { loadedModels } from "./loadedModels.ts";

const row = (values: Partial<Engine> = {}): Engine =>
  ({ engine: "llama", model: "m.gguf", artifact: "chat-small", loaded: true, busy: false, ...values });

test("a model that is not loaded is left out", () => {
  assert.deepEqual(loadedModels([row({ loaded: false })]), []);
});

test("one artifact two engines report is listed once, busy if either is", () => {
  const got = loadedModels([row(), row({ engine: "front", model: "chat-small", busy: true })]);
  assert.deepEqual(got, [{ model: "m.gguf", artifact: "chat-small", busy: true }]);
});

test("unmatched models are told apart by name", () => {
  const got = loadedModels([row({ artifact: null, model: "a" }), row({ artifact: null, model: "b" })]);
  assert.deepEqual(got.map((m) => m.model), ["a", "b"]);
});

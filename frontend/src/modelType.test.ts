// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { TYPE_FILTERS, knownTypeLabel, modelTypeLabel, type ModelType } from "./modelType.ts";

test("every known type has its label, in a list and on the page", () => {
  const labels: [ModelType, string][] = [
    ["text", "Text"],
    ["embedding", "Embedding"],
    ["reranker", "Reranker"],
    ["image", "Image"],
    ["video", "Video"],
    ["speech", "Speech"],
    ["transcription", "Transcription"],
    ["audio", "Audio"],
    ["other", "Other"],
  ];
  for (const [type, label] of labels) {
    assert.equal(modelTypeLabel(type), label);
    assert.equal(knownTypeLabel(type), label);
  }
});

test("an unknown type is named on the page and has no badge in a list", () => {
  for (const type of ["unknown", undefined, null, "hologram" as ModelType] as const) {
    assert.equal(modelTypeLabel(type), "Unknown type");
    assert.equal(knownTypeLabel(type), null);
  }
});

test("the filter offers Any first, then each type the source has tasks for, by its badge's label", () => {
  assert.deepEqual(TYPE_FILTERS[0], { value: "any", label: "Any type" });
  const types = TYPE_FILTERS.slice(1);
  assert.deepEqual(
    types.map((t) => t.value),
    ["text", "embedding", "reranker", "image", "video", "speech", "transcription", "audio"],
  );
  for (const t of types) assert.equal(t.label, modelTypeLabel(t.value as ModelType));
});

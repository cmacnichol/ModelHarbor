// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { knownTypeLabel, modelTypeLabel, type ModelType } from "./modelType.ts";

test("every known type has its label, in a list and on the page", () => {
  const labels: [ModelType, string][] = [
    ["text", "Text"],
    ["embedding", "Embedding"],
    ["reranker", "Reranker"],
    ["image", "Image"],
    ["video", "Video"],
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

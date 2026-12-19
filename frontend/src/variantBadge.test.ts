// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { dependencyBadge } from "./variantBadge.ts";

test("a GGUF projector and a build folder's drafter are named apart", () => {
  assert.equal(dependencyBadge({ dependencies: [{ path: "mmproj-model-F16.gguf" }] }), "+ projector");
  const drafter = [{ path: "mlx-8bit-mtp/config.json" }, { path: "mlx-8bit-mtp/model.safetensors" }];
  assert.equal(dependencyBadge({ dependencies: drafter }), "+ drafter");
});

test("a split build's companion table is named, beside a projector when it has one", () => {
  const table = { path: "engram/m-engram-Q8_0.gguf" };
  assert.equal(dependencyBadge({ dependencies: [table] }), "+ table");
  assert.equal(dependencyBadge({ dependencies: [{ path: "mmproj-m-F16.gguf" }, table] }), "+ projector + table");
  assert.equal(dependencyBadge({ dependencies: [{ path: "m-ngram-BF16.gguf" }] }), "+ table");
});

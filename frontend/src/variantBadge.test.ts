// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { dependencyBadge } from "./variantBadge.ts";

test("a GGUF projector and a build folder's drafter are named apart", () => {
  assert.equal(dependencyBadge({ dependencies: [{ path: "mmproj-model-F16.gguf" }] }), "+ projector");
  const drafter = [{ path: "mlx-8bit-mtp/config.json" }, { path: "mlx-8bit-mtp/model.safetensors" }];
  assert.equal(dependencyBadge({ dependencies: drafter }), "+ drafter");
});

test("a Strata build names its table and profile", () => {
  const table = { path: "Qwen4-35B-A3B-Chiseled-PLE-FP8.gguf" };
  assert.equal(dependencyBadge({ dependencies: [table, { path: "expert-profile.bin" }] }), "+ table, profile");
  assert.equal(dependencyBadge({ dependencies: [table] }), "+ table");
  assert.equal(dependencyBadge({ dependencies: [table, { path: "mmproj-m-F16.gguf" }] }), "+ table, projector");
  // A name that only contains the letters is no table.
  assert.equal(dependencyBadge({ dependencies: [{ path: "mlx-8bit-mtp/simple.gguf" }] }), "+ drafter");
});

// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import type { Artifact, UpdateState } from "./api.ts";
import { appliesItself, asksFirstText, missingFiles, missingText, updateWarning } from "./updateText.ts";

const art = (model_type: Artifact["model_type"], update: Partial<UpdateState> | null) => ({
  model_type,
  update: update && {
    state: "available" as const, latest_revision: "b".repeat(40), files: [], checked_at: null, error: null, ...update,
  },
});

test("the automatic rule applies an update unless the service says it asks first", () => {
  const text = art("text", { asks_first: false });
  assert.equal(appliesItself(text, "auto"), true);
  assert.equal(appliesItself(text, "propose"), false);
  assert.equal(appliesItself(text, null), false);
  assert.equal(appliesItself(art("text", {}), "auto"), true); // an older service
  assert.equal(appliesItself(art("embedding", { asks_first: true }), "auto"), false);
  assert.equal(appliesItself(art("text", { asks_first: false, state: "retired" }), "auto"), false);
  assert.equal(appliesItself(art("text", null), "auto"), false);
});

test("it says why the update waits, only when the rule would apply another one", () => {
  const embedding = art("embedding", { asks_first: true });
  assert.match(asksFirstText(embedding, "auto"), /embedding model, so it waits for your approval/);
  assert.match(asksFirstText(art("unknown", { asks_first: true }), "auto"), /not settled what type/);
  assert.equal(asksFirstText(embedding, "propose"), "");
  assert.equal(asksFirstText(art("text", { asks_first: false }), "auto"), "");
  assert.equal(asksFirstText(art("embedding", { asks_first: true, state: "held" }), "auto"), "");
});

test("the warning about indexes is for an embedding model only", () => {
  assert.match(updateWarning(art("embedding", { asks_first: true })), /may have to be rebuilt/);
  for (const type of ["text", "reranker", "unknown", undefined] as const)
    assert.equal(updateWarning(art(type, { asks_first: true })), "");
});

test("files missing at the model's own commit are no newer revision", () => {
  const own = "a".repeat(40);
  const lacks = (update: Partial<UpdateState>, type: Artifact["model_type"] = "text") => ({
    ...art(type, { latest_revision: own, files: ["merges.txt"], ...update }), revision: own,
  });
  assert.deepEqual(missingFiles(lacks({})), ["merges.txt"]);
  assert.deepEqual(missingFiles(lacks({ state: "retired" })), ["merges.txt"]);
  assert.equal(missingFiles(lacks({ latest_revision: "b".repeat(40) })), null);
  assert.equal(missingFiles(lacks({ state: "current", files: [] })), null);
  assert.equal(missingFiles(lacks({ state: "error" })), null);
  assert.equal(missingText(["merges.txt"]), "The source lists a file this model lacks at its own commit: merges.txt.");
  assert.match(missingText(["a", "b"]), /lists 2 files this model lacks/);
  assert.doesNotMatch(missingText(["a"]) + updateWarning(lacks({}, "embedding")), /revision/);
  assert.match(updateWarning(lacks({}, "embedding")), /may have to be rebuilt/);
});

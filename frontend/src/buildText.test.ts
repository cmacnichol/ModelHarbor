import assert from "node:assert/strict";
import { test } from "node:test";
import { commitText } from "./buildText.ts";

const COMMIT = "5f".repeat(20);

test("a build names its commit, shortened, and what else there is to say", () => {
  assert.equal(commitText({ commit: COMMIT, commit_note: null }), "commit 5f5f5f5f5f5f");
  assert.equal(commitText({ commit: COMMIT, commit_note: "with uncommitted changes" }),
    "commit 5f5f5f5f5f5f, with uncommitted changes");
});

test("a commit that is not known says why", () => {
  assert.equal(commitText({ commit: null, commit_note: "run from a checkout, not a build" }),
    "commit not known: run from a checkout, not a build");
  assert.match(commitText({ commit: null, commit_note: null }), /does not report it/);
});

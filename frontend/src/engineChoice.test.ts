import assert from "node:assert/strict";
import { test } from "node:test";
import type { EngineSupport } from "./api";
import { chosen, withChoice } from "./engineChoice.ts";

const rows: EngineSupport[] = [
  { type: "omlx", state: "incompatible", last_seen: null },
  { type: "basalt", state: "verified", last_seen: "2026-12-23T00:00:00Z", works: true },
  { type: "splash", state: "compatible", last_seen: null },
];

test("a type is automatic unless the user set it", () => {
  assert.deepEqual(rows.map(chosen), ["not", "works", "auto"]);
});

test("setting one type keeps the others, and never puts a type in both lists", () => {
  assert.deepEqual(withChoice(rows, "splash", "works"), { works: ["basalt", "splash"], not: ["omlx"] });
  assert.deepEqual(withChoice(rows, "basalt", "not"), { works: [], not: ["omlx", "basalt"] });
  assert.deepEqual(withChoice(rows, "omlx", "auto"), { works: ["basalt"], not: [] });
});

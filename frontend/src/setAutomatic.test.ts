// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { byStart, cannotSelect, laterNotes, selection } from "./setAutomatic.ts";

const row = (id: number, over = {}) => ({
  id, superseded: false, removed: null, follows: [] as string[], assigned_tier_id: 2 as number | null, ...over,
});

test("only a current model assigned to a tier can be selected, and the others say why", () => {
  assert.equal(cannotSelect(row(1)), null);
  assert.match(cannotSelect(row(1, { assigned_tier_id: null }))!, /already automatic/);
  assert.match(cannotSelect(row(1, { superseded: true }))!, /superseded/);
  assert.match(cannotSelect(row(1, { removed: "removing" }))!, /removed/);
  assert.match(cannotSelect(row(1, { follows: ["big"] }))!, /follows big/);
});

test("the step is for the picked models that are listed, never for a hidden one", () => {
  const rows = [row(1), row(2), row(3), row(4, { assigned_tier_id: null })];
  const { chosen, hidden } = selection(rows, [rows[0], rows[3]], new Set([1, 2, 4]));
  assert.deepEqual(chosen.map((a) => a.id), [1]);
  assert.equal(hidden, 1);
});

test("actions are grouped by when they start, without empty groups", () => {
  const action = (start: "now" | "approval" | "later") => ({
    op: "copy", artifact: "m", tier: "ssd", source_tier: "flash", bytes: 1, rule: "demand", reason: "requested", start, note: null,
  });
  assert.deepEqual(byStart([action("later"), action("now")]).map((g) => g.label), ["Queued at once", "Not now"]);
  assert.deepEqual(byStart([]), []);
});

test("the notes say what a full serving tier does, and name the models only the archive has", () => {
  const base = { archive_only: [], updates: [], pressure: "propose" as const, window: false };
  assert.equal(laterNotes(base).length, 1);
  assert.match(laterNotes(base)[0], /not automatic, so a full serving tier refuses/);
  assert.match(laterNotes({ ...base, pressure: "auto" })[0], /take other automatic models off/);
  assert.match(laterNotes({ ...base, pressure: "auto", window: true })[0], /outside the housekeeping window/);
  assert.match(laterNotes({ ...base, archive_only: ["a", "b"] })[1], /^2 models here have only an archive copy \(a, b\)/);
  assert.match(laterNotes({ ...base, updates: ["a"] })[1], /a can get the update/);
});

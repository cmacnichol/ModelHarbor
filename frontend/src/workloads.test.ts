// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { aliasesOf, frontDoorWorkloads, namesWorkloads } from "./workloads.ts";

const coding = { name: "coding-default", alias: "coder-large", draft: "coder-draft" };
const writing = { name: "writing-quality", alias: "chat-small", draft: null };
const door = (over: Record<string, unknown> = {}, workloads: Record<string, unknown> | null = {}) => ({
  status: "reachable",
  workloads: workloads && { reported: "2026-12-25T10:00:00+00:00", age_s: 5, entries: [coding, writing], ...workloads },
  ...over,
}) as never;

test("each workload has its name, the artifact it points to and its draft", () => {
  const shown = frontDoorWorkloads(door(), new Set(["coder-large", "coder-draft", "chat-small"]));
  assert.deepEqual(shown?.rows, [
    { name: "coding-default", artifact: { alias: "coder-large", missing: false },
      draft: { alias: "coder-draft", missing: false } },
    { name: "writing-quality", artifact: { alias: "chat-small", missing: false }, draft: null },
  ]);
  assert.equal(shown?.empty, null);
});

test("an alias no artifact has is marked, a draft's too", () => {
  const rows = frontDoorWorkloads(door(), new Set(["chat-small"]))!.rows;
  assert.deepEqual(rows.map((r) => [r.artifact.missing, r.draft?.missing]), [[true, true], [false, undefined]]);
});

test("nothing is marked while the Library's aliases are not known", () => {
  const rows = frontDoorWorkloads(door(), null)!.rows;
  assert.deepEqual(rows.map((r) => r.artifact.missing || r.draft?.missing || false), [false, false]);
});

test("only an answer the last read did not give is an earlier one", () => {
  assert.equal(frontDoorWorkloads(door(), null)!.earlier, null);
  for (const status of ["not reachable", "stale", "needs upgrade"]) {
    assert.deepEqual(frontDoorWorkloads(door({ status }), null)!.earlier, { reported: "2026-12-25T10:00:00+00:00" });
  }
  // Kept rows whose answer has no time any more are still said to be old.
  assert.deepEqual(frontDoorWorkloads(door({ status: "stale" }, { reported: null }), null)!.earlier, { reported: null });
});

test("a front door with none says so, also when that is an earlier answer", () => {
  const none = frontDoorWorkloads(door({}, { entries: [] }), null)!;
  assert.deepEqual([none.rows, none.empty, none.earlier], [[], "It has no workloads.", null]);
  const old = frontDoorWorkloads(door({ status: "not reachable" }, { entries: [] }), null)!;
  assert.equal(old.empty, "It had no workloads.");
  assert.ok(old.earlier);
});

test("one that never reported them is not said to have none", () => {
  const shown = frontDoorWorkloads(door({ status: "not reported" }, { reported: null, age_s: null, entries: null }), null)!;
  assert.deepEqual([shown.rows, shown.empty, shown.earlier], [[], "Not reported yet.", null]);
});

test("another engine, and one from an older service, shows nothing", () => {
  assert.equal(frontDoorWorkloads(door({}, null), null), null);
  assert.equal(frontDoorWorkloads({ status: "reachable" } as never, null), null);
});

test("the Library is asked only when a front door names an alias", () => {
  const page = (...engines: never[]) => ({ hosts: [{ engines }] }) as never;
  assert.equal(namesWorkloads(page(door({}, null), door({}, { entries: [] }), door({}, { entries: null }))), false);
  assert.equal(namesWorkloads(page(door({}, null), door())), true);
});

test("a superseded revision does not stand for its alias; a removed model still does", () => {
  const rows = [{ alias: "a", superseded: true }, { alias: "b", superseded: false, removed: "removed" }] as never;
  assert.deepEqual([...aliasesOf(rows)], ["b"]);
});

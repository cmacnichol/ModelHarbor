// Run with `npm test` (Node's built-in runner; it strips the types, so no extra dependency).
import assert from "node:assert/strict";
import { test } from "node:test";
import { quickViews } from "./libraryFilter.ts";
import { activeCount, apply, chips, emptyFilters, fromQuery, matches, toQuery } from "./libraryFilter.ts";

// Only the fields the filters read; the rest of an Artifact is not needed here.
function art(over: Record<string, unknown> = {}) {
  return {
    id: 1, alias: "a", label: "a", repo: "o/a", format: "gguf", quantization: "Q4_K_M",
    total_bytes: 10e9, storage_policy: "cached", protected: false, held: false, superseded: false,
    removed: null, in_use: [], update: null, note: null, copies: [], ...over,
  } as never;
}
const f = (over: Record<string, unknown>) => ({ ...emptyFilters(), ...over });

test("quick views replace state flags, retain search and count only matching visible models", () => {
  const rows = [art({ held: true }), art({ protected: true }), art({ repo: "other", held: true }),
    art({ removed: "removed", held: true })];
  const views = quickViews(rows, f({ text: "o/a", flags: ["protected"] }), false);
  assert.deepEqual(views.map((v) => v.count), [2, 0, 0, 1, 1]);
  assert.deepEqual(views.at(-1)?.filters, f({ text: "o/a", flags: ["held"] }));
});

test("superseded visibility survives links, combines with search and resets with its chip", () => {
  const current = art({ held: true });
  const old = art({ superseded: true, held: true });
  const rows = [current, old, art({ superseded: true, repo: "other" }),
    art({ superseded: true, removed: "removed" })];
  assert.deepEqual(apply(rows, emptyFilters(), false), [current]);
  const search = f({ text: "o/a", flags: ["held"] });
  const all = { ...search, showSuperseded: true };
  assert.deepEqual(fromQuery(toQuery(all, null)).filters, all);
  assert.deepEqual(apply(rows, all, false), [current, old]);
  assert.equal(quickViews(rows, all, false)[0].count, 2);
  assert.equal(quickViews(rows, search, false)[0].count, 1);
  assert.equal(activeCount(all), chips(all).length);
  assert.deepEqual(chips(all).find((c) => c.label === "Show superseded")!.remove(all), search);
  assert.deepEqual(apply(rows, search, false), [current]);
});

test("saved Superseded links select only old revisions independently of Show removed", () => {
  const old = art({ superseded: true });
  const removed = art({ superseded: true, removed: "removed" });
  const rows = [art(), old, removed];
  const only = fromQuery("?is=superseded").filters;
  assert.deepEqual(apply(rows, only, false), [old]);
  assert.deepEqual(apply(rows, only, true), [old, removed]);
  assert.deepEqual(apply(rows, { ...only, showSuperseded: true }, false), [old]);
});

test("a current model matches the default filters", () => {
  assert.equal(matches(art(), emptyFilters()), true);
  assert.equal(activeCount(emptyFilters()), 0);
});

test("text matches alias, repository or note, ignoring case", () => {
  assert.equal(matches(art({ label: "Coder-Large" }), f({ text: "coder" })), true);
  assert.equal(matches(art({ repo: "Org/Qwen" }), f({ text: "qwen" })), true);
  assert.equal(matches(art({ note: "my Favourite" }), f({ text: "favourite" })), true);
  assert.equal(matches(art(), f({ text: "nothing" })), false);
});

test("several values of one filter match either; different filters must all match", () => {
  assert.equal(matches(art({ format: "mlx" }), f({ formats: ["gguf", "mlx"] })), true);
  assert.equal(matches(art({ format: "mlx" }), f({ formats: ["gguf"] })), false);
  assert.equal(matches(art({ format: "mlx" }), f({ formats: ["mlx"], quants: ["Q8_0"] })), false);
  assert.equal(matches(art({ quantization: null }), f({ quants: ["Q4_K_M"] })), false);
});

test("a tier filter counts verified copies only", () => {
  const copies = [{ tier: "nas-flash", state: "verified" }, { tier: "mac-ssd", state: "transferring" }];
  assert.equal(matches(art({ copies }), f({ tiers: ["nas-flash"] })), true);
  assert.equal(matches(art({ copies }), f({ tiers: ["mac-ssd"] })), false);
  assert.equal(matches(art({ copies }), f({ tiers: ["mac-ssd", "nas-flash"] })), true);
});

test("a size range is in decimal GB and leaves out models of unknown size", () => {
  assert.equal(matches(art({ total_bytes: 10e9 }), f({ minGb: 10, maxGb: 10 })), true);
  assert.equal(matches(art({ total_bytes: 9.9e9 }), f({ minGb: 10 })), false);
  assert.equal(matches(art({ total_bytes: 10.1e9 }), f({ maxGb: 10 })), false);
  assert.equal(matches(art({ total_bytes: null }), f({ maxGb: 100 })), false);
  assert.equal(matches(art({ total_bytes: null }), emptyFilters()), true);
});

test("every chosen flag must hold", () => {
  const held = art({ held: true });
  assert.equal(matches(held, f({ flags: ["held"] })), true);
  assert.equal(matches(held, f({ flags: ["held", "protected"] })), false);
  assert.equal(matches(art({ in_use: [{}] }), f({ flags: ["in_use"] })), true);
  assert.equal(matches(art({ update: { state: "available" } }), f({ flags: ["update"] })), true);
  assert.equal(matches(art({ update: { state: "current" } }), f({ flags: ["update"] })), false);
});

test("removed models show only with Show removed or the Removed flag", () => {
  const rows = [art({ id: 1 }), art({ id: 2, removed: "removed" }), art({ id: 3, removed: "removing" })];
  assert.deepEqual(apply(rows, emptyFilters(), false).map((a) => (a as { id: number }).id), [1, 3]);
  assert.deepEqual(apply(rows, emptyFilters(), true).map((a) => (a as { id: number }).id), [1, 2, 3]);
  assert.deepEqual(apply(rows, f({ flags: ["removed"] }), false).map((a) => (a as { id: number }).id), [2, 3]);
});

test("the URL round-trips every filter and the sort", () => {
  const filters = f({
    text: "qwen", formats: ["gguf", "mlx"], quants: ["Q4_K_M"], tiers: ["nas-flash"],
    policies: ["pinned"], flags: ["held", "update"], minGb: 5, maxGb: 80.5,
  });
  const sort = { key: "size" as const, desc: true };
  const query = toQuery(filters, sort);
  assert.deepEqual(fromQuery(query), { filters, sort });
  assert.equal(toQuery(emptyFilters(), null), "");
});

test("the URL reader ignores what it does not know", () => {
  const got = fromQuery("?is=held&is=bogus&min=abc&max=-3&sort=nope");
  assert.deepEqual(got.filters.flags, ["held"]);
  assert.equal(got.filters.minGb, null);
  assert.equal(got.filters.maxGb, null);
  assert.equal(got.sort, null);
});

test("each active filter value is one chip that removes only itself", () => {
  const filters = f({ formats: ["gguf", "mlx"], flags: ["held"], minGb: 5 });
  const list = chips(filters);
  assert.equal(list.length, activeCount(filters));
  const after = list[0].remove(filters);
  assert.deepEqual(after.formats, ["mlx"]);
  assert.deepEqual(after.flags, ["held"]);
});

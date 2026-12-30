// Run with `npm test` (Node's built-in runner; it strips the types, so no extra dependency).
import assert from "node:assert/strict";
import { test } from "node:test";
import { quickViews } from "./libraryFilter.ts";
import { activeCount, apply, authorOf, byAuthor, chips, emptyFilters, followTag, fromQuery, matches, tagKey, tagsInUse, toggleTag, toQuery, typesInUse } from "./libraryFilter.ts";

// Only the fields the filters read; the rest of an Artifact is not needed here.
function art(over: Record<string, unknown> = {}) {
  return {
    id: 1, alias: "a", label: "a", repo: "o/a", format: "gguf", quantization: "Q4_K_M",
    total_bytes: 10e9, storage_policy: "cached", protected: false, held: false, superseded: false,
    removed: null, in_use: [], update: null, note: null, tags: [], copies: [], ...over,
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
    policies: ["pinned"], engines: ["basalt"], types: ["embedding", "unknown"], tags: ["long context", "C++ & Q/A"],
    flags: ["held", "update"], minGb: 5, maxGb: 80.5,
  });
  const sort = { key: "size" as const, desc: true };
  const query = toQuery(filters, sort);
  assert.deepEqual(fromQuery(query), { filters, sort, showRemoved: false });
  assert.deepEqual(fromQuery(toQuery(filters, sort, true)), { filters, sort, showRemoved: true });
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

test("the tags filter matches any chosen tag, ignoring case, and every other filter too", () => {
  const coding = art({ tags: ["coding", "fast"] });
  const writing = art({ tags: ["Writing"], format: "mlx", held: true });
  const rows = [coding, writing, art()];
  assert.deepEqual(apply(rows, f({ tags: ["CODING"] }), false), [coding]);
  assert.deepEqual(apply(rows, f({ tags: ["coding", "writing"] }), false), [coding, writing]);
  assert.deepEqual(apply(rows, f({ tags: ["coding", "writing"], formats: ["mlx"] }), false), [writing]);
  assert.deepEqual(quickViews(rows, f({ tags: ["coding", "writing"] }), false).map((v) => v.count), [2, 0, 0, 0, 1]);
  assert.deepEqual(tagsInUse(rows), ["coding", "fast", "Writing"]);
});

test("a tag in a link that no model has matches nothing and is still a chip", () => {
  const { filters } = fromQuery("?tag=gone&tag=Gone&tag=");
  assert.deepEqual(filters, f({ tags: ["gone"] }));
  assert.deepEqual(apply([art({ tags: ["coding"] }), art()], filters, false), []);
  const [chip, ...rest] = chips(filters);
  assert.equal(chip.label, "tag gone");
  assert.equal(rest.length, activeCount(filters) - 1);
  assert.deepEqual(chip.remove(filters), emptyFilters());
});

test("the text box matches a tag, ignoring case", () => {
  assert.ok(matches(art({ tags: ["Long context"] }), f({ text: "long CON" })));
  assert.ok(!matches(art({ tags: ["coding"] }), f({ text: "long" })));
});

test("choosing a tag again, in any letter case, clears it", () => {
  assert.deepEqual(toggleTag(f({ tags: ["a"] }), "b").tags, ["a", "b"]);
  assert.deepEqual(toggleTag(f({ tags: ["A", "b"] }), "a").tags, ["b"]);
});

test("a filter follows a renamed tag, merges it once and drops a deleted one", () => {
  const filters = f({ tags: ["codign", "Coding", "x"], text: "q" });
  assert.deepEqual(followTag(filters, "Codign", "coding"), f({ tags: ["x", "coding"], text: "q" }));
  assert.deepEqual(followTag(filters, "x", null), f({ tags: ["codign", "Coding"], text: "q" }));
  assert.equal(followTag(filters, "other", "y"), filters);
  assert.deepEqual(followTag(f({ tags: ["a"] }), "a", "A").tags, ["A"]);
});

// The same cases as test_tags.py, "test_the_key_two_tags_are_compared_by".
test("tags are compared by the same key as the service's", () => {
  const cases = [["  Long \t context ", "long context"], ["STRASSE", "strasse"], ["Straße", "straße"],
    ["ÉTÉ", "été"], ["ΟΔΟΣ", "οδος"], ["İ", "i\u0307"]];
  for (const [tag, key] of cases) assert.equal(tagKey(tag), key);
});

test("the engine filter keeps models known to work with any chosen type", () => {
  const row = (type: string, state: string) => ({ type, state, last_seen: null });
  const both = art({ engine_support: [row("omlx", "compatible"), row("basalt", "verified")] });
  const ruledOut = art({ engine_support: [row("omlx", "compatible"), row("basalt", "incompatible")] });
  const unknown = art({ engine_support: [row("basalt", "unknown")] });
  const rows = [both, ruledOut, unknown, art()]; // the last from an older service
  const basalt = f({ engines: ["basalt"] });
  assert.deepEqual(apply(rows, basalt, false), [both]);
  assert.deepEqual(apply(rows, f({ engines: ["basalt", "omlx"] }), false), [both, ruledOut]);
  assert.deepEqual(chips(basalt).map((c) => c.label), ["engine basalt"]);
  assert.deepEqual(chips(basalt)[0].remove(basalt), emptyFilters());
  assert.equal(activeCount(basalt), 1);
});

test("the type filter matches any chosen type, and every other filter and the quick views too", () => {
  const text = art({ model_type: "text", held: true });
  const embed = art({ model_type: "embedding", format: "mlx" });
  const image = art({ model_type: "image", format: "mlx", held: true });
  const rows = [text, embed, image];
  assert.deepEqual(apply(rows, f({ types: ["embedding"] }), false), [embed]);
  assert.deepEqual(apply(rows, f({ types: ["embedding", "text"] }), false), [text, embed]);
  assert.deepEqual(apply(rows, f({ types: ["embedding", "text"], formats: ["mlx"] }), false), [embed]);
  assert.deepEqual(quickViews(rows, f({ types: ["text", "embedding"] }), false).map((v) => v.count), [2, 0, 0, 0, 1]);
});

test("Unknown finds the models without a type, also one this page does not know", () => {
  const none = art({ model_type: "unknown" });
  const older = art(); // from an older service, which sends no type
  const newer = art({ model_type: "hologram" });
  const rows = [none, older, newer, art({ model_type: "text" })];
  assert.deepEqual(apply(rows, f({ types: ["unknown"] }), false), [none, older, newer]);
});

test("the types offered are those in use, in the order of the badges, Unknown last", () => {
  const rows = [art(), art({ model_type: "embedding" }), art({ model_type: "text" }), art({ model_type: "text" })];
  assert.deepEqual(typesInUse(rows), ["text", "embedding", "unknown"]);
  assert.deepEqual(typesInUse([]), []);
});

test("a type in a link that this page does not know is ignored, and one given twice counts once", () => {
  assert.deepEqual(fromQuery("?type=hologram&type=toString&type=").filters, emptyFilters());
  assert.deepEqual(fromQuery("?type=audio&type=hologram&type=text&type=audio").filters, f({ types: ["audio", "text"] }));
});

test("each chosen type is one chip that removes only itself", () => {
  const filters = f({ types: ["embedding", "unknown"], formats: ["gguf"] });
  const list = chips(filters);
  assert.equal(list.length, activeCount(filters));
  assert.deepEqual(list.map((c) => c.label), ["format gguf", "type Embedding", "type Unknown"]);
  assert.deepEqual(list[1].remove(filters), f({ types: ["unknown"], formats: ["gguf"] }));
});

test("the author is the repository's owner, none for a local artifact, and sorts both ways", () => {
  assert.equal(authorOf(art({ repo: "Qwen/Qwen3-GGUF" })), "Qwen");
  assert.equal(authorOf(art({ repo: "local/my-model" })), null);
  const rows = ["unsloth/a", "local/b", "Bartowski/c"].map((repo) => art({ repo }));
  const ascending = [...rows].sort(byAuthor).map(authorOf);
  assert.deepEqual(ascending, [null, "Bartowski", "unsloth"]);
  assert.deepEqual([...rows].sort((a, b) => -byAuthor(a, b)).map(authorOf), ascending.reverse());
  // The sort is kept in the page's address.
  assert.deepEqual(fromQuery(toQuery(emptyFilters(), { key: "author", desc: true })).sort,
    { key: "author", desc: true });
  // The filter box finds an author through the repository name.
  assert.equal(matches(rows[0], f({ text: "unsl" })), true);
});

test("the draft flag keeps drafts only", () => {
  assert.equal(matches(art({ role: "draft" }), f({ flags: ["draft"] })), true);
  assert.equal(matches(art({ role: "target" }), f({ flags: ["draft"] })), false);
});

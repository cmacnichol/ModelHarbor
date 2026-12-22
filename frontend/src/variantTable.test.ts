// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { initialTable, tableName, withTable, type TabledVariant } from "./variantTable.ts";

const Q8 = { path: "engram/m-engram-Q8_0.gguf", size: 20, sha256: "8".repeat(64), total_bytes: 61, fit: "tight" as const };
const BF16 = { path: "engram/m-engram-BF16.gguf", size: 40, sha256: "b".repeat(64), total_bytes: 81, fit: "too-large" as const };

function split(over: Partial<TabledVariant> = {}): TabledVariant {
  return {
    total_bytes: 61, // main 40, projector 1 and the suggested table
    fit: "tight",
    dependencies: [{ path: "mmproj-m-F16.gguf", size: 1, sha256: null }],
    include: ["m-Q8_0-main.gguf", "mmproj-m-F16.gguf"],
    tables: [Q8, BF16],
    suggested_table: Q8.path,
    ...over,
  };
}

test("a split build starts on the suggested table", () => {
  assert.equal(initialTable(split()), Q8.path);
  assert.equal(initialTable(split({ suggested_table: null })), Q8.path); // the first listed
});

test("a variant in the library starts on the table it is locked with", () => {
  assert.equal(initialTable(split(), ["m-Q8_0-main.gguf", BF16.path]), BF16.path);
  assert.equal(initialTable(split(), ["m-Q8_0-main.gguf"]), Q8.path); // locked with none of them
});

test("a variant that takes no table has none to choose", () => {
  const complete = { total_bytes: 40, fit: "fits" as const, dependencies: [], include: ["m-Q8_0.gguf"] };
  assert.equal(initialTable(complete), null);
  assert.equal(initialTable({ ...complete, tables: [] }), null);
  assert.equal(withTable(complete, Q8.path), complete);
});

test("the chosen table sets the size, the fit and the files", () => {
  const v = withTable(split(), BF16.path);
  assert.equal(v.total_bytes, 81);
  assert.equal(v.fit, "too-large");
  assert.deepEqual(v.dependencies.map((d) => d.path), ["mmproj-m-F16.gguf", BF16.path]);
  assert.deepEqual(v.include, [BF16.path, "m-Q8_0-main.gguf", "mmproj-m-F16.gguf"]);
  assert.equal(v.tables?.length, 2); // still offered, so the choice can change
});

test("a table the variant does not offer changes nothing", () => {
  const v = split();
  assert.equal(withTable(v, "engram/other.gguf"), v);
  assert.equal(withTable(v, null), v);
});

test("a table is named by its file", () => {
  assert.equal(tableName(Q8.path), "m-engram-Q8_0.gguf");
  assert.equal(tableName("m-ngram-Q8_0.gguf"), "m-ngram-Q8_0.gguf");
});

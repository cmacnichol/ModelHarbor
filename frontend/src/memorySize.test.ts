// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { inMemory } from "./memorySize.ts";
import { withProjector } from "./projectorChoice.ts";
import { withTable } from "./variantTable.ts";

const file = (path: string, size: number) => ({ path, size, sha256: null });

test("the size in memory shows only where it is smaller", () => {
  assert.equal(inMemory({ total_bytes: 46, memory_bytes: 24 }), 24);
  assert.equal(inMemory({ total_bytes: 46, memory_bytes: 46 }), null);
  assert.equal(inMemory({ total_bytes: 46 }), null); // an older service
});

test("it follows the chosen projector and table", () => {
  const v = {
    total_bytes: 70, // a model of 20, a table of 40 and a projector of 10
    memory_bytes: 30,
    fit: "fits" as const,
    dependencies: [file("mmproj-F16.gguf", 10)],
    include: ["mmproj-F16.gguf"],
    projector: "mmproj-F16.gguf",
    projectors: [
      { ...file("mmproj-F16.gguf", 10), total_bytes: 70, fit: "fits" as const },
      { ...file("mmproj-Q8_0.gguf", 6), total_bytes: 66, fit: "fits" as const },
    ],
    tables: [{ ...file("m-engram-BF16.gguf", 80), total_bytes: 110, memory_bytes: 30, fit: "fits" as const }],
  };
  const other = withProjector(v, "mmproj-Q8_0.gguf");
  assert.equal(other.total_bytes, 66);
  assert.equal(inMemory(other), 26);
  const chosen = withTable(other, "m-engram-BF16.gguf");
  assert.equal(chosen.total_bytes, 106);
  assert.equal(inMemory(chosen), 26);
  const { memory_bytes: _, ...older } = v;
  assert.equal(inMemory(withProjector(older, "mmproj-Q8_0.gguf")), null);
});

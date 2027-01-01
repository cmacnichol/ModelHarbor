// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  initialProjector, lockedProjectors, projectorFixed, projectorReads, requestedProjector, withProjector, type ProjectedVariant,
} from "./projectorChoice.ts";
import { withTable } from "./variantTable.ts";

const F16 = { path: "mmproj-m-F16.gguf", size: 10, sha256: "f".repeat(64), total_bytes: 50, fit: "tight" as const };
const Q8 = { path: "mmproj-m-Q8_0.gguf", size: 6, sha256: "8".repeat(64), total_bytes: 46, fit: "fits" as const };

function vision(over: Partial<ProjectedVariant> = {}): ProjectedVariant {
  return {
    revision: "b",
    total_bytes: 50, // weights 40 and the default projector
    fit: "tight",
    dependencies: [{ path: F16.path, size: 10, sha256: null }],
    include: ["m-Q4_K_M.gguf", F16.path],
    projectors: [F16, Q8],
    projector: F16.path,
    ...over,
  };
}
const entry = (revision: string, ...files: string[]) => ({ revision, files: files.map((path) => ({ path })) });

test("a variant starts on the default projector, or the one its entry is locked with", () => {
  assert.equal(initialProjector(vision()), F16.path);
  assert.equal(initialProjector(vision(), entry("a", "m-Q4_K_M.gguf", Q8.path)), Q8.path);
  assert.equal(initialProjector(vision(), entry("a", "m-Q4_K_M.gguf", "mmproj-gone.gguf")), F16.path);
  assert.equal(initialProjector(vision(), entry("a", F16.path, Q8.path)), F16.path); // locked with several
  assert.equal(initialProjector({ ...vision(), projectors: [], projector: null }), null);
});

test("the chosen projector takes the other's place in the size, the fit and the files", () => {
  const v = withProjector(vision(), Q8.path);
  assert.equal(v.total_bytes, 46);
  assert.equal(v.fit, "fits");
  assert.equal(v.projector, Q8.path);
  assert.deepEqual(v.dependencies.map((d) => d.path), [Q8.path]);
  assert.deepEqual(v.include, ["m-Q4_K_M.gguf", Q8.path]);
  assert.equal(v.projectors?.length, 2); // still offered, so the choice can change
});

test("a projector the variant does not offer changes nothing", () => {
  const v = vision();
  assert.equal(withProjector(v, "mmproj-other.gguf"), v);
  assert.equal(withProjector(v, null), v);
  assert.equal(withProjector(v, F16.path), v);
});

test("a split build counts both its table and its projector", () => {
  const table = { path: "m-ngram-Q8_0.gguf", size: 20, sha256: null, total_bytes: 70, fit: "too-large" as const };
  const v = withTable(withProjector(vision({ tables: [table] }), Q8.path), table.path);
  assert.equal(v.total_bytes, 66);
  assert.equal(v.fit, "too-large");
  assert.deepEqual(v.dependencies.map((d) => d.path), [Q8.path, table.path]);
});

test("a lock at the same commit decides the projector, so none is asked for", () => {
  assert.equal(requestedProjector(vision()), F16.path);
  assert.equal(requestedProjector(vision(), entry("a", Q8.path)), F16.path); // another commit
  const same = entry("b", F16.path, Q8.path);
  assert.equal(projectorFixed(vision(), same), true);
  assert.equal(requestedProjector(vision(), same), null);
  assert.equal(requestedProjector(vision({ projectors: [], projector: null })), null);
});

test("the picker says what a projector reads, when its header said so", () => {
  assert.equal(projectorReads({ reads: ["images"] }), "for images");
  assert.equal(projectorReads({ reads: ["images", "sound"] }), "for images and sound");
  for (const reads of [[], null, undefined]) assert.equal(projectorReads({ reads }), "");
});

test("the projector the service puts first is selected and asked for by its path", () => {
  const eye = { ...Q8, path: "m-vision-mmproj-F16.gguf", reads: ["images" as const] };
  const ear = { ...F16, path: "m-audio-mmproj-F16.gguf", reads: ["sound" as const] };
  const v = vision({ projectors: [eye, ear], projector: eye.path, dependencies: [eye] });
  const shown = withProjector(v, initialProjector(v));
  assert.equal(shown.projector, eye.path);
  assert.equal(requestedProjector(shown), eye.path);
});

test("projectors are told from other files by name", () => {
  assert.deepEqual(lockedProjectors(entry("a", "m.gguf", "x/M.mmproj-Q8_0.gguf", "mmproj.json")), ["x/M.mmproj-Q8_0.gguf"]);
  assert.deepEqual(lockedProjectors(undefined), []);
});

test("a video model has no fit, whatever is chosen", () => {
  const none = <T extends object>(o: T) => ({ ...o, fit: null });
  const table = none({ path: "m-ngram-Q8_0.gguf", size: 20, sha256: null, total_bytes: 70 });
  const video = vision({ fit: null, projectors: [none(F16), none(Q8)], tables: [table] });
  const v = withProjector(video, Q8.path);
  assert.equal(v.fit, null);
  assert.equal(v.tables?.[0].fit, null);
  assert.equal(withTable(v, table.path).fit, null);
  assert.equal(withTable(v, table.path).total_bytes, 66); // the size still counts both
});

// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import type { ArchiveState, TierRole } from "./api";
import { partialArchive } from "./archiveCopy.ts";

const tiers: { name: string; role: TierRole }[] = [
  { name: "mac-ssd", role: "serving" },
  { name: "nas-archive", role: "archive" },
];
const model = (on: string, state: string, archive: ArchiveState | null) => ({ archive, copies: [{ tier: on, state }] });
const missing: ArchiveState = { state: "not archived yet", detail: "the copy on nas-archive is partial and does not count" };

test("a partial copy on the archive tier is named as no archive copy, with the reason", () => {
  assert.equal(
    partialArchive(model("nas-archive", "partial", missing), tiers),
    "No verified archive copy: the copy on nas-archive is partial and does not count.",
  );
  assert.equal(
    partialArchive(model("nas-archive", "partial", { state: "waiting", detail: null }), tiers),
    "No verified archive copy: the copy there is partial.",
  );
});

test("nothing is said for another state, another tier or a model that needs no archive copy", () => {
  assert.equal(partialArchive(model("nas-archive", "transferring", missing), tiers), null);
  assert.equal(partialArchive(model("mac-ssd", "partial", missing), tiers), null);
  assert.equal(partialArchive(model("nas-archive", "verified", { state: "archived", detail: null }), tiers), null);
  assert.equal(partialArchive(model("nas-archive", "partial", null), tiers), null); // superseded or removed
  assert.equal(partialArchive(model("nas-archive", "partial", missing), [tiers[0]]), null);
});

import assert from "node:assert/strict";
import { test } from "node:test";
import type { LostCopy } from "./api.ts";
import { comesBack, missingCopies, noOtherCopy } from "./storageReplaced.ts";

const lost = (over: Partial<LostCopy> = {}): LostCopy => ({
  artifact: "m", artifact_id: 1, state: "verified", bytes: 1, removed: false, local: false, others: ["flash"],
  back: null, source: null, note: null, ...over,
});

test("only models that lose their last copy are named as such", () => {
  const only = lost({ others: [] });
  assert.deepEqual(noOtherCopy([lost(), only, lost({ others: [], removed: true })]), [only]);
});

test("each copy says how it comes back", () => {
  assert.equal(comesBack(lost({ back: "now", source: "flash" })), "copied from flash without a further approval");
  assert.match(comesBack(lost({ back: "approval", source: "flash" })), /after your approval/);
  assert.match(comesBack(lost({ back: "approval" })), /downloaded from its source/);
  assert.match(comesBack(lost({ back: "waits", note: "no room" })), /no room/);
  assert.match(comesBack(lost()), /on flash; comes back when it is requested/);
  assert.match(comesBack(lost({ others: [] })), /download it again/);
  assert.match(comesBack(lost({ others: [], local: true })), /cannot be downloaded again/);
  assert.match(comesBack(lost({ removed: true, back: "now" })), /nothing brings it back/);
});

test("the Library names a missing copy, and a model with no verified one left", () => {
  const model = (removed: "removing" | null, ...states: string[]) =>
    ({ removed, copies: states.map((state, i) => ({ tier: `t${i}`, state })) });
  assert.equal(missingCopies(model(null, "verified")), null);
  assert.equal(missingCopies(model("removing", "missing")), null);
  assert.equal(missingCopies(model(null, "missing", "verified"))?.label, "copy missing");
  const none = missingCopies(model(null, "missing"));
  assert.equal(none?.label, "no verified copy");
  assert.equal(missingCopies(model(null, "missing", "partial"))?.label, "no verified copy");
  assert.match(none!.text, /t0/);
});

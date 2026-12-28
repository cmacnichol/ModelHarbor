// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { driveWarnings, tierWarnings } from "./tierWarnings.ts";

const tier = (name: string, over: Record<string, unknown> = {}) =>
  ({ name, agent_warning: null, space_warning: null, water_warning: null, ...over }) as never;
const full = "ssd's disk is 95% full (5.0 GB free), past the tier's high-water mark of 90%";

test("tiers without a warning give none", () => {
  assert.equal(tierWarnings([]), null);
  assert.equal(tierWarnings([tier("ssd"), tier("flash")]), null);
});

test("the text is the service's own, one line each", () => {
  const water = "archive is past its high-water mark";
  const got = tierWarnings([tier("ssd", { space_warning: full }), tier("flash"), tier("archive", { water_warning: water })]);
  assert.deepEqual(got, { label: "2 tiers have a warning", text: `${full}\n${water}` });
});

test("an agent's warning names its tier", () => {
  assert.deepEqual(tierWarnings([tier("ssd", { agent_warning: "ai-01 is revoked" })]),
    { label: "1 tier has a warning", text: "ssd: ai-01 is revoked" });
});

test("a tier with two warnings is one tier", () => {
  const got = tierWarnings([tier("ssd", { agent_warning: "ai-01 is revoked", space_warning: full })]);
  assert.equal(got?.label, "1 tier has a warning");
  assert.equal(got?.text, `ssd: ai-01 is revoked\n${full}`);
});

test("the drive warnings are the two the Tiers page shows, in the tiers' order", () => {
  const water = "archive is past its high-water mark";
  assert.deepEqual(driveWarnings([tier("ssd", { space_warning: full }), tier("flash"), tier("archive", { water_warning: water })]),
    [full, water]);
});

test("no full drive gives no banner, whatever an agent warns of", () => {
  assert.deepEqual(driveWarnings([]), []);
  assert.deepEqual(driveWarnings([tier("ssd", { agent_warning: "ai-01 is revoked" })]), []);
});

import assert from "node:assert/strict";
import { test } from "node:test";
import type { Artifact, UpdateCheck } from "./api.ts";
import { checkedMessage, waitText } from "./checkNow.ts";

const a = (label: string, state: string, error: string | null = null) =>
  ({ label, update: { state, latest_revision: "b".repeat(40), files: [], checked_at: null, error } }) as unknown as Artifact;
const out = (checked: Artifact[], over: Partial<UpdateCheck> = {}): UpdateCheck => ({
  checked, rate_limited: false, not_reached: [], retry_after: null, ...over,
});

test("without a rate limit the message counts the models, the updates and the errors", () => {
  assert.equal(checkedMessage(out([a("one", "current")])), "Checked 1 model: 0 with an update.");
  assert.equal(
    checkedMessage(out([a("one", "available"), a("two", "held"), a("three", "error", "gated")])),
    "Checked 3 models: 2 with an update, 1 not checked (three).",
  );
});

test("a rate limit names the models it did not reach and the wait", () => {
  // Their previous update is no result of this check, so it is not counted.
  const limited = out([a("one", "available")], {
    rate_limited: true, not_reached: [a("two", "available"), a("three", "current")], retry_after: 120,
  });
  assert.equal(
    checkedMessage(limited),
    "Checked 1 model: 1 with an update. The source is limiting requests: 2 models were not checked (two, three). " +
      "It asks to wait 2 minutes.",
  );
  assert.equal(
    checkedMessage(out([], { rate_limited: true, not_reached: [a("two", "available")] })),
    "Checked 0 models: 0 with an update. The source is limiting requests: 1 model was not checked (two).",
  );
});

test("one model: its result, or why it was not checked", () => {
  const one = a("one", "current");
  assert.equal(checkedMessage(out([a("one", "available")]), one), "one: an update is on the source.");
  assert.equal(checkedMessage(out([one]), one), "one: no update.");
  assert.equal(checkedMessage(out([a("one", "error", "one is gated")]), one), "one: not checked: one is gated.");
  assert.equal(
    checkedMessage(out([], { rate_limited: true, not_reached: [one], retry_after: 45 }), one),
    "one: not checked: the source is limiting requests. It asks to wait 45 seconds.",
  );
});

test("the wait is in seconds up to 90, then in minutes, rounded up", () => {
  assert.equal(waitText(0.4), "1 second");
  assert.equal(waitText(90), "90 seconds");
  assert.equal(waitText(91), "2 minutes");
  assert.equal(waitText(252), "5 minutes");
});

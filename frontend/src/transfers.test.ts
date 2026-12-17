import assert from "node:assert/strict";
import { test } from "node:test";
import { groupTransfers } from "./transfers.ts";

test("only proposals and pending move requests count toward approvals", () => {
  const jobs = ["queued", "running", "cancelling", "proposed", "failed", "done", "cancelled"]
    .map((state) => ({ state })) as never;
  const moves = ["pending", "approved", "cancelled", "done"].map((state) => ({ state })) as never;
  const groups = groupTransfers(jobs, moves, [{ artifact: "waiting" } as never]);
  assert.deepEqual(groups.map(({ label, count }) => [label, count]), [
    ["In progress", 4], ["Needs approval", 2], ["Waiting", 1], ["Failed", 1], ["Completed", 1], ["Cancelled", 1],
  ]);
  assert.equal(groups[1].jobs[0].state, "proposed");
  assert.equal(groups[1].moves[0].state, "pending");
});

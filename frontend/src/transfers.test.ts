import assert from "node:assert/strict";
import { test } from "node:test";
import { groupTransfers } from "./transfers.ts";

test("only proposals and pending move requests count toward approvals", () => {
  const jobs = ["queued", "running", "cancelling", "proposed", "failed", "done", "cancelled"]
    .map((state) => ({ state })) as never;
  const moves = ["pending", "approved", "cancelled", "done"]
    .map((state) => ({ state, phase: state === "approved" ? "running" : state })) as never;
  const { groups, approvals } = groupTransfers(jobs, moves, [{ artifact: "waiting" } as never]);
  assert.deepEqual(groups.map(({ label, count }) => [label, count]), [
    ["In progress", 4], ["Needs approval", 2], ["Waiting", 1], ["Failed", 1], ["Completed", 1], ["Cancelled", 1],
  ]);
  assert.equal(approvals.jobs[0].state, "proposed");
  assert.equal(approvals.moves[0].state, "pending");
});

test("approved moves follow their phase instead of always counting as active", () => {
  const moves = ["queued", "running", "blocked", "waiting_agent", "waiting_room", "failed", "done"]
    .map((phase) => ({ state: "approved", phase })) as never;
  const { groups } = groupTransfers([], moves, []);
  assert.deepEqual(groups.map((g) => g.count), [2, 0, 3, 1, 1, 0]);
});

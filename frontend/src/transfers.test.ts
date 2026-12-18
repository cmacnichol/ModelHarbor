import assert from "node:assert/strict";
import { test } from "node:test";
import { groupTransfers, transferTimes } from "./transfers.ts";

test("transfer rows show only known times in UTC, including cancellation before start", () => {
  const started = "2026-12-17T23:59:59.500-05:00";
  const finished = "2026-12-18T05:01:02Z";
  const first = { label: "Started", value: started, text: "2026-12-18 04:59:59 UTC" };
  const last = { label: "Finished", value: finished, text: "2026-12-18 05:01:02 UTC" };
  assert.deepEqual(transferTimes({ started: null, finished: null }), []);
  assert.deepEqual(transferTimes({ started, finished: null }), [first]);
  assert.deepEqual(transferTimes({ started: null, finished }), [last]);
  assert.deepEqual(transferTimes({ started, finished }), [first, last]);
});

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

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

test("old jobs and requests that wait keep their place and count behind newer finished ones", () => {
  // As the service lists them (GET /api/jobs, GET /api/moves): newest first, the waiting ones last.
  const finished = Array.from({ length: 30 }, (_, i) => ({ id: 100 - i, state: i % 2 ? "done" : "cancelled" }));
  const jobs = [...finished, { id: 5, state: "proposed" }, { id: 4, state: "failed" }, { id: 3, state: "queued" }, { id: 2, state: "proposed" }] as never;
  const closed = Array.from({ length: 30 }, (_, i) => ({ id: 100 - i, state: "done", phase: "done" }));
  const moves = [...closed, { id: 1, state: "pending", phase: "pending" }] as never;
  const { active, approvals, groups } = groupTransfers(jobs, moves, []);
  assert.equal(approvals.count, 3); // the badge
  assert.deepEqual(approvals.jobs.map((j) => j.id), [5, 2]);
  assert.deepEqual(active.jobs.map((j) => j.id), [3]);
  assert.deepEqual(groups.find((g) => g.label === "Failed")?.jobs.map((j) => j.id), [4]);
});

test("approved moves follow their phase instead of always counting as active", () => {
  const moves = ["queued", "running", "blocked", "waiting_agent", "waiting_room", "failed", "done"]
    .map((phase) => ({ state: "approved", phase })) as never;
  const { groups } = groupTransfers([], moves, []);
  assert.deepEqual(groups.map((g) => g.count), [2, 0, 3, 1, 1, 0]);
});

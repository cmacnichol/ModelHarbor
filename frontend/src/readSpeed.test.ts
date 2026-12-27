import assert from "node:assert/strict";
import { test } from "node:test";
import { readSpeed } from "./readSpeed.ts";

test("a measured drive says how fast it reads and when that was measured", () => {
  assert.deepEqual(
    readSpeed({ read_speed: 7_420_000_000, read_speed_at: "2026-12-27T10:00:00+00:00", read_speed_why: null }),
    { text: "7.4 GB/s", about: "measured 2026-12-27" });
});

test("a drive without a figure says why", () => {
  const none = { read_speed: null, read_speed_at: null };
  assert.deepEqual(readSpeed({ ...none, read_speed_why: "not measured: it is a network share" }),
    { text: "not measured", about: "not measured: it is a network share" });
  assert.equal(readSpeed({ ...none, read_speed_why: null }).about, "this agent does not report it");
});

import assert from "node:assert/strict";
import { test } from "node:test";
import type { TransferGroup } from "./api";
import { duration, figures, route } from "./transferStats.ts";

const group = (values: Partial<TransferGroup> = {}): TransferGroup => ({
  op: "copy", source_tier_id: 2, source_tier: "flash", tier_id: 1, tier: "ssd",
  done: 4, failed: 0, failed_at_least: false, bytes: 34.34e9, bytes_at_least: false,
  timed: 4, median_seconds: 95, median_bytes_per_s: 412.4e6, ...values,
});

test("known figures are shown with their units", () => {
  assert.deepEqual(figures(group()), {
    done: "4", failed: "0", size: "34.3 GB", duration: "1 min 35 s", speed: "412 MB/s", basis: null,
  });
});

test("a figure that is not known says so and never reads as zero", () => {
  const shown = figures(group({ failed: null, bytes: null, timed: 0, median_seconds: null, median_bytes_per_s: null }));
  assert.deepEqual(shown, {
    done: "4", failed: "not available", size: "not available", duration: "not available",
    speed: "not available", basis: null,
  });
});

test("a figure that misses some jobs says so", () => {
  const shown = figures(group({ failed: 2, failed_at_least: true, bytes_at_least: true, timed: 3 }));
  assert.equal(shown.failed, "at least 2");
  assert.equal(shown.size, "at least 34.3 GB");
  assert.equal(shown.basis, "from 3 of 4 jobs");
});

test("durations and small sizes keep a unit in which they are not zero", () => {
  assert.deepEqual([0, 0.4, 1, 59.6, 3599, 3600, 90_000].map(duration), [
    "under 1 s", "under 1 s", "1 s", "1 min 0 s", "59 min 59 s", "1 h 0 min", "25 h 0 min",
  ]);
  assert.equal(figures(group({ bytes: 4100, median_bytes_per_s: 12 })).size, "4.1 kB");
  assert.equal(figures(group({ median_bytes_per_s: 12 })).speed, "12 B/s");
});

test("the route names the tiers, also when one is gone", () => {
  assert.equal(route(group()), "flash → ssd");
  assert.equal(route(group({ source_tier: null })), "a deleted tier → ssd");
  assert.equal(route(group({ source_tier: null, source_tier_id: null })), "unknown → ssd");
  const alone = { source_tier: null, source_tier_id: null };
  assert.equal(route(group({ op: "download", ...alone })), "to ssd");
  assert.equal(route(group({ op: "import", ...alone })), "on ssd");
  assert.equal(route(group({ op: "remove", tier: null, ...alone })), "from a deleted tier");
});

import assert from "node:assert/strict";
import { test } from "node:test";
import { whereToList } from "./unwatched.ts";

const u = (...hosts: string[]) => ({ tier: "ssd", hosts, reason: "x" });

test("each host is named with the file that lists its engines", () => {
  assert.match(whereToList(u("ai-01")), /agent\.yml of ai-01, then restart that agent\.$/);
  assert.match(whereToList(u("ai-01", "ai-02")), /agent\.yml of ai-01 or ai-02/);
  assert.match(whereToList(u("local")), /harbor\.yml for this machine/);
  assert.doesNotMatch(whereToList(u("local")), /agent\.yml/);
  assert.match(whereToList(u("local", "ai-01")), /agent\.yml of ai-01.*; or under engines: in harbor\.yml/);
});

test("with no agent on the tier it says to choose one", () => {
  assert.match(whereToList(u()), /Choose an agent for ssd on the Tiers page/);
});

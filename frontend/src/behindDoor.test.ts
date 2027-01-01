// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { enginesBehind, ownModels } from "./behindDoor.ts";

const own = { model: "coder", backend: "omlx", past_front_door: false };
const past = { model: "odd", backend: "omlx", past_front_door: true };
const omlx = { name: "omlx", type: "omlx", reachable: true, others: "known" };
const llama = { name: "llama", type: "llama-server", reachable: false, others: "known" };
const door = (behind: unknown, over: Record<string, unknown> = {}) => ({
  name: "berth", type: "berth", answered: "2027-01-01T10:00:00+00:00", models: [own, past], behind, ...over,
}) as never;

test("each engine has its type, whether it answers and the models loaded past the front door", () => {
  const shown = enginesBehind(door([omlx, llama]))!;
  assert.equal(shown.note, null);
  assert.deepEqual(shown.rows.map((r) => [r.name, r.type, r.answers, r.past.map((m) => m.model), r.note]), [
    ["omlx", "omlx", true, ["odd"], null], ["llama", "llama-server", false, [], null]]);
});

test("the front door's own list leaves those out", () => {
  assert.deepEqual(ownModels(door([omlx])).map((m) => m.model), ["coder"]);
  for (const behind of [null, [llama]]) {   // nowhere else to show it
    assert.deepEqual(ownModels(door(behind)).map((m) => m.model), ["coder", "odd"]);
  }
});

test("an engine whose models are not known says what that holds back", () => {
  const [row] = enginesBehind(door([{ ...omlx, others: "unknown" }]))!.rows;
  assert.match(row.note!, /nothing on the serving tier is removed or replaced.*from its last answer/);
  const [none] = enginesBehind(door([{ ...omlx, others: "unknown" }], { models: [] }))!.rows;
  assert.doesNotMatch(none.note!, /last answer/);
});

test("an older front door, agent or service says that an oMLX needs its own entry", () => {
  for (const behind of [null, undefined, [{ name: "omlx", type: null, reachable: true, others: null }]]) {
    assert.match(enginesBehind(door(behind))!.note!, /needs an entry of its own, with front_door: berth/);
  }
});

test("nothing is said of another engine, or before the first answer", () => {
  assert.equal(enginesBehind(door([omlx], { type: "omlx" })), null);
  assert.equal(enginesBehind(door(null, { answered: null })), null);
  assert.equal(enginesBehind(door([]))!.note, "It has no engines.");
});

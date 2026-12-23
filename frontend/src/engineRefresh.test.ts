import assert from "node:assert/strict";
import { test } from "node:test";
import { refreshNotice, viewsNotice } from "./engineRefresh.ts";

const omlx = { name: "omlx", type: "omlx", front_door: null };
const pending = { engine_id: 3, change: "c", approved: false };

test("an oMLX behind Berth never offers a refresh or warns of a model it does not list", () => {
  const behind = { ...omlx, front_door: "berth" };
  const said = refreshNotice({ ...behind, pending_refresh: pending, undiscovered: ["hf/org/m"], unlisted: [] });
  assert.deepEqual(said, {
    kind: "front door",
    text: "Berth has oMLX look for new models when a request needs one.",
  });
  const waiting = refreshNotice({ ...behind, unlisted: ["hf/org/a", "hf/org/b"] });
  assert.equal(waiting?.kind, "front door");
  assert.match(JSON.stringify(waiting), /Not seen in its list yet: hf\/org\/a, hf\/org\/b\./);
});

test("an oMLX on its own shows a pending refresh, then what the refresh did not find", () => {
  assert.deepEqual(refreshNotice({ ...omlx, pending_refresh: pending }), { kind: "pending", ...pending });
  const missing = refreshNotice({ ...omlx, pending_refresh: null, undiscovered: ["hf/org/m"] });
  assert.equal(missing?.kind, "unconfirmed");
  assert.match(JSON.stringify(missing), /list hf\/org\/m\./);
  assert.equal(refreshNotice({ ...omlx, pending_refresh: null, undiscovered: [] }), null);
});

test("another engine behind Berth says nothing about oMLX", () => {
  assert.equal(refreshNotice({ ...omlx, type: "llama-server", front_door: "berth" }), null);
});

test("an oMLX that lists no view says which folder it needs", () => {
  assert.equal(viewsNotice(omlx), null);
  assert.equal(viewsNotice({ ...omlx, unlisted_views: null }), null);
  const unlisted_views = { folder: "/opt/ai/models/mlx-views", aliases: ["deep-a", "deep-b"] };
  const alone = viewsNotice({ ...omlx, unlisted_views });
  assert.match(alone ?? "", /deep-a, deep-b/);
  assert.match(alone ?? "", /Give it \/opt\/ai\/models\/mlx-views as a second model folder/);
  assert.doesNotMatch(alone ?? "", /Berth/);
  assert.match(viewsNotice({ ...omlx, front_door: "berth", unlisted_views }) ?? "", /Berth/);
});

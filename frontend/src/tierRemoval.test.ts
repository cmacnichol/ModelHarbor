import assert from "node:assert/strict";
import { test } from "node:test";
import { api } from "./api.ts";
import { removalPrompt } from "./tierRemoval.ts";

const tier = { id: 4, name: "fast", level: 2, copies: 1 };

test("Force Remove confirms the tier and copy count, even for an empty tier", () => {
  for (const copies of [0, 1, 2]) {
    const prompt = removalPrompt({ ...tier, copies }, true);
    assert.match(prompt, /fast .Tier 2/);
    assert.ok(prompt.includes(`stop tracking ${copies} ${copies === 1 ? "copy" : "copies"}.`));
    assert.match(prompt, /Files will remain on disk/);
    assert.match(prompt, /separate archive tier/);
  }
  assert.equal(removalPrompt({ ...tier, copies: 0 }, false), "Remove tier fast (Tier 2)? It holds no copies.");
});

test("only Force Remove sends confirmation details and surfaces server refusals", async (t) => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: { getItem: () => null } });
  t.after(() => { Reflect.deleteProperty(globalThis, "localStorage"); });
  let reason = "";
  const fetch = t.mock.method(globalThis, "fetch", async (_url: string, init: RequestInit) => {
    assert.equal(init.method, "DELETE");
    return reason ? Response.json({ detail: reason }, { status: 409 }) : new Response(null, { status: 204 });
  });
  await api.removeTier(tier.id);
  assert.equal(fetch.mock.calls[0].arguments[0], "/api/tiers/4");
  for (const copies of [0, 1]) {
    await api.forceRemoveTier({ ...tier, copies });
    assert.equal(fetch.mock.calls.at(-1)!.arguments[0],
      `/api/tiers/4?force=true&expected_name=fast&expected_copies=${copies}`);
  }
  for (reason of ["missing verified archive copy", "copy count changed", "scan under way"]) {
    await assert.rejects(api.forceRemoveTier(tier), new RegExp(reason));
  }
});

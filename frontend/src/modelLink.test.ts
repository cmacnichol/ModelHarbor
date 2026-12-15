// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { downloadAgainHref, noModelAt, parseModelAt, pickVariant } from "./modelLink.ts";

const OLD = "a".repeat(40);
const NEW = "b".repeat(40);

function variant(over: Record<string, unknown> = {}) {
  return { id: "o/m-GGUF#Q4_K_M", repo: "o/m-GGUF", revision: NEW, format: "gguf", quantization: "Q4_K_M", ...over };
}

test("Download again opens the removed model's own commit and variant", () => {
  const href = downloadAgainHref({ repo: "o/m-GGUF", revision: OLD, format: "gguf", quantization: "Q8_0" });
  assert.equal(href, `#model/o/m-GGUF?revision=${OLD}&format=gguf&quantization=Q8_0`);
  const [route, query] = href.slice(1).split("?");
  assert.equal(route, "model/o/m-GGUF");
  assert.deepEqual(parseModelAt(query), { revision: OLD, format: "gguf", quantization: "Q8_0" });
});

test("a whole-repo variant without a quantization keeps its format", () => {
  const href = downloadAgainHref({ repo: "o/m", revision: OLD, format: "safetensors", quantization: null });
  assert.equal(href, `#model/o/m?revision=${OLD}&format=safetensors`);
  assert.deepEqual(parseModelAt(href.split("?")[1]), { revision: OLD, format: "safetensors", quantization: null });
});

test("an entry without a commit opens the page at its newest commit", () => {
  assert.equal(downloadAgainHref({ repo: "o/m", revision: null, format: "gguf", quantization: "Q4_0" }), "#model/o/m");
});

test("an address without a query, or with a revision that is not a commit, asks for nothing", () => {
  assert.deepEqual(parseModelAt(""), noModelAt());
  assert.equal(parseModelAt("revision=main&format=gguf").revision, null);
  assert.equal(parseModelAt(`revision=${OLD.slice(0, 8)}`).revision, null);
});

test("the page selects the variant the address names, at that commit", () => {
  const at = { revision: OLD, format: "gguf", quantization: "q8_0" };
  const variants = [
    variant({ id: "o/m-GGUF#Q4_K_M", revision: OLD }),
    variant({ id: "o/m-GGUF#Q8_0", quantization: "Q8_0", revision: OLD }),
  ];
  assert.equal(pickVariant(variants, "o/m-GGUF", at)?.id, "o/m-GGUF#Q8_0");
});

test("no variant is picked at another commit, of another format, or when none is asked for", () => {
  const at = { revision: OLD, format: "gguf", quantization: "Q4_K_M" };
  assert.equal(pickVariant([variant({ revision: NEW })], "o/m-GGUF", at), undefined);
  assert.equal(pickVariant([variant({ revision: OLD, format: "mlx" })], "o/m-GGUF", at), undefined);
  assert.equal(pickVariant([variant({ revision: OLD, repo: "o/other" })], "o/m-GGUF", at), undefined);
  assert.equal(pickVariant([variant({ revision: OLD })], "o/m-GGUF", noModelAt()), undefined);
});

test("a whole-repo variant matches on a missing quantization", () => {
  const v = variant({ id: "o/m#default", repo: "o/m", format: "safetensors", quantization: null, revision: OLD });
  assert.equal(pickVariant([v], "o/m", { revision: OLD, format: "safetensors", quantization: null })?.id, "o/m#default");
});

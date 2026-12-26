// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { downloadAgainHref, isRecordedAs, modelCardHref, noModelAt, parseModelAt, pickVariant } from "./modelLink.ts";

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
  assert.deepEqual(parseModelAt(query), { revision: OLD, format: "gguf", quantization: "Q8_0", show: null });
});

test("a whole-repo variant without a quantization keeps its format", () => {
  const href = downloadAgainHref({ repo: "o/m", revision: OLD, format: "safetensors", quantization: null });
  assert.equal(href, `#model/o/m?revision=${OLD}&format=safetensors`);
  assert.deepEqual(parseModelAt(href.split("?")[1]), { revision: OLD, format: "safetensors", quantization: null, show: null });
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
  const at = { ...noModelAt(), revision: OLD, format: "gguf", quantization: "q8_0" };
  const variants = [
    variant({ id: "o/m-GGUF#Q4_K_M", revision: OLD }),
    variant({ id: "o/m-GGUF#Q8_0", quantization: "Q8_0", revision: OLD }),
  ];
  assert.equal(pickVariant(variants, "o/m-GGUF", at)?.id, "o/m-GGUF#Q8_0");
});

test("no variant is picked at another commit, of another format, or when none is asked for", () => {
  const at = { ...noModelAt(), revision: OLD, format: "gguf", quantization: "Q4_K_M" };
  assert.equal(pickVariant([variant({ revision: NEW })], "o/m-GGUF", at), undefined);
  assert.equal(pickVariant([variant({ revision: OLD, format: "mlx" })], "o/m-GGUF", at), undefined);
  assert.equal(pickVariant([variant({ revision: OLD, repo: "o/other" })], "o/m-GGUF", at), undefined);
  assert.equal(pickVariant([variant({ revision: OLD })], "o/m-GGUF", noModelAt()), undefined);
});

test("a variant the library records with another format label is picked by either label", () => {
  const v = variant({ id: "o/m#default", repo: "o/m", format: "safetensors", quantization: "4bit", library_format: "mlx" });
  const at = (format: string) => ({ ...noModelAt(), format, quantization: "4bit" });
  assert.equal(pickVariant([v], "o/m", at("mlx"))?.id, "o/m#default");
  assert.equal(pickVariant([v], "o/m", at("safetensors"))?.id, "o/m#default");
  assert.equal(pickVariant([v], "o/m", at("gguf")), undefined);
  assert.equal(pickVariant([v], "o/m", { ...at("mlx"), quantization: "8bit" }), undefined);
  // The service names no other label, or is an older one that does not know the field.
  for (const library_format of [null, undefined]) assert.equal(isRecordedAs({ format: "safetensors", library_format }, "mlx"), false);
});

test("a whole-repo variant matches on a missing quantization", () => {
  const v = variant({ id: "o/m#default", repo: "o/m", format: "safetensors", quantization: null, revision: OLD });
  assert.equal(pickVariant([v], "o/m", { ...noModelAt(), revision: OLD, format: "safetensors", quantization: null })?.id, "o/m#default");
});

test("Model card opens the model's own commit and variant and asks for the card", () => {
  const href = modelCardHref({ repo: "o/m-GGUF", revision: OLD, format: "gguf", quantization: "Q8_0" });
  assert.equal(href, `#model/o/m-GGUF?revision=${OLD}&format=gguf&quantization=Q8_0&show=card`);
  assert.deepEqual(parseModelAt(href!.split("?")[1]), {
    revision: OLD, format: "gguf", quantization: "Q8_0", show: "card",
  });
});

test("Model card without a commit opens the newest one, still at the model's variant", () => {
  const href = modelCardHref({ repo: "o/m", revision: null, format: "mlx", quantization: null });
  assert.equal(href, "#model/o/m?format=mlx&show=card");
  assert.deepEqual(parseModelAt(href!.split("?")[1]), { ...noModelAt(), format: "mlx", show: "card" });
});

test("a local artifact has no model card link", () => {
  assert.equal(modelCardHref({ repo: "local/loose", revision: null, format: "gguf", quantization: "Q4_0" }), null);
});

test("an address without `show`, or with an unknown value, asks for no part of the page", () => {
  const address = `revision=${OLD}&format=gguf&quantization=Q8_0`;
  const plain = { revision: OLD, format: "gguf", quantization: "Q8_0", show: null };
  assert.deepEqual(parseModelAt(address), plain);
  for (const value of ["files", "", "CARD"]) assert.deepEqual(parseModelAt(`${address}&show=${value}`), plain);
});

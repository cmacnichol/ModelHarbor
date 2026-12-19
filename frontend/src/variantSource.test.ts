// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { variantSource } from "./variantSource.ts";

const v = (repo: string, quantization: string | null, format = "gguf") => ({
  repo,
  key: quantization ?? "default",
  format,
  quantization,
});

test("two repositories of a family holding the same quantization are told apart", () => {
  const a = v("o/M-GGUF", "Q4_K_M");
  const b = v("o/M-RCO-Imatrix-GGUF", "Q4_K_M");
  const base = v("o/M", null, "safetensors");
  const all = [a, b, base];
  assert.equal(variantSource(a, "o/M", all), "GGUF");
  assert.equal(variantSource(b, "o/M", all), "RCO-Imatrix-GGUF");
  assert.equal(variantSource(base, "o/M", all), "safetensors");
});

test("a repository not named after the family shows its own name", () => {
  const a = v("o/M-GGUF", "Q4_K_M");
  const b = v("o/Renamed-GGUF", "Q4_K_M");
  assert.equal(variantSource(b, "o/M", [a, b]), "Renamed-GGUF");
});

test("a page of one repository names none", () => {
  const a = v("o/M-GGUF", "Q4_K_M");
  assert.equal(variantSource(a, "o/M", [a, v("o/M-GGUF", "Q8_0")]), null);
});

test("the quantization a row already shows is not said twice", () => {
  const a = v("o/M-MLX-4bit", "4bit", "mlx");
  const b = v("o/M-MLX-4bit-DWQ", "4bit-dwq", "mlx");
  assert.equal(variantSource(a, "o/M-MLX", [a, b]), null);
  assert.equal(variantSource(b, "o/M-MLX", [a, b]), null);
});

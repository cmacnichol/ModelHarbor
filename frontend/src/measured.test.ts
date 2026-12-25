import assert from "node:assert/strict";
import { test } from "node:test";
import type { Artifact, MeasuredResult } from "./api";
import { basis, facts, olderCommit, title } from "./measured.ts";

const result = (values: Partial<MeasuredResult> = {}): MeasuredResult => ({
  source_repository: "org/m", quantization: "4bit", revision: "a".repeat(40), provider: "studio", model: "m-4bit",
  preset: "default", engine: "oMLX", engine_version: "0.8.9", prompt: "night.txt", prompt_tokens: 14210,
  output_tokens: 512, samples: "valid", samples_used: 3, prompt_tokens_per_s: 2000, generation_tokens_per_s: 51.14,
  time_to_first_token_s: 0.5, load_s: 12.34, load_from_memory: false, end_to_end_s: 19.9,
  end_to_end_is_incomplete: false, started: "2026-12-25T10:00:00Z", url: "https://knots.example.lan/runs/7",
  series_url: "https://knots.example.lan/series?test=7%2Fm-4bit", ...values,
});

const artifact = (values: Partial<Artifact> = {}) =>
  ({ repo: "org/m", quantization: "4bit", revision: "b".repeat(40), superseded: false, ...values }) as Artifact;

test("each figure has its unit", () => {
  assert.deepEqual(facts(result()), [
    ["Generation", "51.1 tokens/s"], ["Reading the prompt", "2,000 tokens/s"], ["First token", "0.50 s"],
    ["Load", "12.3 s"], ["End to end", "19.9 s"],
  ]);
});

test("what was not measured says so, and a load from memory gives no time", () => {
  const shown = Object.fromEntries(facts(result({
    generation_tokens_per_s: null, time_to_first_token_s: null, load_from_memory: true, end_to_end_is_incomplete: true,
  })));
  assert.equal(shown["Generation"], "not measured");
  assert.equal(shown["First token"], "not measured");
  assert.equal(shown["Load"], "from memory");
  assert.equal(shown["End to end"], "19.9 s without the copy");
});

test("a preset is named beside the quantization, and the model where that is not known", () => {
  assert.equal(title(result()), "4bit");
  assert.equal(title(result({ preset: "fast" })), "4bit, fast");
  assert.equal(title(result({ quantization: null })), "m-4bit");
});

test("a line says what the figures rest on", () => {
  assert.equal(basis(result()), "14,210 tokens in, 512 out, through studio with oMLX 0.8.9");
  assert.equal(basis(result({ prompt_tokens: null, engine_version: null })), "512 out, through studio with oMLX");
});

test("a result of another commit than the library's names it", () => {
  assert.equal(olderCommit(result(), [artifact()]), "aaaaaaaaaa");
  assert.equal(olderCommit(result(), [artifact(), artifact({ revision: "a".repeat(40) })]), null);
  assert.equal(olderCommit(result(), [artifact({ superseded: true })]), null);
  assert.equal(olderCommit(result(), [artifact({ quantization: "8bit" })]), null);
  assert.equal(olderCommit(result({ revision: null }), [artifact()]), null);
});

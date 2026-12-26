// What ModelKnots has measured of the models on a page, in words (docs/plan.md, "Benchmark
// records"). ModelKnots keeps the results; ModelHarbor only shows the latest.
import type { Artifact, MeasuredResult } from "./api";

const NOT_MEASURED = "not measured";

const speed = (n: number | null) =>
  n === null ? NOT_MEASURED : `${n >= 100 ? Math.round(n).toLocaleString("en-US") : n.toFixed(1)} tokens/s`;

const seconds = (n: number | null) => (n === null ? NOT_MEASURED : `${n.toFixed(n < 10 ? 2 : 1)} s`);

export function title(r: MeasuredResult): string {
  const model = r.quantization ?? r.model;
  return r.preset === "default" ? model : `${model}, ${r.preset}`;
}

export function facts(r: MeasuredResult): [string, string][] {
  return [
    ["Generation", speed(r.generation_tokens_per_s)],
    ["Reading the prompt", speed(r.prompt_tokens_per_s)],
    ["First token", seconds(r.time_to_first_token_s)],
    ["Load", r.load_from_memory ? "from memory" : seconds(r.load_s)],
    ["End to end", seconds(r.end_to_end_s) + (r.end_to_end_is_incomplete ? " without the copy" : "")],
  ];
}

export function basis(r: MeasuredResult): string {
  const read = r.prompt_tokens === null ? "" : `${r.prompt_tokens.toLocaleString("en-US")} tokens in, `;
  const engine = r.engine_version ? `${r.engine} ${r.engine_version}` : r.engine;
  return `${read}${r.output_tokens.toLocaleString("en-US")} out, through ${r.provider} with ${engine}`;
}

// The commit it was measured with, when the library has moved on from it.
export function olderCommit(r: MeasuredResult, library: Artifact[]): string | null {
  const now = library.filter(
    (a) => !a.superseded && a.repo.toLowerCase() === r.source_repository?.toLowerCase() && a.quantization === r.quantization,
  );
  if (!r.revision || now.length === 0 || now.some((a) => a.revision === r.revision)) return null;
  return r.revision.slice(0, 10);
}

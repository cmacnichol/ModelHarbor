// What the user sets for each engine type of a model, and which types it is known to work
// with (docs/host-agent.md, "Engine support"): a pure module, unit-tested.
import type { Artifact, EngineSupport } from "./api";

export type EngineChoice = "auto" | "works" | "not";

export const chosen = (r: EngineSupport): EngineChoice =>
  r.state === "incompatible" ? "not" : r.works ? "works" : "auto";

// Both lists as the service is to have them once `type` is set to `choice`.
export function withChoice(rows: EngineSupport[], type: string, choice: EngineChoice) {
  const having = (want: EngineChoice) =>
    rows.filter((r) => (r.type === type ? choice : chosen(r)) === want).map((r) => r.type);
  return { works: having("works"), not: having("not") };
}

// The types a model works with as far as is known: the hint the front door gets.
export const worksWith = (a: Artifact): string[] =>
  (a.engine_support ?? []).filter((r) => r.state === "verified" || r.state === "compatible").map((r) => r.type);

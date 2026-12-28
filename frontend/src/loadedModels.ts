// The Loaded models section of the Agents page (docs/host-agent.md, "Agents page"): what an agent's
// engines have loaded. Engines themselves are shown on the Engines page.
import type { Engine } from "./api";

export interface LoadedModel {
  model: string;              // as an engine named it
  artifact: string | null;    // null: not matched to an artifact
  busy: boolean;
}

// A front door and the engine behind it both report one load, so an artifact is listed once,
// and so is an unmatched model that two engines name alike.
export function loadedModels(engines: Engine[]): LoadedModel[] {
  const found = new Map<string, LoadedModel>();
  for (const e of engines) {
    if (!e.loaded) continue;
    const key = e.artifact === null ? `model ${e.model}` : `artifact ${e.artifact}`;
    const seen = found.get(key);
    if (seen) seen.busy ||= e.busy;
    else found.set(key, { model: e.model, artifact: e.artifact, busy: e.busy });
  }
  return [...found.values()];
}

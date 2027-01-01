// A variant's size in memory, where it is not its size on disk (docs/model-browser.md, "Size in
// memory"): llama.cpp reads a large per-layer embedding table from the file as it needs it.

export interface Sized {
  total_bytes: number;
  memory_bytes?: number; // absent from an older service
}

export const MEMORY_TITLE =
  "llama.cpp reads a large table of this model from the drive as needed and does not keep it in memory. Other engines may load all of it.";

// The bytes llama.cpp keeps in memory, or null when that is the whole size.
export function inMemory(v: Sized): number | null {
  return v.memory_bytes !== undefined && v.memory_bytes < v.total_bytes ? v.memory_bytes : null;
}

// A split build and its companion table (docs/model-browser.md, "Variant parsing"): the
// variant lists the repository's tables, the user chooses one, and the page shows the
// variant with that table: its size, its fit and its file among the dependencies.

import type { Fit } from "./api";

export interface TableLike {
  path: string;
  size: number | null;
  sha256: string | null;
  total_bytes: number; // the variant with this table
  memory_bytes?: number; // the same in memory
  fit: Fit;
}

export interface TabledVariant {
  total_bytes: number;
  memory_bytes?: number;
  fit: Fit;
  dependencies: { path: string; size: number | null; sha256: string | null }[];
  include: string[];
  tables?: TableLike[];
  suggested_table?: string | null;
}

// The table the page selects first: the one this variant's registry entry is locked with
// (`locked`: the paths of its lock), else the one the service suggests (the table of the
// build's own quantization, else the smallest). Null for a variant that takes no table.
export function initialTable(v: TabledVariant, locked: string[] = []): string | null {
  const tables = v.tables ?? [];
  if (tables.length === 0) return null;
  const mine = tables.find((t) => locked.includes(t.path));
  return mine?.path ?? v.suggested_table ?? tables[0].path;
}

// The variant as it downloads with the table at `path`: the table is one of its
// dependencies, and size and fit are those with that table. A variant that takes no table,
// or a path it does not offer, is returned as it is.
export function withTable<V extends TabledVariant>(v: V, path: string | null): V {
  const table = (v.tables ?? []).find((t) => t.path === path);
  if (!table) return v;
  return {
    ...v,
    total_bytes: table.total_bytes,
    memory_bytes: table.memory_bytes,
    fit: table.fit,
    dependencies: [...v.dependencies, { path: table.path, size: table.size, sha256: table.sha256 }],
    include: [...v.include, table.path].sort(),
  };
}

// A table's name without its folder.
export function tableName(path: string): string {
  return path.split("/").pop() ?? path;
}

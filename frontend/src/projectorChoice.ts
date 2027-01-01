// The vision projector a GGUF variant downloads with (docs/model-browser.md, "Variant
// parsing"): the variant lists the repository's projectors, the default first, and has one of
// them among its dependencies. The user may pick another before the download.

import type { Fit } from "./api";

export interface ProjectorLike {
  path: string;
  size: number | null;
  sha256: string | null;
  total_bytes: number; // the variant with this projector
  fit: Fit;
  reads?: ("images" | "sound")[] | null; // by its own header; null when it was not read
}

export interface ProjectedVariant {
  revision?: string | null;
  total_bytes: number;
  memory_bytes?: number;
  fit: Fit;
  dependencies: { path: string; size: number | null; sha256: string | null }[];
  include: string[];
  projectors?: ProjectorLike[];
  projector?: string | null; // the one in `dependencies`
  tables?: { path: string; size: number | null; sha256: string | null; total_bytes: number; memory_bytes?: number; fit: Fit }[];
}

// This variant's registry entry, as far as its lock goes.
export interface LockedEntry {
  revision: string | null;
  files?: { path: string }[];
}

const FITS = ["fits", "tight", "too-large"];
// No verdict on one of them is no verdict on both together.
const worse = (a: Fit, b: Fit): Fit =>
  a === null || b === null ? null : FITS.indexOf(a) > FITS.indexOf(b) ? a : b;

// Both sizes with `more` bytes: a projector is kept in memory whole.
const larger = (v: { total_bytes: number; memory_bytes?: number }, more: number) => ({
  total_bytes: v.total_bytes + more,
  ...(v.memory_bytes === undefined ? {} : { memory_bytes: v.memory_bytes + more }),
});

const isProjector = (path: string): boolean => {
  const name = (path.split("/").pop() ?? "").toLowerCase();
  return name.includes("mmproj") && name.endsWith(".gguf");
};

export function lockedProjectors(entry: LockedEntry | undefined): string[] {
  return (entry?.files ?? []).map((f) => f.path).filter(isProjector);
}

// The entry is already locked at the variant's own commit: a download brings the projector
// it has, and the service refuses another one there.
export function projectorFixed(v: ProjectedVariant, entry: LockedEntry | undefined): boolean {
  return !!entry && !!v.revision && entry.revision === v.revision && (entry.files ?? []).length > 0;
}

// The projector the page selects first: the one the entry is locked with, else the default.
export function initialProjector(v: ProjectedVariant, entry?: LockedEntry): string | null {
  const mine = lockedProjectors(entry);
  const offered = v.projectors ?? [];
  if (mine.length === 1 && offered.some((p) => p.path === mine[0])) return mine[0];
  return v.projector ?? null;
}

// The variant as it downloads with the projector at `path`: its size, fit, files and the
// size with each companion table. A path it does not offer changes nothing.
export function withProjector<V extends ProjectedVariant>(v: V, path: string | null): V {
  const next = (v.projectors ?? []).find((p) => p.path === path);
  if (!next || path === v.projector) return v;
  const old = v.dependencies.find((d) => d.path === v.projector);
  const more = (next.size ?? 0) - (old?.size ?? 0);
  return {
    ...v,
    projector: next.path,
    ...larger(v, more),
    fit: next.fit,
    dependencies: [
      ...v.dependencies.filter((d) => d !== old),
      { path: next.path, size: next.size, sha256: next.sha256 },
    ],
    include: [...v.include.filter((p) => p !== old?.path), next.path].sort(),
    // The fit of a table together with a projector is not known here: the worse one.
    tables: v.tables?.map((t) => ({ ...t, ...larger(t, more), fit: worse(t.fit, next.fit) })),
  };
}

// What the picker says a projector is for; empty when its header was not read or names nothing.
export function projectorReads(p: Pick<ProjectorLike, "reads">): string {
  return p.reads?.length ? `for ${p.reads.join(" and ")}` : "";
}

// What a download asks for: the projector shown, or nothing when the lock already decides.
export function requestedProjector(v: ProjectedVariant, entry?: LockedEntry): string | null {
  return projectorFixed(v, entry) || !(v.projectors ?? []).length ? null : (v.projector ?? null);
}

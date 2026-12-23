import type { TransferGroup } from "./api";

export const NOT_AVAILABLE = "not available";

export const PERIODS: { days: number; label: string }[] = [
  { days: 7, label: "Last 7 days" },
  { days: 30, label: "Last 30 days" },
  { days: 90, label: "Last 90 days" },
  { days: 365, label: "Last year" },
  { days: 0, label: "All stored jobs" },
];

function scaled(value: number, units: [number, string][], smallest: string) {
  const [size, unit] = units.find(([least]) => value >= least) ?? [1, smallest];
  const n = value / size;
  return `${size === 1 || n >= 100 ? Math.round(n) : n.toFixed(1)} ${unit}`;
}

const bytes = (n: number) => scaled(n, [[1e12, "TB"], [1e9, "GB"], [1e6, "MB"], [1e3, "kB"]], "B");

const atLeast = (partial: boolean) => (partial ? "at least " : "");

export function duration(seconds: number | null): string {
  if (seconds === null) return NOT_AVAILABLE;
  if (seconds < 1) return "under 1 s";
  const s = Math.round(seconds);
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${s % 60} s`;
  const m = Math.round(s / 60);
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}

export function route(g: TransferGroup): string {
  const name = (tier: string | null) => tier ?? "a deleted tier";
  const to = name(g.tier);
  if (g.op === "copy") return `${g.source_tier_id === null ? "unknown" : name(g.source_tier)} → ${to}`;
  if (g.op === "import") return `on ${to}`;
  return g.op === "remove" ? `from ${to}` : `to ${to}`;
}

// The cells of one row. A null figure is not known, so it never reads as 0.
export function figures(g: TransferGroup) {
  return {
    done: String(g.done),
    failed: g.failed === null ? NOT_AVAILABLE : atLeast(g.failed_at_least) + g.failed,
    size: g.bytes === null ? NOT_AVAILABLE : atLeast(g.bytes_at_least) + bytes(g.bytes),
    duration: duration(g.median_seconds),
    speed: g.median_bytes_per_s === null ? NOT_AVAILABLE : `${bytes(g.median_bytes_per_s)}/s`,
    basis: g.timed > 0 && g.timed < g.done ? `from ${g.timed} of ${g.done} jobs` : null,
  };
}

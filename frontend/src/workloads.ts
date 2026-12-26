// What the Engines page says of a front door's workloads (issue 335; docs/host-agent.md, "Engines
// page"). The service gives them as the front door last named them, so an alias may be one no
// artifact has. Pure, so the rules are unit-tested.
import type { Artifact, EnginesPage, MonitoredEngine } from "./api";

export interface Pointed {
  alias: string;
  missing: boolean; // no artifact in the Library has this alias
}

export interface ShownWorkloads {
  rows: { name: string; artifact: Pointed; draft: Pointed | null }[];
  empty: string | null; // what to say instead of rows
  // Set when they are from an earlier answer than the last read: when it gave them, null when not known.
  earlier: { reported: string | null } | null;
}

/** The aliases that have a current artifact: what the service matches a workload's alias to. */
export const aliasesOf = (rows: Artifact[]) => new Set(rows.filter((a) => !a.superseded).map((a) => a.alias));

/** Whether any front door names an alias, so the page needs the Library's aliases. */
export const namesWorkloads = (page: EnginesPage) =>
  page.hosts.some((h) => h.engines.some((e) => !!e.workloads?.entries?.length));

/** A front door's workloads as its card shows them, or null for any other engine.
 * `known`: the Library's aliases, null while they are not known (then none is marked). */
export function frontDoorWorkloads(
  e: Pick<MonitoredEngine, "status" | "workloads">, known: Set<string> | null,
): ShownWorkloads | null {
  if (!e.workloads) return null;
  const { entries, reported } = e.workloads;
  if (entries === null) return { rows: [], empty: "Not reported yet.", earlier: null };
  const earlier = e.status === "reachable" ? null : { reported };
  const point = (alias: string): Pointed => ({ alias, missing: known !== null && !known.has(alias) });
  return {
    rows: entries.map((w) => ({
      name: w.name, artifact: point(w.alias), draft: w.draft === null ? null : point(w.draft),
    })),
    empty: entries.length > 0 ? null : earlier ? "It had no workloads." : "It has no workloads.",
    earlier,
  };
}

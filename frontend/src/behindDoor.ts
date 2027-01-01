// What the Engines page says of the engines behind a front door, as the front door names them
// (issue 321; docs/host-agent.md, "Engines behind Berth"). Pure, so the rules are unit-tested.
import type { MonitoredEngine } from "./api";

type Model = MonitoredEngine["models"][number];

export interface BehindDoor {
  rows: {
    name: string;
    type: string;
    answers: boolean;
    past: Model[]; // loaded there, and not by the front door
    note: string | null; // what to say beside them, or instead
  }[];
  note: string | null; // what is missing
}

/** The engines behind a front door, or null for any other engine, and while it has reported nothing. */
export function enginesBehind(
  e: Pick<MonitoredEngine, "name" | "type" | "answered" | "behind" | "models">,
): BehindDoor | null {
  if (e.type !== "berth" || !e.answered) return null;
  const engines = e.behind ?? [];
  const silent = e.behind == null || engines.some((b) => b.others === null);
  return {
    rows: engines.map((b) => {
      const past = e.models.filter((m) => m.past_front_door && m.backend === b.name);
      return {
        name: b.name, type: b.type ?? "type not reported", answers: b.reachable, past,
        note: b.others === "unknown"
          ? "It did not say which models it has loaded, so nothing on the serving tier is removed or replaced." +
            (past.length ? " These are from its last answer." : "")
          : null,
      };
    }),
    note: silent
      ? `${e.name}, or the agent that reads it, is older and does not say which models its engines loaded past it. ` +
        `Until both are updated, an oMLX behind it needs an entry of its own, with front_door: ${e.name}.`
      : engines.length === 0 ? "It has no engines." : null,
  };
}

/** The models of an engine's own list: without those shown beside the engine that has them (enginesBehind).
 * One whose engine is not listed stays here, since it is guarded all the same. */
export const ownModels = (e: Pick<MonitoredEngine, "models" | "behind">) =>
  e.models.filter((m) => !m.past_front_door || !e.behind?.some((b) => b.name === m.backend));

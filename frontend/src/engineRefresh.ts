import type { MonitoredEngine } from "./api";

type RefreshState = Pick<
  MonitoredEngine,
  "name" | "type" | "front_door" | "pending_refresh" | "undiscovered" | "unlisted"
>;

export type RefreshNotice =
  | { kind: "front door"; text: string } // Berth refreshes it: nothing for the user to do
  | { kind: "pending"; engine_id: number; change: string; approved: boolean }
  | { kind: "unconfirmed"; text: string }; // the agent refreshed it and folders are missing

/** What the Engines page says about new models reaching an oMLX, or null when there is nothing to say. */
export function refreshNotice(e: RefreshState): RefreshNotice | null {
  if (e.type === "omlx" && e.front_door) {
    const waiting = e.unlisted?.length ? ` Not seen in its list yet: ${e.unlisted.join(", ")}.` : "";
    return { kind: "front door", text: `Berth has oMLX look for new models when a request needs one.${waiting}` };
  }
  if (e.pending_refresh) return { kind: "pending", ...e.pending_refresh };
  if (e.undiscovered?.length) {
    return {
      kind: "unconfirmed",
      text:
        `oMLX reloaded. Waiting for its inventory to list ${e.undiscovered.join(", ")}. ` +
        "The agent will check again. If this persists, check the model directory and read access.",
    };
  }
  return null;
}

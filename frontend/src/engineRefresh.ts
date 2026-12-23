import type { MonitoredEngine } from "./api";

type RefreshState = Pick<
  MonitoredEngine,
  "name" | "type" | "front_door" | "pending_refresh" | "undiscovered" | "unlisted"
>;

export type RefreshNotice =
  | { kind: "front door"; text: string } // Berth refreshes it: nothing for the user to do
  | { kind: "pending"; engine_id: number; change: string; approved: boolean }
  | { kind: "unconfirmed"; text: string }; // the agent refreshed it and folders are missing

/** What the user does when oMLX lists no view at all (issue 268), or null when it does or there are none. */
export function viewsNotice(e: Pick<MonitoredEngine, "front_door" | "unlisted_views">): string | null {
  const views = e.unlisted_views;
  if (!views?.aliases.length) return null;
  const yet = e.front_door ? " This also shows until Berth has oMLX look for new models." : "";
  return (
    `oMLX has not listed ${views.aliases.join(", ")}, stored deeper than it looks. ` +
    `Give it ${views.folder} as a second model folder, once.${yet}`
  );
}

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

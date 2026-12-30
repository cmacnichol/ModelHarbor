// Setting several models to Automatic at once (docs/tiering.md, "Setting several to automatic"):
// which rows can be selected, and what the confirmation says beside the service's preview.
import type { Artifact, AutomaticPreview } from "./api";

type Row = Pick<Artifact, "id" | "superseded" | "removed" | "follows" | "assigned_tier_id">;

// Why a row cannot be selected, or null when it can. The service refuses the same models.
export function cannotSelect(a: Row): string | null {
  if (a.removed) return "removed from the library";
  if (a.superseded) return "superseded by a newer revision";
  if (a.follows.length > 0) return `a dependency: it follows ${a.follows.join(", ")}`;
  if (a.assigned_tier_id === null) return "already automatic";
  return null;
}

// The models the step is for: of those picked, the ones listed now that can still be selected.
// `hidden` counts the picked ones that the filters hide: they are left out.
export function selection<T extends Row>(rows: T[], listed: T[], picked: ReadonlySet<number>) {
  const able = (of: T[]) => of.filter((a) => picked.has(a.id) && cannotSelect(a) === null);
  const chosen = able(listed);
  return { chosen, hidden: able(rows).length - chosen.length };
}

const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
export const models = (n: number) => count(n, "model");

// The preview's actions by when they start.
export function byStart(actions: AutomaticPreview["actions"]) {
  const of = (start: AutomaticPreview["actions"][number]["start"]) => actions.filter((a) => a.start === start);
  return [
    { label: "Queued at once", actions: of("now") },
    { label: "Proposed: each waits for your approval in Transfers", actions: of("approval") },
    { label: "Not now", actions: of("later") },
  ].filter((g) => g.actions.length > 0);
}

// What can still happen later, which no preview can list.
export function laterNotes(p: Pick<AutomaticPreview, "archive_only" | "updates" | "pressure" | "window">): string[] {
  const out = [
    "Later, a front door can have any of these models copied to the serving tier. " +
      (p.pressure === "auto"
        ? `The pressure rule is automatic, so such a copy can take other automatic models off a full serving tier${
            p.window ? "; outside the housekeeping window a full tier refuses it" : ""}.`
        : "The pressure rule is not automatic, so a full serving tier refuses such a copy."),
  ];
  const n = p.archive_only.length;
  if (n > 0)
    out.push(
      `${models(n)} here ${n === 1 ? "has" : "have"} only an archive copy (${p.archive_only.join(", ")}). Once on the serving ` +
        "tier without a copy on a ready tier, a promotion cannot push such a model off; the idle and pressure rules first copy it to a ready tier.",
    );
  if (p.updates.length > 0)
    out.push(
      `No longer retired, ${p.updates.join(", ")} can get the update the update rule left alone, after the next update check.`,
    );
  return out;
}

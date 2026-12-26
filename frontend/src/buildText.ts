// The commit a build was made from, as the Agents page says it (issue 344). Pure, so the text
// is unit-tested (`npm test`).
import type { Build } from "./api";

export function commitText(b: Pick<Build, "commit" | "commit_note">): string {
  if (b.commit) return `commit ${b.commit.slice(0, 12)}${b.commit_note ? `, ${b.commit_note}` : ""}`;
  // An agent from before issue 344 sends neither the commit nor why there is none.
  return `commit not known: ${b.commit_note ?? "this agent does not report it"}`;
}

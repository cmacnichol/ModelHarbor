// What to do while nothing watches the engines on the serving tier (issue 309;
// docs/host-agent.md, "Unwatched serving tier"). The service decides that it is unwatched and
// says why; this only says where to list an engine. Pure, so the text is unit-tested.
import type { Unwatched } from "./api";

export function whereToList(u: Unwatched): string {
  const agents = u.hosts.filter((h) => h !== "local");
  const ways: string[] = [];
  if (agents.length > 0) {
    ways.push(
      `under engines: in the agent.yml of ${agents.join(agents.length === 2 ? " or " : ", ")}, then restart that agent`,
    );
  }
  if (u.hosts.includes("local")) {
    ways.push("under engines: in harbor.yml for this machine, then restart the service");
  }
  if (ways.length === 0) {
    return `Choose an agent for ${u.tier} on the Tiers page (File work by), and list the engines on its host, or the front door, in its agent.yml. An agent that is revoked or needs an upgrade does not count.`;
  }
  return `List the engines there, or the front door, ${ways.join("; or ")}.`;
}

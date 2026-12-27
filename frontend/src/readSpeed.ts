// How fast a tier's drive reads, as the Agents page says it (docs/host-agent.md, "Read speed").
// Pure, so the text is unit-tested (`npm test`).
import type { AgentTierReport } from "./api";

type Measured = Pick<AgentTierReport, "read_speed" | "read_speed_at" | "read_speed_why">;

// `text` is shown, `about` is its tooltip: when it was measured, or why it was not.
export function readSpeed(t: Measured): { text: string; about?: string } {
  if (t.read_speed !== null) {
    const day = t.read_speed_at?.slice(0, 10);
    return { text: `${(t.read_speed / 1e9).toFixed(1)} GB/s`, about: day && `measured ${day}` };
  }
  return { text: "not measured", about: t.read_speed_why ?? "this agent does not report it" };
}

// The mark on the Tiers link (issue 336): the warnings the service puts on a tier, as the Tiers page
// shows them (docs/tiering.md, "Drive space"). It decides nothing itself. Pure, so it is unit-tested.
import type { Tier } from "./api";

export function tierWarnings(
  tiers: Pick<Tier, "name" | "agent_warning" | "space_warning" | "water_warning">[],
): { label: string; text: string } | null {
  const each = tiers
    .map((t) => [t.agent_warning && `${t.name}: ${t.agent_warning}`, t.space_warning, t.water_warning].filter(Boolean))
    .filter((lines) => lines.length > 0);
  if (each.length === 0) return null;
  return {
    label: each.length === 1 ? "1 tier has a warning" : `${each.length} tiers have a warning`,
    text: each.flat().join("\n"),
  };
}

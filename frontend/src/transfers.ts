import type { Job, Jobs, Move } from "./api";

export function groupTransfers(jobs: Job[], moves: Move[], waiting: Jobs["waiting"]) {
  function group(label: string, states: Job["state"][], requests: Move[] = [], waits: Jobs["waiting"] = []) {
    const entries = jobs.filter((j) => states.includes(j.state));
    return { label, jobs: entries, moves: requests, waiting: waits, count: entries.length + requests.length + waits.length };
  }

  // A move request and its individual jobs are separate records with different actions.
  const approved = (...phases: Move["phase"][]) =>
    moves.filter((m) => m.state === "approved" && phases.includes(m.phase));
  const active = group("In progress", ["queued", "running", "cancelling"], approved("queued", "running"));
  const approvals = group("Needs approval", ["proposed"], moves.filter((m) => m.state === "pending"));
  const groups = [
    active,
    approvals,
    group("Waiting", [], approved("waiting_agent", "waiting_room", "blocked"), waiting),
    group("Failed", ["failed"], approved("failed")),
    group("Completed", ["done"], approved("done")),
    group("Cancelled", ["cancelled"], approved("cancelled")),
  ];
  return { active, approvals, groups };
}

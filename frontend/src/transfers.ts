import type { Job, Jobs, Move } from "./api";

export function groupTransfers(jobs: Job[], moves: Move[], waiting: Jobs["waiting"]) {
  function group(label: string, states: Job["state"][], requests: Move[] = [], waits: Jobs["waiting"] = []) {
    const entries = jobs.filter((j) => states.includes(j.state));
    return { label, jobs: entries, moves: requests, waiting: waits, count: entries.length + requests.length + waits.length };
  }

  // A move request and its individual jobs are separate records with different actions.
  return [
    group("In progress", ["queued", "running", "cancelling"], moves.filter((m) => m.state === "approved")),
    group("Needs approval", ["proposed"], moves.filter((m) => m.state === "pending")),
    group("Waiting", [], [], waiting),
    group("Failed", ["failed"]),
    group("Completed", ["done"]),
    group("Cancelled", ["cancelled"]),
  ];
}

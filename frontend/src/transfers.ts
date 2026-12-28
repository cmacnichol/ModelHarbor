import type { Job, Jobs, Move } from "./api";

export function transferTimes({ started, finished }: Pick<Job, "started" | "finished">) {
  const stamps = [];
  if (started) stamps.push({ label: "Started", value: started });
  if (finished) stamps.push({ label: "Finished", value: finished });
  return stamps.map(({ label, value }) => ({
    label,
    value,
    text: new Date(value).toISOString().slice(0, 19).replace("T", " ") + " UTC",
  }));
}

// What a job or a waiting action does, in words. `trim` removes the projector files a choice
// gave up; the copy stays (docs/tiering.md, "Choosing one projector").
export const opText = (op: string): string => (op === "trim" ? "remove projector files" : op);

export interface TransferGroup {
  label: string;
  jobs: Job[];
  moves: Move[];
  waiting: Jobs["waiting"];
  count: number;
}

// The groups with one artifact's transfers only. A waiting action names its artifact by
// label alone, which is unique.
export function transfersOf(groups: TransferGroup[], artifact: { id: number; label: string }): TransferGroup[] {
  return groups.map((g) => {
    const jobs = g.jobs.filter((j) => j.artifact_id === artifact.id);
    const moves = g.moves.filter((m) => m.artifact_id === artifact.id);
    const waiting = g.waiting.filter((w) => w.artifact === artifact.label);
    return { label: g.label, jobs, moves, waiting, count: jobs.length + moves.length + waiting.length };
  });
}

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

import { useCallback, useEffect, useRef, useState } from "react";
import { api, type Jobs, type Move } from "./api";
import { groupTransfers } from "./transfers";

export type TransferFeed = ReturnType<typeof useTransfers>;

export function useTransfers(visible: boolean) {
  const [jobs, setJobs] = useState<Jobs | null>(null);
  const [moves, setMoves] = useState<Move[]>([]);
  const [error, setError] = useState("");
  const sequence = useRef(0);
  const refresh = useCallback(async () => {
    const request = ++sequence.current;
    const [work, requests] = await Promise.allSettled([api.jobs(), api.moves()]);
    if (request !== sequence.current) return;
    setJobs(work.status === "fulfilled" ? work.value : null);
    setMoves(requests.status === "fulfilled" ? requests.value : []);
    setError([work, requests].flatMap((r) => r.status === "rejected" ? [String(r.reason)] : []).join(" · "));
  }, []);
  useEffect(() => {
    let stopped = false;
    let timer: number;
    async function poll() {
      await refresh();
      if (!stopped) timer = window.setTimeout(poll, visible ? 3000 : 30000);
    }
    void poll();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [refresh, visible]);

  const groups = groupTransfers(jobs?.jobs ?? [], moves, jobs?.waiting ?? []);
  const [active, approvals] = groups;
  return { jobs, groups, active, approvals, error, refresh };
}

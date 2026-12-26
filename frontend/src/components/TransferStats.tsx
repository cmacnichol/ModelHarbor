import { useEffect, useState } from "react";
import { api, type TransferStats as Stats } from "../api";
import { opText } from "../transfers";
import { figures, PERIODS, route } from "../transferStats";

// How many transfers were done and failed, how much they moved, how long they took and how
// fast they were (docs/tiering.md, "Transfer statistics"). While open, read every 10 seconds,
// and at once when the period or `ended` changes. `ended` names the jobs of the page's list
// that ended; it has the newest 30 of those, so a long transfer can end without being in it.
const REFRESH_MS = 10000;

export default function TransferStats({ ended }: { ended: string }) {
  const [open, setOpen] = useState(false);
  const [days, setDays] = useState(30);
  const [stats, setStats] = useState<Stats | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!open) return;
    let stale = false;
    let timer: number;
    async function poll() {
      try {
        const s = await api.transferStats(days);
        if (!stale) { setStats(s); setError(""); }
      } catch (e) {
        if (!stale) { setStats(null); setError(e instanceof Error ? e.message : String(e)); }
      }
      if (!stale) timer = window.setTimeout(poll, REFRESH_MS);
    }
    void poll();
    return () => {
      stale = true;
      clearTimeout(timer);
    };
  }, [open, days, ended]);

  const shown = stats?.days === days ? stats : null; // never one period's figures under another
  return (
    <details className="found-panel" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary><h2>Statistics</h2></summary>
      <p>
        <label>
          Period{" "}
          <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {PERIODS.map((p) => <option key={p.days} value={p.days}>{p.label}</option>)}
          </select>
        </label>
      </p>
      {error && <p role="alert">{error}</p>}
      {!shown && !error && <p>Loading statistics…</p>}
      {shown?.groups.length === 0 && <p>No transfer was done or failed in this period.</p>}
      {shown && shown.groups.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Operation</th>
              <th>Tiers</th>
              <th className="num">Done</th>
              <th className="num">Failed</th>
              <th className="num">Size</th>
              <th className="num">Median duration</th>
              <th className="num">Median speed</th>
            </tr>
          </thead>
          <tbody>
            {shown.groups.map((g) => {
              const f = figures(g);
              return (
                <tr key={`${g.op}/${g.source_tier_id}/${g.tier_id}`}>
                  <td>{opText(g.op)}</td>
                  <td>{route(g)}</td>
                  <td className="num">{f.done}</td>
                  <td className="num">{f.failed}</td>
                  <td className="num">{f.size}</td>
                  <td className="num">
                    {f.duration}
                    {f.basis && <div className="muted small">{f.basis}</div>}
                  </td>
                  <td className="num">{f.speed}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      <p className="muted small">
        Each job counts once, as it ended last. Duration and speed are medians of the jobs done in one run, from
        an agent taking the job to its result, checks included. A job that was retried, resumed or taken again
        is not in them.
      </p>
    </details>
  );
}

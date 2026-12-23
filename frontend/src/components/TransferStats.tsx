import { useEffect, useState } from "react";
import { api, type TransferStats as Stats } from "../api";
import { figures, PERIODS, route } from "../transferStats";

// How many transfers were done and failed, how much they moved, how long they took and how
// fast they were (docs/tiering.md, "Transfer statistics"). Read when opened, when the period
// changes, and again when `ended`, which names the jobs that ended lately, changes.
export default function TransferStats({ ended }: { ended: string }) {
  const [open, setOpen] = useState(false);
  const [days, setDays] = useState(30);
  const [stats, setStats] = useState<Stats | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!open) return;
    let stale = false;
    api.transferStats(days).then(
      (s) => { if (!stale) { setStats(s); setError(""); } },
      (e) => { if (!stale) { setStats(null); setError(e instanceof Error ? e.message : String(e)); } },
    );
    return () => { stale = true; };
  }, [open, days, ended]);

  const shown = stats?.days === days ? stats : null; // never one period's figures under another
  return (
    <details className="found-panel" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary><h3>Statistics</h3></summary>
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
                  <td>{g.op}</td>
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

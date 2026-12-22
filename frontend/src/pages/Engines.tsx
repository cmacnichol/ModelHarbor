// Agents report engine state and perform oMLX refreshes on their own machines.
import { useEffect, useState } from "react";
import { api, since, type EngineHost, type EnginesPage, type EngineStatus, type MonitoredEngine } from "../api";

const STATUS_CLASS: Record<EngineStatus, string> = {
  reachable: "copy copy-verified",
  "not reachable": "copy copy-missing",
  stale: "badge warn",
  "not reported": "badge",
  "needs upgrade": "badge warn",
};

function statusHint(e: MonitoredEngine, staleAfter: number): string {
  switch (e.status) {
    case "reachable":
      return "it answered its agent's last read";
    case "not reachable":
      return `it did not answer its agent's last read${e.error ? `: ${e.error}` : ""}; its last loaded models still count as in use`;
    case "stale":
      return `no report for more than ${Math.round(staleAfter)}s: its agent stopped reporting; its last report still counts`;
    case "not reported":
      return "its agent lists it but has not reported it yet";
    case "needs upgrade":
      return "its agent speaks an older protocol and is refused: its last report is kept but counts for nothing until the agent is upgraded";
  }
}

const ACTIVITY: Record<string, string> = { api: "API", log: "log file" };

function RefreshControl({ e, host }: { e: MonitoredEngine; host: string }) {
  const [sending, setSending] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const pending = e.pending_refresh;
  if (!pending) return null;

  async function refresh() {
    if (!pending || !confirm(
      `Refresh ${e.name} on ${host} now? This unloads every model loaded in this engine and can interrupt requests.`
    )) return;
    setSending(true);
    setError(null);
    try {
      await api.refreshEngine(pending.engine_id, pending.change);
      setSubmitted(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  }

  return (
    <div>
      <span className="badge warn">Refresh pending</span>{" "}
      <span className="small">
        {pending.approved || submitted
          ? "Immediate refresh approved for the next agent check."
          : "The agent will refresh when it confirms no models are loaded."}
      </span>
      {!pending.approved && !submitted && (
        <button disabled={sending || !e.configured || e.status !== "reachable"} onClick={refresh}>
          Refresh now…
        </button>
      )}
      {error && <div className="error">{error}</div>}
    </div>
  );
}

function EngineCard({ e, staleAfter, host }: { e: MonitoredEngine; staleAfter: number; host: string }) {
  const loaded = e.models.filter((m) => m.loaded);
  return (
    <section className="side-box agent">
      <div className="row page-head">
        <span>
          <strong>{e.name}</strong> <span className="muted">{e.type ?? "unknown type"}</span>{" "}
          <span className={STATUS_CLASS[e.status]} title={statusHint(e, staleAfter)}>{e.status}</span>
          {!e.configured && e.status !== "not reported" && (
            <span className="badge" title="Its agent no longer lists this engine; its last report is kept">
              not listed
            </span>
          )}
        </span>
        {e.ui_url && (
          <a href={e.ui_url} target="_blank" rel="noopener noreferrer" title="Its web interface, as configured (ui_url)">
            Open web UI ↗
          </a>
        )}
      </div>
      <RefreshControl key={`${e.pending_refresh?.change}/${e.seen}`} e={e} host={host} />
      {!!e.undiscovered?.length && (
        <div role="status">
          <span className="badge warn">Discovery unconfirmed</span>{" "}
          <span className="small">
            oMLX reloaded. Waiting for its inventory to list {e.undiscovered.join(", ")}.
            {" "}The agent will check again. If this persists, check the model directory and read access.
          </span>
        </div>
      )}
      <dl className="facts">
        <div>
          <dt>Last report</dt>
          <dd title={e.seen ?? undefined}>
            {e.seen ? since(e.seen) : "none yet"}
            {e.status === "not reachable" && e.answered && (
              <span className="muted"> · last answered {since(e.answered)}</span>
            )}
          </dd>
        </div>
        <div>
          <dt>URL</dt>
          <dd className="mono">{e.url ?? "—"}</dd>
        </div>
        <div>
          <dt>Activity from</dt>
          <dd>{e.activity ? ACTIVITY[e.activity] ?? e.activity : "—"}</dd>
        </div>
        <div>
          <dt>Loads</dt>
          <dd title={e.loads === "at-start" ? "serves the one model it was started with" : e.loads === "itself" ? "loads any model it holds when a request names it" : undefined}>
            {e.loads ?? "—"}
          </dd>
        </div>
        {e.front_door && (
          <div>
            <dt>Behind</dt>
            <dd title="Its front door sends it requests. A model both report is one load and is counted once.">
              {e.front_door}
            </dd>
          </div>
        )}
        <div>
          <dt>Active profile</dt>
          <dd>
            {e.profile ? (
              <>
                <span className="mono">{e.profile.name}</span>
                {e.profile.artifact && <span className="muted"> ({e.profile.artifact})</span>}
              </>
            ) : (
              <span className="muted">none</span>
            )}
          </dd>
        </div>
      </dl>
      {e.status === "not reachable" && e.error && <p className="small warn-text">{e.error}</p>}
      <h4>Models {loaded.length > 0 && <span className="muted small">({loaded.length} loaded)</span>}</h4>
      {e.models.length === 0 ? (
        <p className="small muted">{e.status === "not reported" ? "Not reported yet." : "None loaded."}</p>
      ) : (
        <ul className="plain">
          {e.models.map((m, i) => (
            <li key={`${m.model}/${m.artifact_id ?? i}`}>
              <span className="mono">{m.model}</span>{" "}
              {m.artifact ? (
                <span className="muted">→ {m.artifact}</span>
              ) : (
                <span className="warn-text">
                  → unknown model{m.loaded && " · serving tier removals and replacements blocked"}
                </span>
              )}{" "}
              {m.loaded ? <span className="badge lib">loaded</span> : <span className="badge">not loaded</span>}
              {m.busy && <span className="badge warn">busy</span>}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function HostGroup({ h, staleAfter }: { h: EngineHost; staleAfter: number }) {
  const local = h.agent_id === null;
  return (
    <div className="engine-host">
      <h3>
        {local ? "This machine" : h.host}{" "}
        <span className={`badge agent-${h.agent_status.replace(" ", "-")}`}>
          {local ? "local agent" : "agent"} {h.agent_status}
        </span>
      </h3>
      {h.engines.map((e) => (
        <EngineCard key={e.name} e={e} host={h.host} staleAfter={staleAfter} />
      ))}
    </div>
  );
}

export default function EnginesPage() {
  const [data, setData] = useState<EnginesPage | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = () =>
    api.engines().then((d) => {
      setData(d);
      setError(null);
    }).catch((e) => setError(e instanceof Error ? e.message : String(e)));

  // Refresh about once per engine interval, so status and ages stay current.
  const interval = Math.max(5, data?.engine_interval_s ?? 15) * 1000;
  useEffect(() => {
    load();
    const timer = setInterval(load, interval);
    return () => clearInterval(timer);
  }, [interval]);

  if (!data) return <div className="page muted">{error ?? "Loading…"}</div>;

  return (
    <div className="page agents">
      <div className="row page-head">
        <h2>Engines</h2>
      </div>
      <p className="muted small">
        The inference engines each agent watches on its host, as the agent last reported them. This service never
        contacts an engine itself. Add an engine, or its web UI link (ui_url), in the agent's agent.yml.
      </p>
      {error && <div className="error">{error}</div>}
      {data.hosts.length === 0 && (
        <p className="muted">No engines reported. List the engines on a host under engines: in its agent.yml.</p>
      )}
      {data.hosts.map((h) => (
        <HostGroup key={h.agent_id ?? "local"} h={h} staleAfter={data.stale_after_s} />
      ))}
    </div>
  );
}

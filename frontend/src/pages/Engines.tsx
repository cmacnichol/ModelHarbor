// Agents report engine state and perform oMLX refreshes on their own machines.
import { useEffect, useState } from "react";
import { api, since, type Capability, type EngineHost, type EnginesPage, type EngineStatus, type MonitoredEngine } from "../api";
import { enginesBehind, ownModels } from "../behindDoor";
import { refreshNotice, viewsNotice } from "../engineRefresh";
import { whereToList } from "../unwatched";
import { aliasesOf, frontDoorWorkloads, namesWorkloads, type Pointed } from "../workloads";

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

const CAPABILITY: Record<Capability, string> = {
  loaded: "which models are loaded",
  busy: "whether a model is serving",
  requests: "request counts",
  tokens: "token counts",
  backend: "which engine runs a model",
  refresh: "refresh of its model folder",
};

const named = (names: Capability[]) => names.map((n) => CAPABILITY[n]).join(", ");

function lifecycle(e: MonitoredEngine): string {
  switch (e.lifecycle_owner) {
    case "front_door":
      return `the front door, ${e.front_door}`;
    case "engine":
      return "the engine itself, when a request names a model";
    case "host":
      return "the host: it serves the model it was started with";
    default:
      return "not reported";
  }
}

function RefreshControl({ e, host }: { e: MonitoredEngine; host: string }) {
  const [sending, setSending] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const notice = refreshNotice(e);
  if (!notice) return null;
  if (notice.kind === "front door") return <p className="small muted">{notice.text}</p>;
  if (notice.kind === "unconfirmed") {
    return (
      <div role="status">
        <span className="badge warn">Discovery unconfirmed</span> <span className="small">{notice.text}</span>
      </div>
    );
  }
  const pending = notice;

  async function refresh() {
    if (!confirm(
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

function PointedAlias({ to }: { to: Pointed }) {
  return to.missing ? (
    <span className="warn-text">{to.alias} (no artifact has this alias)</span>
  ) : (
    <span className="muted">{to.alias}</span>
  );
}

// What a front door's workloads point to, which the in-use guard keeps also while nothing is loaded.
function Workloads({ e, aliases }: { e: MonitoredEngine; aliases: Set<string> | null }) {
  const shown = frontDoorWorkloads(e, aliases);
  if (!shown) return null;
  return (
    <>
      <h3>Workloads</h3>
      {shown.earlier && (
        <p className="small muted">
          From its last answer{shown.earlier.reported && <>, {since(shown.earlier.reported)}</>}.
        </p>
      )}
      {shown.empty ? (
        <p className="small muted">{shown.empty}</p>
      ) : (
        <ul className="plain" aria-label={`Workloads of ${e.name}`}>
          {shown.rows.map((w) => (
            <li key={w.name}>
              <span className="mono">{w.name}</span> <span className="muted">→</span> <PointedAlias to={w.artifact} />
              {w.draft && (
                <span className="small"> <span className="muted">· draft</span> <PointedAlias to={w.draft} /></span>
              )}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function ModelRow({ m }: { m: MonitoredEngine["models"][number] }) {
  return (
    <li>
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
      {m.loaded && !m.past_front_door && (
        <span className="muted small"> {m.backend ? `runs on ${m.backend}` : "backend not reported"}</span>
      )}
    </li>
  );
}

// The engines a front door sends requests to, with what is loaded there that it did not load.
function Behind({ e }: { e: MonitoredEngine }) {
  const shown = enginesBehind(e);
  if (!shown) return null;
  return (
    <>
      <h3>Engines</h3>
      {shown.note && <p className="small muted">{shown.note}</p>}
      {shown.rows.length > 0 && (
        <ul className="plain" aria-label={`Engines of ${e.name}`}>
          {shown.rows.map((b) => (
            <li key={b.name}>
              <span className="mono">{b.name}</span> <span className="muted">{b.type}</span>{" "}
              <span className={b.answers ? "copy copy-verified" : "badge"} title={`As ${e.name} saw it at its last answer`}>
                {b.answers ? "answers" : "does not answer"}
              </span>
              {b.note && <div className="small warn-text">{b.note}</div>}
              {b.past.length > 0 && (
                <>
                  <div className="small muted">Not loaded by {e.name}, which unloads them once nobody uses them:</div>
                  <ul className="plain">{b.past.map((m, i) => <ModelRow key={`${m.model}/${i}`} m={m} />)}</ul>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function EngineCard({ e, staleAfter, host, aliases }: {
  e: MonitoredEngine; staleAfter: number; host: string; aliases: Set<string> | null;
}) {
  const models = ownModels(e);
  const loaded = models.filter((m) => m.loaded);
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
      {viewsNotice(e) && (
        <div role="status">
          <span className="badge warn">Views not listed</span> <span className="small">{viewsNotice(e)}</span>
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
          <dt>Agent reads</dt>
          <dd className="mono" title="Where the agent on that host reads it. It says nothing about who else can reach it.">
            {e.url ?? "—"}
          </dd>
        </div>
        <div>
          <dt>Clients use</dt>
          <dd title="Only as configured (client_url), and for an engine behind a front door as the front door's entry has it. An engine that answers its agent is not open to clients by that.">
            {e.client_url ? (
              <>
                <span className="mono">{e.client_url}</span>
                {e.front_door && <span className="muted"> · through {e.front_door}</span>}
              </>
            ) : (
              <span className="muted">{e.front_door ? `through ${e.front_door}` : "no address configured"}</span>
            )}
          </dd>
        </div>
        {e.restrictions && (
          <div>
            <dt>Restrictions</dt>
            <dd>{e.restrictions}</dd>
          </div>
        )}
        <div>
          <dt>Activity from</dt>
          <dd>{e.activity ? ACTIVITY[e.activity] ?? e.activity : "—"}</dd>
        </div>
        <div>
          <dt>Models loaded by</dt>
          <dd>{lifecycle(e)}</dd>
        </div>
        <div>
          <dt>Supported</dt>
          <dd title="What the agent can read from it or do to it, by its last answer">
            {e.capabilities ? named(e.capabilities.supported) || "nothing" : <span className="muted">not reported</span>}
          </dd>
        </div>
        {!!e.capabilities?.unsupported.length && (
          <div>
            <dt>Not supported</dt>
            <dd>{named(e.capabilities.unsupported)}</dd>
          </div>
        )}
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
      <h3>Models {loaded.length > 0 && <span className="muted small">({loaded.length} loaded)</span>}</h3>
      {models.length === 0 ? (
        <p className="small muted">{e.status === "not reported" ? "Not reported yet." : "None loaded."}</p>
      ) : (
        <ul className="plain">
          {models.map((m, i) => <ModelRow key={`${m.model}/${m.artifact_id ?? i}`} m={m} />)}
        </ul>
      )}
      <Behind e={e} />
      <Workloads e={e} aliases={aliases} />
    </section>
  );
}

function HostGroup({ h, staleAfter, aliases }: {
  h: EngineHost; staleAfter: number; aliases: Set<string> | null;
}) {
  const local = h.agent_id === null;
  return (
    <div className="engine-host">
      <h2>
        {local ? "This machine" : h.host}{" "}
        <span className={`badge agent-${h.agent_status.replace(" ", "-")}`}>
          {local ? "local agent" : "agent"} {h.agent_status}
        </span>
      </h2>
      {h.engines.map((e) => (
        <EngineCard key={e.name} e={e} host={h.host} staleAfter={staleAfter} aliases={aliases} />
      ))}
    </div>
  );
}

export default function EnginesPage() {
  const [data, setData] = useState<EnginesPage | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The Library's aliases, read only for a front door's workloads; null: not known.
  const [aliases, setAliases] = useState<Set<string> | null>(null);

  const load = () =>
    api.engines().then((d) => {
      setData(d);
      setError(null);
      if (namesWorkloads(d)) api.artifacts().then((rows) => setAliases(aliasesOf(rows))).catch(() => setAliases(null));
    }).catch((e) => setError(e instanceof Error ? e.message : String(e)));

  // Refresh about once per engine interval, so status and ages stay current.
  const interval = Math.max(5, data?.engine_interval_s ?? 15) * 1000;
  useEffect(() => {
    load();
    const timer = setInterval(load, interval);
    return () => clearInterval(timer);
  }, [interval]);

  if (!data) return <div className="page"><h1>Engines</h1><p className="muted">{error ?? "Loading…"}</p></div>;

  return (
    <div className="page agents">
      <div className="row page-head">
        <h1>Engines</h1>
      </div>
      <p className="muted small">
        The inference engines each agent watches on its host, as the agent last reported them. This service never
        contacts an engine itself. Add an engine, or its web UI link (ui_url), in the agent's agent.yml.
      </p>
      {error && <div className="error">{error}</div>}
      {data.unwatched && (
        <div className="unwatched" role="status">
          <p>
            <strong className="warn-text">Not known what is loaded on {data.unwatched.tier}.</strong>{" "}
            {data.unwatched.reason[0].toUpperCase() + data.unwatched.reason.slice(1)}.
          </p>
          <p>{whereToList(data.unwatched)}</p>
          <p className="muted small">
            Until then the Library shows the use of models there as not known, and nothing holds back removing
            or demoting one that an engine has loaded.
          </p>
        </div>
      )}
      {data.hosts.length === 0 && !data.unwatched && (
        <p className="muted">No engines reported. List the engines on a host under engines: in its agent.yml.</p>
      )}
      {data.hosts.map((h) => (
        <HostGroup key={h.agent_id ?? "local"} h={h} staleAfter={data.stale_after_s} aliases={aliases} />
      ))}
    </div>
  );
}

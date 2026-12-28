// Agents: the local agent and every host agent, what each reports, and their tokens
// (docs/host-agent.md, "Agents page").
import { useEffect, useState } from "react";
import {
  api,
  gb,
  since,
  type AgentCreated,
  type AgentInstall,
  type Agents,
  type AgentTierReport,
  type Build,
  type Engine,
  type HostAgent,
} from "../api";

import { guessOs, installCommand, refNote } from "../agentInstall";
import { commitText } from "../buildText";
import { loadedModels } from "../loadedModels";
import { readSpeed } from "../readSpeed";

const MIN_TOKEN = 24;

const STATUS_HINT: Record<HostAgent["status"], string> = {
  active: "pinged within the expected interval",
  inactive: "has not pinged lately; its tiers fall back to the local agent where that is ticked",
  "never connected": "has never pinged this service",
  revoked: "its token is refused",
};

function StatusBadge({ status }: { status: HostAgent["status"] }) {
  return (
    <span className={`badge agent-${status.replace(" ", "-")}`} title={STATUS_HINT[status]}>
      {status}
    </span>
  );
}

// Where an agent has one tier: the root it names, and the model folder it opens (the root plus
// the tier's folder, as the service gave it). Paths wrap; the folder is in the title.
function WhereCell({ t }: { t: AgentTierReport }) {
  const title = t.folder !== null ? `Folder: ${t.folder || "(the root itself)"}` : undefined;
  if (!t.root && !t.path) return <td className="small path"><span className="muted">—</span></td>;
  return (
    <td className="small path" title={title}>
      <div className="mono">{t.root ?? "—"}</div>
      {t.path && t.path !== t.root && (
        <div className="muted">opens <span className="mono">{t.path}</span></div>
      )}
    </td>
  );
}

// Whether the root is a mount point, reported only when its agent.yml sets mount: true.
function Mount({ t }: { t: AgentTierReport }) {
  if (t.mount === null) return <span className="muted" title="mount: true is not set for this tier in its agent.yml">not checked</span>;
  if (!t.mount) return <span className="copy copy-missing">not a mount point</span>;
  return (
    <span title={t.mount_source ?? undefined}>
      <span className="copy copy-verified">mounted</span>
      {t.mount_source && <span className="mono muted"> {t.mount_source}</span>}
    </span>
  );
}

// The read and write checks of one tier's model folder (docs/host-agent.md, "Read and write checks").
// A failed check is an error: jobs that need that access wait. Read-only is what the agent's
// agent.yml or the tier's settings on the Tiers page ask for, so it is shown as expected.
function Access({ t }: { t: AgentTierReport }) {
  const when = t.checked ? `checked ${since(t.checked)}` : undefined;
  if (t.error) return <span className="copy copy-missing" title={when}>{t.error}</span>;
  const readOnly = t.read_only || t.read_only_set;
  if (t.read === null && t.write === null && !readOnly) {
    return <span className="muted" title={t.read_why ?? undefined}>not checked</span>;
  }
  return (
    <span title={when}>
      {t.read && <span className="copy copy-verified">read</span>}{" "}
      {readOnly ? (
        <span className="badge" title={t.read_only
          ? "read_only: true in its agent.yml: no job writes here"
          : "set read-only for this agent on the Tiers page: no job writes here"}>read-only</span>
      ) : (
        t.write && <span className="copy copy-verified">write</span>
      )}
    </span>
  );
}

// How fast the tier's drive reads. The agent measures it by itself, once, when nothing else uses the host.
function ReadSpeed({ t }: { t: AgentTierReport }) {
  const { text, about } = readSpeed(t);
  return <span className={t.read_speed === null ? "muted" : undefined} title={about}>{text}</span>;
}

// What the agent's engines have loaded; each engine is shown on the Engines page.
function Models({ engines, title }: { engines: Engine[]; title: string }) {
  const models = loadedModels(engines);
  return (
    <>
      <h3>{title}</h3>
      {models.length === 0 ? (
        <p className="small muted">None reported as loaded.</p>
      ) : (
        <ul className="plain">
          {models.map((m) => (
            <li key={`${m.model}/${m.artifact}`}>
              <span className="mono">{m.model}</span>
              {m.artifact && <span className="muted"> ({m.artifact})</span>}
              {m.busy && <span className="badge warn">busy</span>}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

// The version, and the commit it was built from (the whole of it in the title).
function BuildCell({ b, children }: { b: Build; children?: React.ReactNode }) {
  return (
    <dd title={b.commit ?? undefined}>
      {b.version ?? "—"}
      {b.version !== null && <span className="muted"> · {commitText(b)}</span>}
      {children}
    </dd>
  );
}

function CopyBlock({ label, text }: { label: string; text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="yaml">
      <div className="small muted">{label}</div>
      <button
        className="copy"
        onClick={() =>
          navigator.clipboard.writeText(text).then(() => {
            setCopied(true);
            setTimeout(() => setCopied(false), 1500);
          })
        }
      >
        {copied ? "Copied" : "Copy"}
      </button>
      <pre>{text}</pre>
    </div>
  );
}

// How to install an agent on each OS: the first command, links to the OS page that owns the
// full steps, and an agent.yml to start from (issue 143). Collapsed; the browser's OS first.
function InstallPanel() {
  const [info, setInfo] = useState<AgentInstall | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    api.agentInstall().then(setInfo).catch(() => setFailed(true));
  }, []);
  if (failed) return null; // an older service has no install endpoint: the page stays as it was
  if (!info) return null;
  const mine = guessOs(navigator.platform);
  const systems = [...info.systems].sort((a, b) => Number(b.id === mine) - Number(a.id === mine));
  return (
    <details className="install-panel side-box">
      <summary><strong>Install an agent</strong> <span className="muted small">on macOS, Windows or Linux</span></summary>
      <p className="small muted">
        {refNote(info)} Full steps, every OS: <a href={info.common} target="_blank" rel="noreferrer">deploy/agent/README</a>.
      </p>
      {systems.map((s) => (
        <details key={s.id} open={s.id === mine}>
          <summary>{s.label}</summary>
          <CopyBlock label={`Install the command (${s.label})`} text={installCommand(s.id, info)} />
          <p className="small">
            <a href={s.readme} target="_blank" rel="noreferrer">{s.label} steps</a>
            {s.files.map((f) => (
              <span key={f.url}> · <a href={f.url} target="_blank" rel="noreferrer">{f.label}</a></span>
            ))}
          </p>
        </details>
      ))}
      <CopyBlock label="agent.yml to start from (the token goes in agent.env, not here)" text={info.config} />
      <p className="small">
        <a href={info.example} target="_blank" rel="noreferrer">agent.example.yml</a> has an example for each OS. Add the
        agent above first: its token is shown once.
      </p>
    </details>
  );
}

// The token is in this response only; the service keeps its hash.
function CreatedBox({ created, onDone }: { created: AgentCreated; onDone: () => void }) {
  return (
    <section className="side-box created">
      <h2>Token for {created.agent.name}</h2>
      <p className="warn-text small">
        This token is shown once. Copy it now: the service keeps only its hash and cannot show it again.
      </p>
      <CopyBlock label="Token" text={created.token} />
      <CopyBlock label="On the agent's host" text={created.env} />
      <CopyBlock label="agent.yml to start from" text={created.config} />
      <div className="row">
        <button className="primary" onClick={onDone}>I have copied it</button>
      </div>
    </section>
  );
}

function TokenForm({
  withName,
  submitLabel,
  onSubmit,
  onCancel,
}: {
  withName: boolean;
  submitLabel: string;
  onSubmit: (name: string, token: string | null) => Promise<void>;
  onCancel: () => void;
}) {
  const [name, setName] = useState("");
  const [token, setToken] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const short = token.trim().length > 0 && token.trim().length < MIN_TOKEN;

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      await onSubmit(name.trim(), token.trim() || null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
    setBusy(false);
  }

  return (
    <form className="tier-form" onSubmit={submit}>
      {withName && (
        <label>
          Name
          <input required maxLength={60} value={name} placeholder="ai-01" onChange={(e) => setName(e.target.value)} />
        </label>
      )}
      <label className="wide">
        Token (optional)
        <input
          value={token}
          maxLength={200}
          autoComplete="off"
          placeholder={`leave empty and the service makes one; at least ${MIN_TOKEN} characters`}
          onChange={(e) => setToken(e.target.value)}
        />
      </label>
      {short && <p className="error wide">A token needs at least {MIN_TOKEN} characters.</p>}
      {error && <p className="error wide">{error}</p>}
      <div className="row wide">
        <button type="submit" className="primary" disabled={busy || short || (withName && !name.trim())}>
          {submitLabel}
        </button>
        <button type="button" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

function AgentCard({
  a,
  editing,
  onReplace,
  onRevoke,
  onRemove,
  onCancelReplace,
  onSubmitReplace,
}: {
  a: HostAgent;
  editing: boolean;
  onReplace: () => void;
  onRevoke: () => void;
  onRemove: () => void;
  onCancelReplace: () => void;
  onSubmitReplace: (token: string | null) => Promise<void>;
}) {
  const changed =
    a.changed && (a.status === "active" || a.status === "inactive")
      ? `${a.status} since ${since(a.changed)}`
      : null;
  return (
    <section className="side-box agent">
      <div className="row page-head">
        <span>
          <h2 className="name">{a.name}</h2> <StatusBadge status={a.status} />
          {a.needs_upgrade && (
            <span className="badge warn" title="Its protocol is older than this service accepts for jobs">
              needs upgrade
            </span>
          )}
        </span>
        <span className="row">
          <button onClick={onReplace} disabled={editing}>Replace token</button>
          <button onClick={onRevoke} disabled={a.status === "revoked"}>Revoke</button>
          <button onClick={onRemove}>Remove</button>
        </span>
      </div>
      <dl className="facts">
        <div>
          <dt>Last ping</dt>
          <dd title={a.last_ping ?? undefined}>
            {a.last_ping ? since(a.last_ping) : "never"}
            {changed && <span className="muted"> · {changed}</span>}
          </dd>
        </div>
        <div>
          <dt>Doing</dt>
          <dd>{a.doing ?? "—"}{a.job !== null && <span className="muted"> (job {a.job})</span>}</dd>
        </div>
        <div>
          <dt>Version</dt>
          <BuildCell b={a}>
            {a.protocol !== null && <span className="muted"> · protocol {a.protocol}</span>}
          </BuildCell>
        </div>
        <div>
          <dt>OS</dt>
          <dd>{a.os ?? "—"}</dd>
        </div>
        <div>
          <dt>Does the file work of</dt>
          <dd>{a.chosen_by.join(", ") || <span className="muted">no tier chose it</span>}</dd>
        </div>
      </dl>
      <h3>Tiers it reports</h3>
      {a.tiers.length === 0 ? (
        <p className="small muted">None reported yet.</p>
      ) : (
        <table className="agent-tiers">
          <thead>
            <tr>
              <th>Tier</th>
              <th>Root and model folder on its host</th>
              <th>Mount</th>
              <th>Reached</th>
              <th>Access</th>
              <th className="num">Free</th>
              <th className="num">Read speed</th>
            </tr>
          </thead>
          <tbody>
            {a.tiers.map((t) => (
              <tr key={t.tier}>
                <td>{t.tier}</td>
                <WhereCell t={t} />
                <td className="small"><Mount t={t} /></td>
                <td className="small">
                  {t.reached ? (
                    <span className="copy copy-verified">reached</span>
                  ) : (
                    <>
                      <span className="copy copy-missing">not reached</span>
                      {t.why && <span className="muted"> {t.why}</span>}
                    </>
                  )}
                </td>
                <td className="small"><Access t={t} /></td>
                <td className="num small">
                  {gb(t.free)}
                  {t.total !== null && <span className="muted"> of {gb(t.total)}</span>}
                </td>
                <td className="num small"><ReadSpeed t={t} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <Models title="Loaded models" engines={a.engines} />
      {editing && (
        <div className="replace">
          <h3>Replace token</h3>
          <p className="small warn-text">The old token stops working at once; a job it is running stops.</p>
          <TokenForm
            withName={false}
            submitLabel="Replace token"
            onSubmit={(_name, token) => onSubmitReplace(token)}
            onCancel={onCancelReplace}
          />
        </div>
      )}
    </section>
  );
}

export default function AgentsPage() {
  const [data, setData] = useState<Agents | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [replacing, setReplacing] = useState<number | null>(null);
  const [created, setCreated] = useState<AgentCreated | null>(null);

  const load = () =>
    api.agents().then((d) => {
      setData(d);
      setError(null);
    }).catch((e) => setError(e instanceof Error ? e.message : String(e)));

  // Refresh about once per ping interval, so status and last ping stay current.
  const interval = Math.max(5, data?.ping_interval_s ?? 15) * 1000;
  useEffect(() => {
    load();
    const timer = setInterval(load, interval);
    return () => clearInterval(timer);
  }, [interval]);

  async function act(run: () => Promise<unknown>) {
    setError(null);
    try {
      await run();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    load();
  }

  function revoke(a: HostAgent) {
    if (!confirm(`Revoke ${a.name}? Its token stops working at once; a job it is running stops. Replace its token to let it back in.`)) return;
    act(() => api.revokeAgent(a.id));
  }

  function remove(a: HostAgent) {
    if (!confirm(`Remove ${a.name}? Its reports and engine states are deleted.`)) return;
    act(() => api.removeAgent(a.id));
  }

  if (!data) return <div className="page"><h1>Agents</h1><p className="muted">{error ?? "Loading…"}</p></div>;
  const local = data.local;

  return (
    <div className="page agents">
      <div className="row page-head">
        <h1>Agents</h1>
        <button onClick={() => setAdding(true)} disabled={adding || created !== null}>Add agent</button>
      </div>
      <p className="muted small">
        An agent runs approved transfers on its host and reports copies, free space and engines. It only
        connects out to this service. Choose which agent does each tier's file work on the Tiers page.
      </p>
      {error && <div className="error">{error}</div>}

      <InstallPanel />

      {created && <CreatedBox created={created} onDone={() => setCreated(null)} />}

      {adding && (
        <section className="side-box">
          <h2>Add agent</h2>
          <TokenForm
            withName
            submitLabel="Add agent"
            onSubmit={async (name, token) => {
              const out = await api.addAgent(name, token);
              setAdding(false);
              setCreated(out);
              load();
            }}
            onCancel={() => setAdding(false)}
          />
        </section>
      )}

      <section className="side-box agent">
        <div className="row page-head">
          <span>
            <h2 className="name">Local agent</h2>{" "}
            <span className={`badge agent-${local.active ? "active" : "inactive"}`}>
              {local.active ? "active" : "inactive"}
            </span>
            <span className="badge">built in</span>
          </span>
        </div>
        <p className="small muted">Part of this service: no token. Its root for each tier is in local_roots in harbor.yml (or kept
          from before the upgrade); it works in the tier's folder under that root.</p>
        <dl className="facts">
          <div>
            <dt>Last pass</dt>
            <dd title={local.last_pass ?? undefined}>{local.last_pass ? since(local.last_pass) : "none yet"}</dd>
          </div>
          <div>
            <dt>Version of this service</dt>
            <BuildCell b={local} />
          </div>
          <div>
            <dt>Does the file work of</dt>
            <dd>{local.works.join(", ") || <span className="muted">no tier</span>}</dd>
          </div>
          <div>
            <dt>Fallback for</dt>
            <dd>{local.fallback_for.join(", ") || <span className="muted">no tier</span>}</dd>
          </div>
        </dl>
        {local.tiers.length > 0 && (
          <>
            <h3>Access to its tiers</h3>
            <table className="agent-tiers">
              <thead>
                <tr>
                  <th>Tier</th>
                  <th>Root and model folder on this machine</th>
                  <th>Access</th>
                  <th className="num">Read speed</th>
                </tr>
              </thead>
              <tbody>
                {local.tiers.map((t) => (
                  <tr key={t.tier}>
                    <td>{t.tier}</td>
                    <WhereCell t={t} />
                    <td className="small"><Access t={t} /></td>
                    <td className="num small"><ReadSpeed t={t} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        )}
        <Models title="Loaded models on this machine" engines={local.engines} />
      </section>

      {data.agents.length === 0 && (
        <p className="muted">No host agents yet. Add one, then start it on its host with the token.</p>
      )}
      {data.agents.map((a) => (
        <AgentCard
          key={a.id}
          a={a}
          editing={replacing === a.id}
          onReplace={() => setReplacing(a.id)}
          onRevoke={() => revoke(a)}
          onRemove={() => remove(a)}
          onCancelReplace={() => setReplacing(null)}
          onSubmitReplace={async (token) => {
            if (!confirm(`Replace the token of ${a.name}? The old token stops working at once.`)) return;
            const out = await api.replaceToken(a.id, token);
            setReplacing(null);
            setCreated(out);
            load();
          }}
        />
      ))}
    </div>
  );
}

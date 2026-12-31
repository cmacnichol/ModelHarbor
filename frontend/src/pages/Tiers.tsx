// Tiers: manage tiers (Tier 1-10), budgets and usage, and dry-run proposals (docs/tiering.md).
import { useEffect, useRef, useState } from "react";
import {
  api, gb, since, TIER_LEVELS, TIER_ROLES, type HostAgent, type Proposal, type Tier, type TierAgent, type TierInput,
  type TierRole,
} from "../api";

import { removalPrompt } from "../tierRemoval";
import { opText } from "../transfers";
import StorageReplaced from "../components/StorageReplaced";

const KINDS = ["manual", "schedule", "watermark", "demand", "idle"] as const;

const ROLE_HINT: Record<TierRole, string> = {
  serving: "inference reads here; must be the hottest tier",
  ready: "holds ready copies; a source for promotion",
  archive: "keeps a copy of every model, never served from; must be the coldest tier",
};

function blankTier(tiers: Tier[]): TierInput {
  const free = TIER_LEVELS.find((l) => !tiers.some((t) => t.level === l)) ?? 10;
  const role: TierRole = tiers.some((t) => t.role === "serving") ? "ready" : "serving";
  return { name: "", level: free, role, host: "", folder: "models", local_agent: false, budget_gb: null,
           high_water: 0.9, low_water: 0.8 };
}

// Who does a tier's file work: nobody, the local agent, or one host agent (with the local agent
// as an optional fallback while that agent is not connected).
type WorkBy = { agentId: number | null; local: boolean };

// Which agents the user set this tier read-only for (issue 32): it only narrows access.
type ReadOnly = { local: boolean; agents: number[] };

function TierForm({
  initial,
  tiers,
  agents,
  self,
  submitLabel,
  onSubmit,
  onCancel,
}: {
  initial: TierInput;
  tiers: Tier[];
  agents: HostAgent[];
  self?: Tier;
  submitLabel: string;
  onSubmit: (v: TierInput, swap: boolean, agentId: number | null, readOnly: ReadOnly) => Promise<void>;
  onCancel: () => void;
}) {
  const [v, setV] = useState(initial);
  const [agentId, setAgentId] = useState<number | null>(self?.agent_id ?? null);
  const [readOnly, setReadOnly] = useState<ReadOnly>({
    local: self?.local_read_only ?? false,
    agents: self?.read_only_agents ?? [],
  });
  const [budget, setBudget] = useState(initial.budget_gb?.toString() ?? "");
  const [error, setError] = useState<string | null>(null);
  const occupant = tiers.find((t) => t.level === v.level && t.id !== self?.id);
  const set = <K extends keyof TierInput>(k: K, val: TierInput[K]) => setV({ ...v, [k]: val });

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    try {
      await onSubmit({ ...v, budget_gb: budget.trim() ? Number(budget) : null }, !!occupant, agentId, readOnly);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <form className="tier-form" onSubmit={submit}>
      <label>
        Name
        <input required maxLength={40} value={v.name} onChange={(e) => set("name", e.target.value)} />
      </label>
      <label>
        Level
        <select value={v.level} onChange={(e) => set("level", Number(e.target.value))}>
          {TIER_LEVELS.map((l) => {
            const t = tiers.find((x) => x.level === l && x.id !== self?.id);
            const taken = t ? (self ? ` (swap with ${t.name})` : ` (${t.name})`) : "";
            return (
              <option key={l} value={l} disabled={!!t && !self}>
                Tier {l}
                {taken}
              </option>
            );
          })}
        </select>
      </label>
      <label>
        Role
        <select value={v.role} onChange={(e) => set("role", e.target.value as TierRole)} title={ROLE_HINT[v.role]}>
          {TIER_ROLES.map((r) => {
            const holder = r !== "ready" && tiers.find((t) => t.role === r && t.id !== self?.id);
            return (
              <option key={r} value={r} disabled={!!holder}>
                {r}
                {holder ? ` (${holder.name})` : ""}
              </option>
            );
          })}
        </select>
      </label>
      <label>
        Host
        <input value={v.host} placeholder="ai-01" onChange={(e) => set("host", e.target.value)} />
      </label>
      <label className="wide">
        Folder
        <input value={v.folder} placeholder="models" spellCheck={false}
               onChange={(e) => set("folder", e.target.value)} />
        <span className="small muted">
          The folder that holds the tier's models, relative and the same on every machine; empty means
          the root itself. Each machine names its own root: a host agent in its agent.yml, the local
          agent in local_roots in harbor.yml.
          {self && self.copies > 0 && " The folder changes only while the tier holds no copies."}
        </span>
      </label>
      <WorkBySelect
        value={{ agentId, local: v.local_agent }}
        agents={agents}
        host={v.host}
        onChange={(w) => {
          setAgentId(w.agentId);
          set("local_agent", w.local);
        }}
      />
      {self && (
        <ReadOnlyList self={self} agents={agents} work={{ agentId, local: v.local_agent }}
                      value={readOnly} onChange={setReadOnly} />
      )}
      <label>
        Budget (GB)
        <input inputMode="decimal" value={budget} placeholder="unset" onChange={(e) => setBudget(e.target.value)} />
      </label>
      <label>
        High water
        <input type="number" min={0.05} max={1} step={0.05} value={v.high_water}
               onChange={(e) => set("high_water", Number(e.target.value))} />
      </label>
      <label>
        Low water
        <input type="number" min={0.05} max={1} step={0.05} value={v.low_water}
               onChange={(e) => set("low_water", Number(e.target.value))} />
      </label>
      {occupant && self && (
        <p className="small muted wide">{occupant.name} moves to Tier {self.level}.</p>
      )}
      {error && <div className="error wide">{error}</div>}
      <div className="row wide">
        <button type="submit" className="primary">{submitLabel}</button>
        <button type="button" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

function WorkBySelect({
  value,
  agents,
  host,
  onChange,
}: {
  value: WorkBy;
  agents: HostAgent[];
  host: string;
  onChange: (w: WorkBy) => void;
}) {
  const choice = value.agentId !== null ? `agent:${value.agentId}` : value.local ? "local" : "none";
  const usable = agents.filter((a) => a.status !== "revoked" || a.id === value.agentId);
  const chosen = agents.find((a) => a.id === value.agentId);
  return (
    <>
      <label className="wide">
        File work by
        <select
          value={choice}
          onChange={(e) => {
            const c = e.target.value;
            if (c === "none") onChange({ agentId: null, local: false });
            else if (c === "local") onChange({ agentId: null, local: true });
            else onChange({ agentId: Number(c.slice(6)), local: value.agentId === null ? false : value.local });
          }}
        >
          <option value="none">Nobody</option>
          <option value="local">Local agent</option>
          {usable.map((a) => (
            <option key={a.id} value={`agent:${a.id}`}>
              {a.name} ({a.status})
            </option>
          ))}
        </select>
        <span className="small muted">
          {choice === "none"
            ? "no agent does this tier's file work; scans and transfers on it wait"
            : choice === "local"
              ? "this service does the tier's file work itself, in the tier's folder under its root on this machine (local_roots in harbor.yml)"
              : `${chosen?.name ?? "the agent"} does the tier's file work on ${host || "its host"}`}
        </span>
      </label>
      {value.agentId !== null && (
        <label className="check wide">
          <input type="checkbox" checked={value.local}
                 onChange={(e) => onChange({ ...value, local: e.target.checked })} />
          Fall back to the local agent
          <span className="muted">while {chosen?.name ?? "the agent"} is not connected</span>
        </label>
      )}
    </>
  );
}

// The tier's agent list in its settings, with a Read-only box per agent: one row per agent
// that has the tier in its agent.yml (as the server lists them), the agent chosen above, and
// the local agent while Local agent is ticked above.
function ReadOnlyList({
  self,
  agents,
  work,
  value,
  onChange,
}: {
  self: Tier;
  agents: HostAgent[];
  work: WorkBy;
  value: ReadOnly;
  onChange: (r: ReadOnly) => void;
}) {
  const rows: TierAgent[] = self.agents.filter((r) => r.agent_id !== null);
  const chosen = agents.find((a) => a.id === work.agentId);
  if (chosen && !rows.some((r) => r.agent_id === chosen.id)) {
    rows.unshift({ agent_id: chosen.id, name: chosen.name, part: "file work", read_only: false,
                   access: "not reported yet", error: false });
  }
  const local = self.agents.find((r) => r.agent_id === null);
  if (work.local) {
    rows.splice(chosen ? 1 : 0, 0, local ?? { agent_id: null, name: "local agent", part: "file work",
                                              read_only: false, access: "not checked yet", error: false });
  }
  const checked = (r: TierAgent) => (r.agent_id === null ? value.local : value.agents.includes(r.agent_id));
  const toggle = (r: TierAgent, on: boolean) => {
    if (r.agent_id === null) onChange({ ...value, local: on });
    else {
      const id = r.agent_id;
      onChange({ ...value, agents: on ? [...value.agents, id] : value.agents.filter((a) => a !== id) });
    }
  };
  return (
    <fieldset className="wide tier-agents">
      <legend>Agents with this tier</legend>
      {rows.length === 0 && <p className="small muted">No agent has this tier yet.</p>}
      {rows.map((r) => (
        <label key={r.agent_id ?? "local"} className="check">
          <input type="checkbox" checked={checked(r)} onChange={(e) => toggle(r, e.target.checked)} />
          Read-only for {r.name}
          <span className="muted small">{r.access}</span>
        </label>
      ))}
      <span className="small muted">
        Read-only only narrows: the agent scans this tier and copies out of it, and never downloads,
        imports, removes or copies into it, or writes its marker. It never makes an agent a writer.
      </span>
    </fieldset>
  );
}

// The tier's agent list on its card: who has the tier and what each may do there.
// One volume's drive space: used of total as a bar, the free bytes, and when it was read. Old
// reports are greyed; no report says so and never shows 0 (issue 137).
function Drive({ free, total, reported, stale, highWater }: {
  free?: number | null; total?: number | null; reported?: string | null;
  stale?: boolean; highWater: number;
}) {
  if (free == null) return <div className="small muted">drive space: not reported</div>;
  const full = total ? Math.min(Math.max(1 - free / total, 0), 1) : null;
  const title = reported ? `Read ${since(reported)}${stale ? " (old: no report for three checks)" : ""}` : undefined;
  return (
    <div className={`drive small ${stale ? "stale" : ""}`} title={title}>
      {full !== null && (
        <span className="drive-bar" role="img"
              aria-label={`${(full * 100).toFixed(0)}% full`}>
          <span className={`drive-fill ${!stale && full > highWater ? "high" : ""}`}
                style={{ width: `${full * 100}%` }} />
        </span>
      )}
      <span className="muted">
        {gb(free)} free{total ? ` of ${gb(total)}` : ""}
        {stale && reported ? ` · last reported ${since(reported)}` : ""}
      </span>
    </div>
  );
}

function AgentList({ t }: { t: Tier }) {
  if (t.agents.length === 0) return null;
  return (
    <ul className="tier-agent-list small">
      {t.agents.map((r) => (
        <li key={r.agent_id ?? "local"}>
          <span>{r.name}</span>
          {r.part !== "mapped" && <span className="muted"> · {r.part}</span>}
          {" · "}
          {r.access.startsWith("read-only") ? (
            <span className="badge" title="Expected: no job writes this tier through this agent">
              {r.access}
            </span>
          ) : (
            <span className={r.error ? "warn-text" : "muted"}>{r.access}</span>
          )}
          <Where t={t} r={r} />
          <Drive free={r.space_free} total={r.space_total} reported={r.space_reported}
                 stale={r.space_stale} highWater={t.high_water} />
        </li>
      ))}
    </ul>
  );
}

const ROOT_FROM: Record<"harbor.yml" | "database", string> = {
  "harbor.yml": "from local_roots in harbor.yml",
  database: "kept from before the upgrade; set it in local_roots in harbor.yml to change it",
};

// Where one agent has the tier, read-only: its root, the model folder it opens (root plus the
// tier's folder) and, when the agent was asked to check it, whether the root is a mount point.
// The local agent's root comes from the tier (local_root), with where it comes from.
function Where({ t, r }: { t: Tier; r: TierAgent }) {
  const local = r.agent_id === null;
  const root = local ? t.local_root : r.root;
  const path = local ? t.local_path : r.path;
  if (!root && !path) return null; // the local agent without a root: its access says why
  const from = local && t.local_root_from ? ROOT_FROM[t.local_root_from] : null;
  const folder = r.folder ?? t.folder;
  const title = [
    root && `Root: ${root}${from ? ` (${from})` : ""}`,
    `Folder: ${folder || "(the root itself)"}`,
    path && `Model folder: ${path}`,
  ].filter(Boolean).join("\n");
  return (
    <>
      <div className="where muted" title={title}>
        root{from && <> ({t.local_root_from === "database" ? "kept from before the upgrade" : "harbor.yml"})</>}{" "}
        <span className="mono">{root ?? "—"}</span>
      </div>
      {path && (
        <div className="where muted" title={title}>
          opens <span className="mono">{path}</span>
        </div>
      )}
      {r.mount === true && (
        <div className="where muted" title={r.mount_source ?? undefined}>
          {r.mount_source ? <>mounted from <span className="mono">{r.mount_source}</span></> : "a mount point"}
        </div>
      )}
      {r.mount === false && !r.error && <div className="warn-text">The root is not a mount point.</div>}
    </>
  );
}

function workLabel(t: Tier): string {
  if (t.agent) return t.local_agent ? `${t.agent}, local agent as fallback` : t.agent;
  return t.local_agent ? "Local agent" : "Nobody (file work waits)";
}

export default function Tiers({ onTiers }: { onTiers: (tiers: Tier[]) => void }) {
  const [tiers, setTiers] = useState<Tier[]>([]);
  const [kind, setKind] = useState<(typeof KINDS)[number]>("schedule");
  const [aliases, setAliases] = useState("");
  const [op, setOp] = useState<"promote" | "demote">("promote");
  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [explanation, setExplanation] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [replacing, setReplacing] = useState<number | null>(null); // the tier whose storage was replaced
  const [tierError, setTierError] = useState<string | null>(null);
  const [agents, setAgents] = useState<HostAgent[]>([]);
  const [pingS, setPingS] = useState(15);
  const [loadError, setLoadError] = useState<string | null>(null);

  // Only the latest request counts: a slow answer must not undo what a later one showed.
  const latest = useRef(0);
  const reload = async () => {
    const request = ++latest.current;
    try {
      const list = await api.tiers();
      if (request !== latest.current) return;
      setTiers(list);
      onTiers(list);
      setLoadError(null);
    } catch (e) {
      if (request === latest.current) setLoadError(e instanceof Error ? e.message : String(e));
    }
  };
  useEffect(() => {
    api.agents().then((a) => {
      setAgents(a.agents);
      setPingS(a.ping_interval_s);
    }).catch(() => setAgents([]));
  }, []);

  // Refresh about once per ping interval, as the Agents page does, so a share that goes away or
  // comes back shows here too. Not while a form is open: it is compared with the tier it was
  // opened on.
  const refreshing = editing === null;
  const interval = Math.max(5, pingS) * 1000;
  useEffect(() => {
    if (!refreshing) return;
    reload();
    const timer = setInterval(reload, interval);
    return () => {
      clearInterval(timer);
      latest.current++;   // an answer still on its way comes too late
    };
  }, [refreshing, interval]);

  async function save(t: Tier | undefined, v: TierInput, swap: boolean, agentId: number | null,
                      readOnly?: ReadOnly) {
    if (t) {
      // The folder is sent only when it changes: the server refuses a new folder while the tier
      // holds copies (409), and its text is shown in the form.
      const { folder, ...rest } = v;
      const body = folder.trim() === t.folder ? rest : { ...rest, folder: folder.trim() };
      // The agent is sent only when it changes. Every tier change may need the admin
      // token: api.ts asks for it once and sends it from then on.
      const agent =
        agentId === t.agent_id ? {} : agentId === null ? { clear_agent: true } : { agent_id: agentId };
      const ro = readOnly ? { local_read_only: readOnly.local, read_only_agents: readOnly.agents } : {};
      await api.updateTier(t.id, { ...body, ...agent, ...ro, clear_budget: v.budget_gb === null, swap });
    } else {
      // A new tier takes its agent in a second call: adding a tier does not accept one.
      const added = await api.addTier({ ...v, folder: v.folder.trim() });
      if (agentId !== null) {
        try {
          await api.updateTier(added.id, { agent_id: agentId });
        } catch (e) {
          setEditing(null);
          await reload();
          throw new Error(`Tier ${added.name} was added, but its agent was not set: ${e instanceof Error ? e.message : e}`);
        }
      }
    }
    setEditing(null);
    setProposal(null);
    await reload();
  }

  async function marker(t: Tier) {
    setTierError(null);
    try {
      await api.writeMarker(t.id);
      await reload();
    } catch (e) {
      setTierError(e instanceof Error ? e.message : String(e));
    }
  }

  async function move(t: Tier, dir: -1 | 1) {
    // Swap with the neighbouring tier, or step to the next free level.
    const i = tiers.findIndex((x) => x.id === t.id);
    const next = tiers[i + dir];
    const level = next ? next.level : t.level + dir;
    setTierError(null);
    try {
      await api.updateTier(t.id, { level, swap: true });
      setProposal(null);
      await reload();
    } catch (e) {
      setTierError(e instanceof Error ? e.message : String(e));
    }
  }

  async function remove(t: Tier, force = false) {
    if (!confirm(removalPrompt(t, force))) return;
    setTierError(null);
    try {
      if (force) await api.forceRemoveTier(t);
      else await api.removeTier(t.id);
      setProposal(null);
      await reload();
    } catch (e) {
      setTierError(e instanceof Error ? e.message : String(e));
    }
  }

  async function evaluate() {
    setError(null);
    setExplanation(null);
    const list = aliases.split(/[\s,]+/).filter(Boolean);
    try {
      setProposal(
        await api.evaluate({
          kind,
          aliases: list,
          op: kind === "manual" && list.length ? op : null,
          tier: null,
        }),
      );
    } catch (e) {
      setError(String(e));
    }
  }

  return (
    <div className="page">
      <div className="row page-head">
        <h1>Storage tiers</h1>
        <button onClick={() => setEditing("new")} disabled={editing !== null || tiers.length >= 10}>
          Add tier
        </button>
      </div>
      <p className="muted small">
        Tier 1 is the hottest. Each tier has a role: one serving tier (the hottest, where inference
        reads), ready tiers, and at most one archive tier (the coldest).
      </p>
      {loadError && <div className="error">{loadError}</div>}
      {tierError && <div className="error">{tierError}</div>}
      {tiers.length > 0 && !tiers.some((t) => t.role === "serving") && (
        <div className="note">No serving tier: set one tier's role to serving before evaluating.</div>
      )}
      {editing === "new" && (
        <div className="tier editing">
          <TierForm initial={blankTier(tiers)} tiers={tiers} agents={agents} submitLabel="Add tier"
                    onSubmit={(v, _swap, agentId) => save(undefined, v, false, agentId)}
                    onCancel={() => setEditing(null)} />
        </div>
      )}
      <div className="tiers">
        {tiers.map((t, i) => {
          const pct = t.budget_bytes ? Math.min(100, (100 * t.used_bytes) / t.budget_bytes) : 0;
          if (editing === t.id) {
            return (
              <div key={t.id} className="tier editing">
                <TierForm
                  initial={{ name: t.name, level: t.level, role: t.role, host: t.host, folder: t.folder,
                             local_agent: t.local_agent, budget_gb: t.budget_gb,
                             high_water: t.high_water, low_water: t.low_water }}
                  tiers={tiers} agents={agents} self={t} submitLabel="Save"
                  onSubmit={(v, swap, agentId, readOnly) => save(t, v, swap, agentId, readOnly)}
                  onCancel={() => setEditing(null)} />
              </div>
            );
          }
          return (
            <div key={t.id} className="tier">
              <div className="row">
                <span>
                  <span className="level">Tier {t.level}</span> <strong>{t.name}</strong>
                </span>
                <span className="badge" title={ROLE_HINT[t.role]}>{t.role}</span>
              </div>
              <div className="small muted">
                {t.host || "no host"} · folder{" "}
                <span className="mono" title="The same on every machine; each agent adds it to its own root">
                  {t.folder || "(the root itself)"}
                </span>
              </div>
              <div className="small muted">File work by {workLabel(t)}</div>
              {t.agent_warning && <div className="small warn-text">{t.agent_warning}</div>}
              <AgentList t={t} />
              {t.folder_warning && <div className="small warn-text">{t.folder_warning}</div>}
              {t.storage_warning && <div className="small warn-text">{t.storage_warning}</div>}
              {t.folder_waiting && (
                <div className="small muted" title="Scans and transfers on this tier wait until an agent reaches its model folder">
                  {t.folder_waiting}
                </div>
              )}
              {t.read_only_note && <div className="small muted">{t.read_only_note}</div>}
              {t.access_error && (
                <div className="small warn-text" title="Jobs that need this access wait until the next check passes">
                  {t.access_error}
                </div>
              )}
              {t.local_agent && t.local_root && (!t.marker_written || t.marker_lost) && (
                <div className="small row">
                  <span className="warn-text">No tier marker in the model folder.</span>
                  <button onClick={() => marker(t)} disabled={editing !== null}
                          title="Write the marker that tells agents this folder is this tier">
                    Write marker
                  </button>
                </div>
              )}
              <div className="bar">
                <div className="fill" style={{ width: `${pct}%` }} />
                {t.budget_bytes && (
                  <>
                    <div className="mark high" style={{ left: `${t.high_water * 100}%` }} title="high water" />
                    <div className="mark low" style={{ left: `${t.low_water * 100}%` }} title="low water" />
                  </>
                )}
              </div>
              <div className="small muted">
                {gb(t.used_bytes)} of {t.budget_bytes ? gb(t.budget_bytes) : "unset budget"} · {t.copies} copies
              </div>
              <div className="small muted" title="The volume with the least free space among the agents that have this tier">
                {t.reported_free === null
                  ? "drive space: not reported"
                  : `drive: ${gb(t.reported_free)} free${t.reported_total ? ` of ${gb(t.reported_total)}` : ""}` +
                    (t.space_stale && t.space_reported ? ` · last reported ${since(t.space_reported)}` : "")}
              </div>
              {t.space_warning && <div className="small warn-text">{t.space_warning}</div>}
              {t.water_warning && (
                <div className="small warn-text" title="Nothing is removed from the archive to make room; a copy that does not fit waits">
                  {t.water_warning}
                </div>
              )}
              <div className="row tier-actions">
                <button onClick={() => move(t, -1)} disabled={editing !== null || t.level === 1}
                        title="Move hotter (lower level)" aria-label={`Move ${t.name} hotter`}>↑</button>
                <button onClick={() => move(t, 1)} disabled={editing !== null || (t.level === 10 && i === tiers.length - 1)}
                        title="Move colder (higher level)" aria-label={`Move ${t.name} colder`}>↓</button>
                <button onClick={() => setEditing(t.id)} disabled={editing !== null}>Edit</button>
                <button onClick={() => remove(t)} disabled={editing !== null || t.copies > 0 || tiers.length === 1}
                        title={t.copies > 0 ? "Move its copies to another tier first" : "Remove this tier"}>
                  Remove
                </button>
                <button onClick={() => remove(t, true)} disabled={editing !== null || tiers.length === 1}
                        title={tiers.length === 1 ? "At least one tier must remain" :
                          "Forget this tier only if every copy is verified on a separate archive tier"}>
                  Force Remove
                </button>
                <button onClick={() => setReplacing(t.id)} disabled={editing !== null || replacing !== null}
                        title="Its drive or share was replaced or erased: mark its copies missing, so the models are put back">
                  Storage replaced…
                </button>
              </div>
              {replacing === t.id && (
                <StorageReplaced tier={t} onCancel={() => setReplacing(null)}
                                 onDone={() => { setReplacing(null); setProposal(null); void reload(); }} />
              )}
            </div>
          );
        })}
      </div>

      <h2>Evaluate a trigger</h2>
      <p className="muted small">
        Dry run: the policy engine shows what it would promote and demote now, with guards applied. The
        result changes nothing and queues no job. Transfers an automation rule proposes wait for your
        approval in <a href="#transfers">Transfers</a>. Assigning a tier in the Library approves that model's transfers.
      </p>
      <div className="row toolbar">
        <select value={kind} onChange={(e) => setKind(e.target.value as (typeof KINDS)[number])}>
          {KINDS.map((k) => (
            <option key={k}>{k}</option>
          ))}
        </select>
        {(kind === "manual" || kind === "demand") && (
          <input placeholder="aliases, e.g. coder-large" value={aliases} onChange={(e) => setAliases(e.target.value)} />
        )}
        {kind === "manual" && (
          <select value={op} onChange={(e) => setOp(e.target.value as "promote" | "demote")}>
            <option>promote</option>
            <option>demote</option>
          </select>
        )}
        <button className="primary" onClick={evaluate}>Evaluate</button>
      </div>
      {error && <div className="error">{error}</div>}

      {proposal && (
        <div className="proposal">
          <h3>Actions ({proposal.actions.length})</h3>
          {proposal.actions.length === 0 && <p className="muted">Nothing to do.</p>}
          <ul>
            {proposal.actions.map((a, i) => (
              <li key={i}>
                <span className={`op op-${a.op}`}>{a.op === "copy" ? "copy" : "remove"}</span>{" "}
                <span className="mono">{a.alias}</span>{" "}
                {a.op === "copy" ? `${a.source_tier} → ${a.tier}` : `from ${a.tier}`} · {gb(a.bytes)} ·{" "}
                <span className="muted">{a.rule}: {a.reason}</span>
              </li>
            ))}
          </ul>
          {proposal.blocked.length > 0 && (
            <>
              <h3>Blocked ({proposal.blocked.length})</h3>
              <ul>
                {proposal.blocked.map((b, i) => (
                  <li key={i}>
                    <span className="op op-blocked">{opText(b.op)}</span> <span className="mono">{b.alias}</span> on{" "}
                    {b.tier} · <span className="muted">{b.rule}: {b.reason}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
          {proposal.warnings.length > 0 && (
            <>
              <h3>Warnings</h3>
              <ul>
                {proposal.warnings.map((w) => (
                  <li key={w}>{w}</li>
                ))}
              </ul>
            </>
          )}
          <div className="row toolbar">
            <button
              onClick={() =>
                api.explain(proposal).then((r) => setExplanation(r.explanation)).catch((e) => setExplanation(String(e)))
              }
            >
              Explain
            </button>
          </div>
          {explanation && <div className="note">{explanation}</div>}
        </div>
      )}
    </div>
  );
}

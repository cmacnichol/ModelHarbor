// Tiers: manage tiers (Tier 1-10), budgets and usage, and dry-run proposals (docs/tiering.md).
import { useEffect, useState } from "react";
import {
  api, gb, TIER_LEVELS, TIER_ROLES, type Proposal, type Tier, type TierInput, type TierRole,
} from "../api";

const KINDS = ["manual", "schedule", "watermark", "demand", "idle"] as const;

const ROLE_HINT: Record<TierRole, string> = {
  serving: "inference reads here; must be the hottest tier",
  ready: "holds ready copies; a source for promotion",
  archive: "retirement target, never served from; must be the coldest tier",
};

function blankTier(tiers: Tier[]): TierInput {
  const free = TIER_LEVELS.find((l) => !tiers.some((t) => t.level === l)) ?? 10;
  const role: TierRole = tiers.some((t) => t.role === "serving") ? "ready" : "serving";
  return { name: "", level: free, role, host: "", root: "", local_agent: false, budget_gb: null,
           high_water: 0.9, low_water: 0.8 };
}

function TierForm({
  initial,
  tiers,
  self,
  submitLabel,
  onSubmit,
  onCancel,
}: {
  initial: TierInput;
  tiers: Tier[];
  self?: Tier;
  submitLabel: string;
  onSubmit: (v: TierInput, swap: boolean) => Promise<void>;
  onCancel: () => void;
}) {
  const [v, setV] = useState(initial);
  const [budget, setBudget] = useState(initial.budget_gb?.toString() ?? "");
  const [error, setError] = useState<string | null>(null);
  const occupant = tiers.find((t) => t.level === v.level && t.id !== self?.id);
  const set = <K extends keyof TierInput>(k: K, val: TierInput[K]) => setV({ ...v, [k]: val });

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    try {
      await onSubmit({ ...v, budget_gb: budget.trim() ? Number(budget) : null }, !!occupant);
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
        Path
        <input value={v.root} placeholder="/models or \\nas.example.lan\share" onChange={(e) => set("root", e.target.value)} />
      </label>
      <label className="check wide">
        <input type="checkbox" checked={v.local_agent} onChange={(e) => set("local_agent", e.target.checked)} />
        Local agent
        <span className="muted">
          {v.local_agent
            ? "this service does the tier's file work itself and opens the path on its own machine"
            : `file work waits for an agent on ${v.host || "the host"}`}
        </span>
      </label>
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

export default function Tiers() {
  const [tiers, setTiers] = useState<Tier[]>([]);
  const [kind, setKind] = useState<(typeof KINDS)[number]>("schedule");
  const [aliases, setAliases] = useState("");
  const [op, setOp] = useState<"promote" | "demote">("promote");
  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [explanation, setExplanation] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [tierError, setTierError] = useState<string | null>(null);

  const reload = () => api.tiers().then(setTiers).catch((e) => setError(String(e)));
  useEffect(() => {
    reload();
  }, []);

  async function save(t: Tier | undefined, v: TierInput, swap: boolean) {
    if (t) {
      await api.updateTier(t.id, { ...v, clear_budget: v.budget_gb === null, swap });
    } else {
      await api.addTier(v);
    }
    setEditing(null);
    setProposal(null);
    await reload();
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

  async function remove(t: Tier) {
    if (!confirm(`Remove tier ${t.name} (Tier ${t.level})? It holds no copies.`)) return;
    setTierError(null);
    try {
      await api.removeTier(t.id);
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
        <h2>Storage tiers</h2>
        <button onClick={() => setEditing("new")} disabled={editing !== null || tiers.length >= 10}>
          Add tier
        </button>
      </div>
      <p className="muted small">
        Tier 1 is the hottest. Each tier has a role: one serving tier (the hottest, where inference
        reads), ready tiers, and at most one archive tier (the coldest).
      </p>
      {tierError && <div className="error">{tierError}</div>}
      {tiers.length > 0 && !tiers.some((t) => t.role === "serving") && (
        <div className="note">No serving tier: set one tier's role to serving before evaluating.</div>
      )}
      {editing === "new" && (
        <div className="tier editing">
          <TierForm initial={blankTier(tiers)} tiers={tiers} submitLabel="Add tier"
                    onSubmit={(v) => save(undefined, v, false)} onCancel={() => setEditing(null)} />
        </div>
      )}
      <div className="tiers">
        {tiers.map((t, i) => {
          const pct = t.budget_bytes ? Math.min(100, (100 * t.used_bytes) / t.budget_bytes) : 0;
          if (editing === t.id) {
            return (
              <div key={t.id} className="tier editing">
                <TierForm
                  initial={{ name: t.name, level: t.level, role: t.role, host: t.host, root: t.root,
                             local_agent: t.local_agent, budget_gb: t.budget_gb,
                             high_water: t.high_water, low_water: t.low_water }}
                  tiers={tiers} self={t} submitLabel="Save"
                  onSubmit={(v, swap) => save(t, v, swap)} onCancel={() => setEditing(null)} />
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
              <div className="small muted mono" title={t.root}>
                {t.host || "—"}: {t.root || "no path"}
              </div>
              <div className="small muted">
                {t.local_agent ? "Local agent" : `Agent on ${t.host || "the host"} (none yet: file work waits)`}
              </div>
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
              </div>
            </div>
          );
        })}
      </div>

      <h3>Evaluate a trigger</h3>
      <p className="muted small">
        Dry run: the policy engine proposes promotions and demotions with guards applied. Nothing is
        copied or removed; host agents execute approved proposals in phase 3.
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
          <h4>Actions ({proposal.actions.length})</h4>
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
              <h4>Blocked ({proposal.blocked.length})</h4>
              <ul>
                {proposal.blocked.map((b, i) => (
                  <li key={i}>
                    <span className="op op-blocked">{b.op}</span> <span className="mono">{b.alias}</span> on{" "}
                    {b.tier} · <span className="muted">{b.rule}: {b.reason}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
          {proposal.warnings.length > 0 && (
            <>
              <h4>Warnings</h4>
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
            <button disabled title="Phase 3: host agents">Approve (phase 3)</button>
          </div>
          {explanation && <div className="note">{explanation}</div>}
        </div>
      )}
    </div>
  );
}

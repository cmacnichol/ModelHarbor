// Tiers: budgets, usage, and dry-run proposals from the policy engine (docs/tiering.md).
import { useEffect, useState } from "react";
import { api, gb, type Proposal, type Tier } from "../api";

const KINDS = ["manual", "schedule", "watermark", "demand", "idle"] as const;

export default function Tiers() {
  const [tiers, setTiers] = useState<Tier[]>([]);
  const [kind, setKind] = useState<(typeof KINDS)[number]>("schedule");
  const [aliases, setAliases] = useState("");
  const [op, setOp] = useState<"promote" | "demote">("promote");
  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [explanation, setExplanation] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.tiers().then(setTiers).catch((e) => setError(String(e)));
  }, []);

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
      <h2>Storage tiers</h2>
      <div className="tiers">
        {tiers.map((t) => {
          const pct = t.budget_bytes ? Math.min(100, (100 * t.used_bytes) / t.budget_bytes) : 0;
          return (
            <div key={t.name} className="tier">
              <div className="row">
                <strong>{t.name}</strong>
                <span className="muted small">rank {t.rank}</span>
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
                {gb(t.used_bytes)} of {t.budget_bytes ? gb(t.budget_bytes) : "unset budget"}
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

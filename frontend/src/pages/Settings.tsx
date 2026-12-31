// Settings: values the user changes at run time: the inference host's memory (which decides
// the fit badge on every model page), automation and the assistant's provider.
import { Fragment, useEffect, useState } from "react";
import {
  api,
  type AppSettings,
  type Automation,
  type AutomationState,
  type LLMProvider,
  type LLMProviderTest,
  type Mode,
  type MoveSource,
  type UpdateStatus,
} from "../api";

const RULES: { key: "demand" | "idle" | "pressure" | "archive"; label: string; help: string }[] = [
  { key: "demand", label: "Demand", help: "Promote a recently used automatic model to the serving tier" },
  {
    key: "idle",
    label: "Idle",
    help: "Take an automatic model nobody has used lately off the serving tier (with an archive tier: copied to a ready tier first)",
  },
  {
    key: "pressure",
    label: "Pressure",
    help: "Take least recently used automatic models off the serving tier when it would cross its high-water mark",
  },
  { key: "archive", label: "Archive", help: "Copy every model without an archive copy to the archive tier" },
];
const UPDATE_HELP =
  "Download a newer commit of a model whose files changed on the source; it then replaces the older " +
  "revision on every tier that holds it. Starts automatic. Held and retired models are never updated by it. " +
  "It also adds files the source lists that a model lacks at its own commit, to a held model too. " +
  "With Automatic, an embedding model's update still waits for your approval, since indexes built with the older " +
  "revision may have to be rebuilt, and so does one whose model type the source has not settled.";
const MAX_INTERVAL = 8760; // hours: one year

const SOURCES: { key: MoveSource; label: string; help: string }[] = [
  { key: "ui", label: "This app", help: "Move once in the Library" },
  { key: "api", label: "API clients", help: "POST /api/moves" },
  { key: "agent", label: "Agents", help: "An agent asking on behalf of an engine on its host" },
  { key: "front_door", label: "Front door", help: "Berth, asking for a model's files before it loads it" },
  { key: "mcp", label: "MCP clients", help: "Usually a model; it should not approve its own request" },
];

function ModeSelect({ value, onChange, label }: { value: Mode; onChange: (m: Mode) => void; label: string }) {
  return (
    <select value={value} aria-label={label} onChange={(e) => onChange(e.target.value as Mode)}>
      <option value="off">Off</option>
      <option value="propose">Propose (I approve)</option>
      <option value="auto">Automatic</option>
    </select>
  );
}

function AutomationBox() {
  const [state, setState] = useState<AutomationState | null>(null);
  const [form, setForm] = useState<Automation | null>(null);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  // The update check's effective interval (config default or the value saved here).
  const [updates, setUpdates] = useState<UpdateStatus | null>(null);

  const show = (s: AutomationState) => {
    setState(s);
    setForm(s.settings);
  };
  useEffect(() => {
    api.automation().then(show).catch((e) => setNote({ ok: false, text: String(e) }));
    api.updateStatus().then(setUpdates).catch(() => setUpdates(null));
  }, []);
  if (!state || !form) return note ? <p className="error">{note.text}</p> : null;

  const set = (patch: Partial<Automation>) => setForm({ ...form, ...patch });
  const windowOk = !!form.window_start === !!form.window_end;
  // An older service has no update rule: its row is not shown.
  const hasUpdate = state.settings.update !== undefined;
  const hours = form.update_check_hours;
  const intervalOk =
    hours === null || hours === undefined || (Number.isInteger(hours) && hours >= 0 && hours <= MAX_INTERVAL);
  const changed = JSON.stringify(form) !== JSON.stringify(state.settings);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setNote(null);
    try {
      show(await api.setAutomation(form!));
      api.updateStatus().then(setUpdates).catch(() => undefined);
      setNote({ ok: true, text: "Saved. Rules are evaluated on the next pass." });
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : String(err) });
    }
  }

  return (
    <section className="side-box">
      <h2>Automation</h2>
      <p className="muted small">
        What may move automatic models between tiers without you. <em>Propose</em> lists the action in the
        Library and waits for your approval; <em>Automatic</em> runs it. A rule never removes the last
        verified copy, a pinned copy or a copy in use.
      </p>
      <form onSubmit={save}>
        <div className="auto-grid">
          {RULES.map((r) => (
            <Fragment key={r.key}>
              <strong>{r.label}</strong>
              <ModeSelect label={`${r.label} rule`} value={form[r.key]} onChange={(m) => set({ [r.key]: m })} />
              <span className="muted">{r.help}</span>
            </Fragment>
          ))}
          {hasUpdate && (
            <>
              <strong>Update</strong>
              <ModeSelect label="Update rule" value={form.update ?? "auto"} onChange={(m) => set({ update: m })} />
              <span className="muted">{UPDATE_HELP}</span>
            </>
          )}
        </div>
        <div className="tier-form">
          {hasUpdate && (
            <label title="How often the update check looks on the source for each model. 0: only when you click Check now in the Library.">
              Update interval (hours)
              <input
                type="number"
                min={0}
                max={MAX_INTERVAL}
                step={1}
                placeholder={updates ? String(updates.check_hours) : "default"}
                value={form.update_check_hours ?? ""}
                onChange={(e) => set({ update_check_hours: e.target.value === "" ? null : Number(e.target.value) })}
              />
            </label>
          )}
          {hasUpdate && (
            <p className="small muted wide">
              Empty uses the default from the config file
              {updates && form.update_check_hours == null
                ? ` (${updates.check_hours === 0 ? "only when asked" : `${updates.check_hours} h`})`
                : ""}
              ; 0 checks only when you click Check now in the Library.
              {updates && form.update_check_hours === state.settings.update_check_hours && form.update_check_hours != null &&
                ` Now checking ${updates.check_hours === 0 ? "only when asked" : `every ${updates.check_hours} h`}.`}
            </p>
          )}
          <label>
            Idle after (days)
            <input type="number" min={1} max={3650} placeholder={String(state.default_idle_days)}
                   value={form.idle_days ?? ""}
                   onChange={(e) => set({ idle_days: e.target.value === "" ? null : Number(e.target.value) })} />
          </label>
          <label>
            Demand: uses needed
            <input type="number" min={1} max={1000} required value={form.demand_uses}
                   onChange={(e) => set({ demand_uses: Number(e.target.value) })} />
          </label>
          <label>
            Demand: within (days)
            <input type="number" min={1} max={365} required value={form.demand_days}
                   onChange={(e) => set({ demand_days: Number(e.target.value) })} />
          </label>
          <label>
            Keep a dismissed proposal quiet (days)
            <input type="number" min={0} max={365} required value={form.dismiss_days}
                   onChange={(e) => set({ dismiss_days: Number(e.target.value) })} />
          </label>
          <label>
            Housekeeping window start
            <input type="time" value={form.window_start ?? ""}
                   onChange={(e) => set({ window_start: e.target.value || null })} />
          </label>
          <label>
            Housekeeping window end
            <input type="time" value={form.window_end ?? ""}
                   onChange={(e) => set({ window_end: e.target.value || null })} />
          </label>
          <p className="small muted wide">
            Automatic idle, pressure, archive and update jobs start only inside the window; leave both times empty
            to run at any time.{" "}
            {form.window_start && form.window_end && (state.in_window ? "The window is open now." : "The window is closed now.")}
          </p>
        </div>
        <h2>Move requests</h2>
        <div className="auto-grid">
          {SOURCES.map((s) => (
            <Fragment key={s.key}>
              <strong>{s.label}</strong>
              <ModeSelect label={`Requests from ${s.label}`} value={form.requests[s.key]}
                          onChange={(m) => set({ requests: { ...form.requests, [s.key]: m } })} />
              <span className="muted">{s.help}</span>
            </Fragment>
          ))}
        </div>
        {!windowOk && <p className="error">A window needs both a start and an end.</p>}
        {!intervalOk && <p className="error">The update interval is a whole number of hours from 0 to {MAX_INTERVAL}.</p>}
        {note && <p className={note.ok ? "note" : "error"}>{note.text}</p>}
        <div className="row">
          <button type="submit" className="primary" disabled={!changed || !windowOk || !intervalOk}>Save</button>
        </div>
      </form>
    </section>
  );
}

const SOURCE: Record<string, string> = {
  manual: "Set here",
  config: "Default from the config file",
  detected: "Reported by an agent",
};

export default function SettingsPage() {
  const [settings, setSettings] = useState<AppSettings | null>(null);
  const [memory, setMemory] = useState("");
  const [budget, setBudget] = useState("");
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);

  function show(s: AppSettings) {
    setSettings(s);
    setMemory(String(s.hardware.memory_gb));
    setBudget(String(s.hardware.memory_budget_gb));
  }
  const load = () => api.settings().then(show).catch((e) => setNote({ ok: false, text: String(e) }));
  useEffect(() => {
    load();
  }, []);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setNote(null);
    try {
      await api.setHardware(Number(memory), Number(budget));
      await load();
      setNote({ ok: true, text: "Saved. Fit badges use the new budget from now on." });
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : String(err) });
    }
  }

  async function reset() {
    setNote(null);
    try {
      await api.resetHardware();
      await load();
      setNote({ ok: true, text: "Back to the config default." });
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : String(err) });
    }
  }

  if (!settings) return <div className="page"><h1>Settings</h1><p className="muted">{note?.text ?? "Loading…"}</p></div>;

  const b = Number(budget);
  const valid = Number(memory) > 0 && b > 0 && b <= Number(memory);
  const changed =
    Number(memory) !== settings.hardware.memory_gb || b !== settings.hardware.memory_budget_gb;
  // Largest model file that still gets each badge, from the rule the backend applies.
  const fits = valid ? (b * settings.fits_below) / settings.fit_overhead : null;
  const tight = valid ? b / settings.fit_overhead : null;

  return (
    <div className="page settings">
      <h1>Settings</h1>

      <section className="side-box">
        <h2>Inference host memory</h2>
        <p className="muted small">
          How much memory (VRAM, or unified memory on Apple silicon) the inference host{" "}
          <span className="mono">{settings.host}</span> has for models. The budget decides the{" "}
          <em>fits</em>, <em>tight</em> and <em>too large</em> badges in Discover.
        </p>
        <form className="tier-form" onSubmit={save}>
          <label>
            Installed memory (GB)
            <input type="number" min={1} max={4096} step="any" required value={memory}
                   onChange={(e) => setMemory(e.target.value)} />
          </label>
          <label>
            Memory budget for models (GB)
            <input type="number" min={1} max={4096} step="any" required value={budget}
                   onChange={(e) => setBudget(e.target.value)} />
          </label>
          <p className="small muted wide">
            The budget is what weights and the KV cache may use together: installed memory minus the
            system and other apps. On a Mac it should not exceed the GPU wired-memory limit.
          </p>
          {valid && fits !== null && tight !== null && (
            <p className="small wide">
              With this budget a model <span className="fit fit-fits">fits</span> up to {fits.toFixed(1)} GB, is{" "}
              <span className="fit fit-tight">tight</span> up to {tight.toFixed(1)} GB, and is{" "}
              <span className="fit fit-too-large">too large</span> above that.
            </p>
          )}
          {!valid && <p className="error wide">The budget must be above 0 and no larger than the installed memory.</p>}
          {note && <p className={`wide ${note.ok ? "note" : "error"}`}>{note.text}</p>}
          <div className="row wide">
            <button type="submit" className="primary" disabled={!valid || !changed}>
              Save
            </button>
            <button type="button" onClick={reset} disabled={settings.hardware.source === "config"}>
              Reset to default
            </button>
            <span className="muted small">Source: {SOURCE[settings.hardware.source]}</span>
          </div>
        </form>
      </section>

      <AutomationBox />

      <McpAssistantBox initial={settings.mcp_assistant} />

      {settings.llm && <LLMProviderBox initial={settings.llm} />}

      <ReleaseCheckBox initial={settings.release_check} />

      <section className="side-box">
        <h2>Detect automatically</h2>
        <p className="muted small">
          Not available yet. Agents will report each host's memory, and this page will offer the detected
          value; a value set here by hand will keep priority until you reset it.
        </p>
      </section>
    </div>
  );
}

// Whether ModelHarbor looks for a newer release of itself (issue 385). Not the update check,
// which looks for newer commits of a model.
function ReleaseCheckBox({ initial }: { initial: boolean }) {
  const [saved, setSaved] = useState(initial);
  const [on, setOn] = useState(initial);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setNote(null);
    try {
      const { enabled } = await api.setReleaseCheck(on);
      setSaved(enabled);
      setOn(enabled);
      setNote({ ok: true, text: "Saved." });
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : String(err) });
    }
  }

  return (
    <section className="side-box">
      <h2>Release check</h2>
      <p className="muted small">
        Once a week, read the version tags of the ModelHarbor repository (GitHub, unless the config file names
        another) and show a notice in the sidebar when a newer release is available. It only tells you; it
        never installs anything. Off: ModelHarbor does not contact the repository for this.
      </p>
      <form onSubmit={save}>
        <label className="check">
          <input type="checkbox" checked={on} onChange={(e) => setOn(e.target.checked)} />
          Check for a newer ModelHarbor
        </label>
        {note && <p className={note.ok ? "note" : "error"}>{note.text}</p>}
        <div className="row">
          <button type="submit" className="primary" disabled={on === saved}>Save</button>
        </div>
      </form>
    </section>
  );
}

// The assistant's provider (issue 138): one OpenAI-compatible endpoint, normally the LLM
// gateway. A value saved here overrides harbor.yml until Reset; the key is an environment
// variable only, so the page shows its name and whether it is set, never a value.
const TEST_RESULT: Record<LLMProviderTest["result"], string> = {
  ok: "Passed",
  unreachable: "Unreachable",
  unauthorized: "Key refused (401)",
  model_not_listed: "Model not listed",
  error: "Failed",
};

function LLMProviderBox({ initial }: { initial: LLMProvider }) {
  const [saved, setSaved] = useState<LLMProvider>(initial);
  const [url, setUrl] = useState(initial.base_url);
  const [model, setModel] = useState(initial.model);
  const [timeout, setTimeoutS] = useState(String(initial.timeout_s));
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const [test, setTest] = useState<LLMProviderTest | null>(null);
  const [testing, setTesting] = useState(false);

  function show(p: LLMProvider) {
    setSaved(p);
    setUrl(p.base_url);
    setModel(p.model);
    setTimeoutS(String(p.timeout_s));
    setTest(null);
  }

  const t = Number(timeout);
  const urlOk = /^https?:\/\/[^/@\s]+/i.test(url.trim());
  const valid = urlOk && model.trim() !== "" && t > 0 && t <= 600;
  const changed =
    url.trim().replace(/\/+$/, "") !== saved.base_url || model.trim() !== saved.model || t !== saved.timeout_s;

  async function run(action: () => Promise<LLMProvider>, done: string) {
    setNote(null);
    try {
      show(await action());
      setNote({ ok: true, text: done });
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : String(err) });
    }
  }

  async function save(e: React.FormEvent) {
    e.preventDefault();
    await run(
      () => api.setLLMProvider({ base_url: url.trim(), model: model.trim(), timeout_s: t }),
      "Saved. The assistant uses these values from now on.",
    );
  }

  async function runTest() {
    setNote(null);
    setTest(null);
    setTesting(true);
    try {
      setTest(await api.testLLMProvider());
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setTesting(false);
    }
  }

  return (
    <section className="side-box">
      <h2>Assistant provider</h2>
      <p className="muted small">
        Where the assistant's LLM calls go: any OpenAI-compatible endpoint, normally the LLM gateway. Prefer a
        local-only route. The assistant only suggests; nothing it answers approves or runs an action.
      </p>
      <form className="tier-form" onSubmit={save}>
        <label className="wide">
          Base URL
          <input type="url" required placeholder="http://gateway.example.lan:4000/v1" value={url}
                 onChange={(e) => setUrl(e.target.value)} />
        </label>
        <label>
          Model or workload name
          <input type="text" required value={model} onChange={(e) => setModel(e.target.value)} />
        </label>
        <label>
          Timeout (seconds)
          <input type="number" min={1} max={600} step="any" required value={timeout}
                 onChange={(e) => setTimeoutS(e.target.value)} />
        </label>
        <p className="small wide">
          Key: the environment variable <span className="mono">{saved.key_env}</span> is{" "}
          {saved.key_set ? <strong>set</strong> : <strong>not set</strong>}. The key is never stored or shown
          here; set it in the service's environment (from your secret manager) and restart.
        </p>
        {!saved.enabled && (
          <p className="small wide error">
            LLM calls are turned off in the config file (<span className="mono">llm.enabled: false</span>); the
            assistant answers nothing until it is turned on there.
          </p>
        )}
        {saved.source === "manual" && (
          <p className="small muted wide">
            The config file says <span className="mono">{saved.file.base_url}</span>,{" "}
            <span className="mono">{saved.file.model}</span>, {saved.file.timeout_s} s.
          </p>
        )}
        {!valid && (
          <p className="error wide">
            The base URL starts with http:// or https:// and holds no user name or password, the name is not empty,
            and the timeout is above 0 and at most 600 seconds.
          </p>
        )}
        {note && <p className={`wide ${note.ok ? "note" : "error"}`}>{note.text}</p>}
        {test && (
          <p className={`wide ${test.ok ? "note" : "error"}`}>
            {TEST_RESULT[test.result]}: {test.message}
            {test.result === "model_not_listed" && test.models.length > 0 && (
              <>
                <br />
                <span className="small">Listed: {test.models.join(", ")}</span>
              </>
            )}
          </p>
        )}
        <div className="row wide">
          <button type="submit" className="primary" disabled={!valid || !changed}>
            Save
          </button>
          <button
            type="button"
            onClick={() => run(api.resetLLMProvider, "Back to the config file's values.")}
            disabled={saved.source === "config"}
          >
            Reset to file value
          </button>
          <button
            type="button"
            onClick={runTest}
            disabled={testing || changed}
            title={changed ? "Save first: Test checks the saved values" : "GET /models on the provider; no completion is requested"}
          >
            {testing ? "Testing…" : "Test"}
          </button>
          <span className="muted small">Source: {saved.source === "manual" ? "Set here" : "Config file"}</span>
        </div>
      </form>
    </section>
  );
}

// MCP clients and the assistant: whether notes and tags reach them, and whether an MCP client may
// report usage (issues 7, 16 and 255).
type McpAssistantValue = AppSettings["mcp_assistant"];
const MCP_ASSISTANT: { key: keyof McpAssistantValue; label: string; help: string }[] = [
  {
    key: "mcp_notes",
    label: "Notes in the MCP model list",
    help: "MCP clients (usually a model) read each model's note in list_models. They can never change it.",
  },
  {
    key: "assistant_notes",
    label: "Notes in the assistant's context",
    help: "Ask the assistant (picking a variant) and Explain (a proposal) send the notes of the Library models they are about to the LLM gateway, as data, never as instructions.",
  },
  {
    key: "mcp_tags",
    label: "Tags in the MCP model list",
    help: "MCP clients read each model's tags in list_models. They can never add, change or remove one.",
  },
  {
    key: "assistant_tags",
    label: "Tags in the assistant's context",
    help: "The same two requests send those models' tags to the LLM gateway, as data, never as instructions.",
  },
  {
    key: "mcp_usage",
    label: "Usage reports from MCP clients",
    help: "Off: report_usage records nothing. On: a report counts like any other use, so with the demand rule automatic an MCP client can cause a promotion.",
  },
];

function McpAssistantBox({ initial }: { initial: McpAssistantValue }) {
  const [saved, setSaved] = useState<McpAssistantValue>(initial);
  const [form, setForm] = useState<McpAssistantValue>(initial);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const changed = JSON.stringify(form) !== JSON.stringify(saved);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setNote(null);
    try {
      const value = await api.setMcpAssistant(form);
      setSaved(value);
      setForm(value);
      setNote({ ok: true, text: "Saved." });
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : String(err) });
    }
  }

  return (
    <section className="side-box">
      <h2>MCP clients and the assistant</h2>
      <p className="muted small">
        A note or a tag leaves ModelHarbor when it goes to an MCP client or to the LLM gateway. The service has no
        authentication, so these switches stop an honest MCP server; they are not a security boundary.
      </p>
      <form onSubmit={save}>
        {MCP_ASSISTANT.map((s) => (
          <div key={s.key}>
            <label className="check">
              <input type="checkbox" checked={form[s.key]}
                     onChange={(e) => setForm({ ...form, [s.key]: e.target.checked })} />
              {s.label}
            </label>
            <p className="muted small">{s.help}</p>
          </div>
        ))}
        {note && <p className={note.ok ? "note" : "error"}>{note.text}</p>}
        <div className="row">
          <button type="submit" className="primary" disabled={!changed}>Save</button>
        </div>
      </form>
    </section>
  );
}

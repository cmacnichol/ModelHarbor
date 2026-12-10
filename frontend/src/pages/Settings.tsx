// Settings: values the user changes at run time. Today: the inference host's memory, which
// decides the fit badge on every model page.
import { useEffect, useState } from "react";
import { api, type AppSettings } from "../api";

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

  if (!settings) return <div className="page muted">{note?.text ?? "Loading…"}</div>;

  const b = Number(budget);
  const valid = Number(memory) > 0 && b > 0 && b <= Number(memory);
  const changed =
    Number(memory) !== settings.hardware.memory_gb || b !== settings.hardware.memory_budget_gb;
  // Largest model file that still gets each badge, from the rule the backend applies.
  const fits = valid ? (b * settings.fits_below) / settings.fit_overhead : null;
  const tight = valid ? b / settings.fit_overhead : null;

  return (
    <div className="page settings">
      <h2>Settings</h2>

      <section className="side-box">
        <h3>Inference host memory</h3>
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

      <section className="side-box">
        <h3>Detect automatically</h3>
        <p className="muted small">
          Not available yet. Agents will report each host's memory, and this page will offer the detected
          value; a value set here by hand will keep priority until you reset it.
        </p>
      </section>
    </div>
  );
}

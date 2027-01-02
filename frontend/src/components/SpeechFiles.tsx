// The codec and the voice file a speech model is served with (docs/model-browser.md, "Codecs
// and voice files"). The service holds the rules and says what linking would take away.
import { useEffect, useState } from "react";
import { api, type Artifact, type SpeechFile } from "../api";
import { draftText } from "../draftText";
import { shownSpeechFiles } from "../speechFiles";

const NAMES = { codec: "codec", voice: "voice file" };

export default function SpeechFiles({ artifact: a, onChanged }: { artifact: Artifact; onChanged: () => void }) {
  const [files, setFiles] = useState<SpeechFile[]>([]);
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [said, setSaid] = useState<string | null>(null);
  const [tries, setTries] = useState(0);
  const open = a.format === "gguf" && a.role !== "draft" && !a.superseded && a.removed === null;
  const linked = a.dependencies.join("\n"); // read again when the links change

  useEffect(() => {
    let current = true;
    setFiles([]);
    if (open) {
      api.speechFiles(a.id).then(
        (f) => current && setFiles(f),
        (e) => current && setError(e instanceof Error ? e.message : String(e)),
      );
    }
    return () => { current = false; };
  }, [a.id, open, linked, tries]);

  async function change(request: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await request();
      setChosen({});
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setTries((n) => n + 1); // a warning may be new since these were read
    }
    setBusy(false);
  }

  async function getCodec() {
    setSaid(null);
    await change(async () => setSaid(draftText(await api.getCodec(a.id), "codec")));
  }

  const shown = open ? shownSpeechFiles(a, files) : [];
  if (shown.length === 0 && error === null && said === null && !a.needs) return null;
  return (
    <>
      <h3>Codec and voice</h3>
      {a.needs === "codec" && (
        <div className="row">
          <button disabled={busy} onClick={getCodec}>Get codec</button>
          <span className="small muted">This speech model needs a codec and none is linked. It is downloaded if the library does not have it.</span>
        </div>
      )}
      {a.needs === "more" && (
        <p className="small muted">May need more files: ModelHarbor does not know whether this speech model is complete. See its model card.</p>
      )}
      {said && <p className="small muted">{said}</p>}
      {shown.map((f) => {
        const name = NAMES[f.kind];
        const pick = chosen[f.kind] ?? "";
        const groups = [
          { label: f.kind === "codec" ? "Codecs" : "Voice files", of: f.candidates.filter((c) => c.named) },
          { label: "Other models", of: f.candidates.filter((c) => !c.named) },
        ].filter((g) => g.of.length > 0);
        return f.linked ? (
          <p key={f.kind} className="small">
            Served with the {name} <span className="mono">{f.linked.label}</span>{" "}
            <button className="link small" disabled={busy} aria-label={`Unlink ${f.linked.label}`}
              onClick={() => change(() => api.unlinkSpeechFile(a.id, f.linked!.id))}>Unlink</button>
          </p>
        ) : (
          <div key={f.kind}>
            <div className="row">
              <select value={pick} disabled={busy} aria-label={`${name} to link to ${a.label}`}
                onChange={(e) => setChosen({ ...chosen, [f.kind]: e.target.value })}>
                <option value="">Choose a {name}…</option>
                {groups.map((g) => (
                  <optgroup key={g.label} label={g.label}>
                    {g.of.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
                  </optgroup>
                ))}
              </select>
              <button disabled={busy || pick === ""}
                onClick={() => change(() => api.linkSpeechFile(a.id, f.kind, Number(pick), f.warning !== null))}>
                {f.warning === null ? `Link ${name}` : `Link ${name} anyway`}
              </button>
              <span className="small muted">It follows this model's tier and is no longer a model of its own.</span>
            </div>
            {f.warning && <p className="small warn-text">Before you link: {f.warning}.</p>}
          </div>
        );
      })}
      {error && <p className="small error-text" role="alert">{error}</p>}
    </>
  );
}

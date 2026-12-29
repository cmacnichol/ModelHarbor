// A model already in the library can get its Splash draft (docs/model-browser.md, "Splash
// drafts"). The click approves that download; the service says whether Splash has one.
import { useState } from "react";
import { api, type Artifact } from "../api";
import { draftText } from "../draftText";

export default function SplashDraft({ artifact: a, onDone }: { artifact: Artifact; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  async function get() {
    setBusy(true);
    setMessage(null);
    try {
      setMessage(draftText(await api.getDraft(a.id)));
      onDone();
    } catch (e) {
      setMessage(e instanceof Error ? e.message : String(e));
    }
    setBusy(false);
  }

  return (
    <div className="row">
      <button disabled={busy} onClick={get}>
        {busy ? "Checking…" : "Get Splash draft"}
      </button>
      {message && <span className="small muted">{message}</span>}
    </div>
  );
}

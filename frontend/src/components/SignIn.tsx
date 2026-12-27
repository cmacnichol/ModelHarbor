import { useEffect, useState } from "react";
import { api, loginHref, SIGNED_OUT, type Session } from "../api";

/** Who is signed in, at the end of the navigation. Nothing where the service signs nobody in. */
export default function SignIn() {
  const [session, setSession] = useState<Session | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = () => {
    api.session().then(setSession).catch(() => undefined); // no answer: the last one stays
  };
  useEffect(() => {
    load();
    // A session ends on the server; the first refused change says so.
    window.addEventListener(SIGNED_OUT, load);
    return () => window.removeEventListener(SIGNED_OUT, load);
  }, []);

  if (!session?.available) return null;
  if (session.name === null)
    return (
      <div className="session" role="group" aria-label="Sign-in">
        <span className="muted">Signed out: you can look, not change</span>
        <button onClick={() => location.assign(loginHref(location.hash))}>Sign in</button>
      </div>
    );
  async function signOut() {
    setError(null);
    try {
      await api.logout();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    load();
  }
  return (
    <div className="session" role="group" aria-label="Sign-in">
      <span className="muted">{session.name}</span>
      <button onClick={signOut}>Sign out</button>
      {error && <span className="error">{error}</span>}
    </div>
  );
}

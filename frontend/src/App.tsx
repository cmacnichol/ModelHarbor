import { useEffect, useState } from "react";
import { api } from "./api";
import AgentsPage from "./pages/Agents";
import Discover from "./pages/Discover";
import EnginesPage from "./pages/Engines";
import Library from "./pages/Library";
import SettingsPage from "./pages/Settings";
import Tiers from "./pages/Tiers";

type Page = "discover" | "library" | "tiers" | "agents" | "engines" | "settings";
const PAGES: { id: Page; label: string; icon: string }[] = [
  { id: "discover", label: "Discover", icon: "⌕" },
  { id: "library", label: "Library", icon: "▤" },
  { id: "tiers", label: "Tiers", icon: "⇅" },
  { id: "agents", label: "Agents", icon: "⛭" },
  { id: "engines", label: "Engines", icon: "▶" },
  { id: "settings", label: "Settings", icon: "⚙" },
];

function parse(hash: string): { page: Page; repo: string | null } {
  // A page may keep its own state after a "?" (the Library's filters): the route is what precedes it.
  const h = decodeURIComponent(hash.replace(/^#/, "").split("?")[0]);
  if (h.startsWith("model/") && h.split("/").length === 3) return { page: "discover", repo: h.slice(6) };
  return { page: PAGES.some((p) => p.id === h) ? (h as Page) : "discover", repo: null };
}

export default function App() {
  // The URL hash is the route: #discover, #library, #tiers, or #model/<owner>/<repo>.
  const [route, setRoute] = useState(() => parse(location.hash));
  useEffect(() => {
    const onHash = () => setRoute(parse(location.hash));
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  const page = route.page;
  const setPage = (p: Page) => (location.hash = p);
  const openModel = (repo: string | null) => (location.hash = repo ? `model/${repo}` : "discover");

  // The Agents link warns while a configured, non-revoked agent is not active.
  const [inactive, setInactive] = useState(0);
  useEffect(() => {
    const check = () => api.health().then((h) => setInactive(h.agents.inactive)).catch(() => undefined);
    check();
    const timer = setInterval(check, 30_000);
    return () => clearInterval(timer);
  }, []);

  return (
    <div className="app">
      <nav className="sidebar">
        <div className="brand">ModelHarbor</div>
        {PAGES.map((p) => (
          <button key={p.id} className={page === p.id ? "on" : ""} onClick={() => setPage(p.id)}>
            <span className="icon">{p.icon}</span>
            {p.label}
            {p.id === "agents" && inactive > 0 && (
              <span className="nav-warn" title={`${inactive} agent${inactive === 1 ? "" : "s"} not active`}
                    aria-label={`${inactive} inactive`}>
                ●
              </span>
            )}
          </button>
        ))}
      </nav>
      <main>
        {/* Discover stays mounted so its search survives a visit to another page. */}
        <div hidden={page !== "discover"} className="route">
          <Discover repo={route.repo} onOpen={openModel} />
        </div>
        {page === "library" && <Library />}
        {page === "tiers" && <Tiers />}
        {page === "agents" && <AgentsPage />}
        {page === "engines" && <EnginesPage />}
        {page === "settings" && <SettingsPage />}
      </main>
    </div>
  );
}

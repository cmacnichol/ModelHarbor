import { useEffect, useState } from "react";
import { api, type Health, type Tier } from "./api";
import About from "./components/About";
import { noModelAt, parseModelAt, type ModelAt } from "./modelLink";
import AgentsPage from "./pages/Agents";
import SignIn from "./components/SignIn";
import Discover from "./pages/Discover";
import EnginesPage from "./pages/Engines";
import Library from "./pages/Library";
import Transfers from "./pages/Transfers";
import { useTransfers } from "./useTransfers";
import SettingsPage from "./pages/Settings";
import Tiers from "./pages/Tiers";
import { driveWarnings, tierWarnings } from "./tierWarnings";

type Page = "discover" | "library" | "transfers" | "tiers" | "agents" | "engines" | "settings";
const PAGES: { id: Page; label: string; icon: string }[] = [
  { id: "discover", label: "Discover", icon: "⌕" },
  { id: "library", label: "Library", icon: "▤" },
  { id: "transfers", label: "Transfers", icon: "⇄" },
  { id: "tiers", label: "Tiers", icon: "⇅" },
  { id: "agents", label: "Agents", icon: "⛭" },
  { id: "engines", label: "Engines", icon: "▶" },
  { id: "settings", label: "Settings", icon: "⚙" },
];

function parse(hash: string): { page: Page; repo: string | null; at: ModelAt } {
  // A page may keep its own state after a "?" (the Library's filters, the model page's commit and
  // variant): the route is what precedes it.
  const [path, query = ""] = hash.replace(/^#/, "").split("?");
  const h = decodeURIComponent(path);
  if (h.startsWith("model/") && h.split("/").length === 3)
    return { page: "discover", repo: h.slice(6), at: parseModelAt(query) };
  return { page: PAGES.some((p) => p.id === h) ? (h as Page) : "discover", repo: null, at: noModelAt() };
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
  const title = route.repo ?? PAGES.find((p) => p.id === page)?.label;
  useEffect(() => {
    document.title = `${title} · ModelHarbor`;
  }, [title]);
  const [libraryHref, setLibraryHref] = useState("#library");
  const feed = useTransfers(page === "library" || page === "transfers");
  const setPage = (p: Page) => (location.hash = p === "library" ? libraryHref : p);
  const openModel = (repo: string | null) => (location.hash = repo ? `model/${repo}` : "discover");

  // The Agents link warns while a configured, non-revoked agent is not active.
  // The same answer says what the foot of the navigation shows.
  const [health, setHealth] = useState<Health | null>(null);
  const inactive = health?.agents.inactive ?? 0;
  useEffect(() => {
    const check = () => api.health().then(setHealth).catch(() => undefined);
    check();
    const timer = setInterval(check, 30_000);
    return () => clearInterval(timer);
  }, []);

  // The Tiers link warns while a tier has a warning. The Tiers page reads the tiers itself and
  // hands them on, so the link and the page never differ there.
  const [tiers, setTiers] = useState<Tier[]>([]);
  const onTiersPage = page === "tiers";
  useEffect(() => {
    if (onTiersPage) return;
    let stopped = false;
    let timer: number;
    async function poll() {
      const list = await api.tiers().catch(() => null); // no answer: the last one stays
      if (stopped) return;
      if (list) setTiers(list);
      timer = window.setTimeout(poll, 30_000);
    }
    void poll();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [onTiersPage]);
  const warnings = tierWarnings(tiers);
  // The Tiers page shows these under each tier itself.
  const fullDrives = onTiersPage ? [] : driveWarnings(tiers);

  return (
    <div className="app">
      <nav className="sidebar">
        <div className="brand"><img src="/favicon.svg" alt="" width={20} height={20} />ModelHarbor</div>
        {PAGES.map((p) => (
          <button key={p.id} className={page === p.id ? "on" : ""} onClick={() => setPage(p.id)}
                  aria-current={page === p.id ? "page" : undefined}
                  title={p.id === "tiers" ? warnings?.text : undefined}>
            <span className="icon">{p.icon}</span>
            {p.label}
            {p.id === "transfers" && feed.approvals.count > 0 && (
              <span className="approval-count" title="Needs approval" aria-label={`${feed.approvals.count} need approval`}>
                {feed.approvals.count}
              </span>
            )}
            {p.id === "agents" && inactive > 0 && (
              <span className="nav-warn" title={`${inactive} agent${inactive === 1 ? "" : "s"} not active`}
                    aria-label={`${inactive} inactive`}>
                ●
              </span>
            )}
            {p.id === "tiers" && warnings && (
              <span className="nav-warn tier-warn" role="img" aria-label={warnings.label}>⚠</span>
            )}
          </button>
        ))}
        {health && <About health={health} />}
        <SignIn />
      </nav>
      <main>
        {fullDrives.length > 0 && (
          <section className="drive-banner warn-text small" aria-label="Full drive warning">
            <span aria-hidden="true">⚠</span>
            <div>
              {fullDrives.map((line) => <div key={line}>{line}</div>)}
            </div>
            <a href="#tiers">Open Tiers →</a>
          </section>
        )}
        <div className="content">
          {/* Discover stays mounted so its search survives a visit to another page. */}
          <div hidden={page !== "discover"} className="route">
            <Discover repo={route.repo} at={route.at} onOpen={openModel} />
          </div>
          {(page === "library" || page === "transfers") && (
            <div hidden={page !== "library"} className="route">
              <Library visible={page === "library"} feed={feed} onAddress={setLibraryHref} />
            </div>
          )}
          {page === "transfers" && <Transfers feed={feed} libraryHref={libraryHref} />}
          {page === "tiers" && <Tiers onTiers={setTiers} />}
          {page === "agents" && <AgentsPage />}
          {page === "engines" && <EnginesPage />}
          {page === "settings" && <SettingsPage />}
        </div>
      </main>
    </div>
  );
}

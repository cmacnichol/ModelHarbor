import { useEffect, useState } from "react";
import Discover from "./pages/Discover";
import Library from "./pages/Library";
import Tiers from "./pages/Tiers";

type Page = "discover" | "library" | "tiers";
const PAGES: { id: Page; label: string; icon: string }[] = [
  { id: "discover", label: "Discover", icon: "⌕" },
  { id: "library", label: "Library", icon: "▤" },
  { id: "tiers", label: "Tiers", icon: "⇅" },
];

export default function App() {
  const [page, setPage] = useState<Page>(() => (location.hash.slice(1) as Page) || "discover");
  useEffect(() => {
    location.hash = page;
  }, [page]);

  return (
    <div className="app">
      <nav className="sidebar">
        <div className="brand">ModelHarbor</div>
        {PAGES.map((p) => (
          <button key={p.id} className={page === p.id ? "on" : ""} onClick={() => setPage(p.id)}>
            <span className="icon">{p.icon}</span>
            {p.label}
          </button>
        ))}
      </nav>
      <main>
        {page === "discover" && <Discover />}
        {page === "library" && <Library />}
        {page === "tiers" && <Tiers />}
      </main>
    </div>
  );
}

// The latest results of ModelKnots for the repositories on a model's page. Read-only: tests are
// started there, and nothing is shown when harbor.yml names no ModelKnots.
import { useEffect, useState } from "react";
import { api, since, type Artifact, type Measured } from "../api";
import { basis, facts, olderCommit, title } from "../measured";

export default function MeasuredSpeed({ repos, library }: { repos: string[]; library: Artifact[] }) {
  const [measured, setMeasured] = useState<Measured | null>(null);
  const asked = repos.join("\n");
  useEffect(() => {
    let current = true;
    setMeasured(null);
    api
      .results(asked.split("\n"))
      .then((m) => current && setMeasured(m))
      .catch((e) => current && setMeasured({ url: "", problem: e instanceof Error ? e.message : String(e), results: [] }));
    return () => {
      current = false;
    };
  }, [asked]);

  if (measured === null || measured.url === null) return null;
  return (
    <section className="side-box measured">
      <div className="row section-head">
        <h4>Measured speed</h4>
        {measured.url && (
          <a className="small" href={measured.url} target="_blank" rel="noreferrer">
            ModelKnots ↗
          </a>
        )}
      </div>
      {measured.problem && <p className="small warn-text">{measured.problem}.</p>}
      {!measured.problem && measured.results.length === 0 && <p className="muted small">Not measured yet.</p>}
      {measured.results.map((r) => {
        const older = olderCommit(r, library);
        return (
          <div key={`${r.url} ${r.series_url}`} className="lib-entry">
            <div className="mono">
              {title(r)}
              {r.samples !== "valid" && (
                <span className="badge warn" title="ModelKnots could not confirm that nothing disturbed this test">
                  {r.samples ?? "no samples"}
                </span>
              )}
            </div>
            <dl className="facts small">
              {facts(r).map(([name, value]) => (
                <div key={name}>
                  <dt>{name}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
            <div className="small muted">{basis(r)}</div>
            {older && <div className="small warn-text">Of commit {older}, not the one in your library.</div>}
            <div className="small">
              <a href={r.url} target="_blank" rel="noreferrer" title={new Date(r.started).toLocaleString()}>
                Tested {since(r.started)} ↗
              </a>{" "}
              ·{" "}
              <a href={r.series_url} target="_blank" rel="noreferrer">
                Over time ↗
              </a>
            </div>
          </div>
        );
      })}
    </section>
  );
}

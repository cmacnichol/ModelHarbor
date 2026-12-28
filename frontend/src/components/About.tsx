import type { Health } from "../api";

/** The repository, the version the service runs, and a newer release when the release check
 * (Settings, off by default) has found one. */
export default function About({ health }: { health: Health }) {
  const { repo_url, version, newer_release } = health;
  return (
    <div className="about" role="group" aria-label="About">
      <a href={repo_url} target="_blank" rel="noreferrer">Repository</a>
      <span className="muted" title="The version this service runs">{version}</span>
      {newer_release && (
        <a className="newer" href={newer_release.url} target="_blank" rel="noreferrer">
          {newer_release.version} is available
        </a>
      )}
    </div>
  );
}

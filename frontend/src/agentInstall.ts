// What the Agents page tells someone installing a host agent (issue 143): the install command
// for each OS. The agent.yml to start from comes from the service. Pure, so the text is unit-tested (`npm test`).
// The OS pages under deploy/agent/ own the full steps; this only gives the first line and links.
import type { AgentInstall } from "./api";

export type OsId = AgentInstall["systems"][number]["id"];

// The browser's platform, to open the matching OS first; null when it is none of the three.
export function guessOs(platform: string): OsId | null {
  const p = platform.toLowerCase();
  if (p.includes("mac")) return "macos";
  if (p.includes("win")) return "windows";
  if (p.includes("linux") || p.includes("x11")) return "linux";
  return null;
}

export function installCommand(os: OsId, info: Pick<AgentInstall, "uv_source">): string {
  const uv = `uv tool install "${info.uv_source}"`;
  if (os === "macos") return `sudo -u <service-user> -H /opt/homebrew/bin/${uv}`;
  if (os === "linux") return `sudo -u <service-user> -H ${uv}`;
  return uv; // Windows: from an elevated PowerShell, after the shared uv folders its README sets
}

// One line saying which version the links are for, and why.
export function refNote(info: Pick<AgentInstall, "version" | "ref" | "ref_is_tag">): string {
  return info.ref_is_tag
    ? `These links and the install command are for release ${info.ref}, the version this service runs (${info.version}).`
    : `This service runs version ${info.version}, but no release tag is configured (agents.release_tag in harbor.yml), so the links and the install command use the default branch (${info.ref}), which may be newer than this service.`;
}

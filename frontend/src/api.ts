// Typed wrappers over the ModelHarbor API (backend/src/modelharbor/api).

export type Format = "any" | "gguf" | "mlx" | "safetensors";
export type Sort = "best" | "downloads" | "likes" | "updated" | "trending";

export interface ModelSummary {
  repo: string;
  author: string | null;
  downloads: number | null;
  likes: number | null;
  last_modified: string | null;
  pipeline_tag: string | null;
  library: string | null;
  formats: string[];
  gated: boolean | string | null;
  tags: string[];
  family: string; // repo id without its quantization suffix
  members: string[]; // sibling repos folded into this entry, itself included
  quantizations: string[];
}

export interface FileInfo {
  path: string;
  size: number | null;
  sha256: string | null;
}

export interface Variant {
  id: string; // unique on a model page
  repo: string; // the repository this variant downloads from
  revision: string | null;
  key: string;
  format: string;
  quantization: string | null;
  total_bytes: number;
  fit: "fits" | "tight" | "too-large";
  files: FileInfo[];
  dependencies: FileInfo[];
  include: string[];
}

export interface ModelDetail {
  summary: ModelSummary;
  revision: string | null;
  license: string | null;
  base_model: string[];
  variants: Variant[];
  created_at: string | null;
  parameters: number | null;
  architecture: string | null;
  context_length: number | null;
  capabilities: string[];
  languages: string[];
  best_fit: string | null; // a variant id
  repos: string[];
}

export interface Hardware {
  memory_gb: number;
  memory_budget_gb: number;
  source: "manual" | "config" | "detected";
}

export interface LocalAgentSetting {
  enabled: boolean;
  host: string;
  also_hosts: string[];
}

export interface AppSettings {
  hardware: Hardware;
  local_agent: LocalAgentSetting;
  host: string;
  fit_overhead: number;
  fits_below: number;
}

export interface Artifact {
  alias: string;
  label: string;
  superseded: boolean;
  superseded_by: string | null;
  protected: boolean;
  repo: string;
  revision: string | null;
  format: string;
  quantization: string | null;
  role: string;
  total_bytes: number | null;
  id: number;
  storage_policy: string;
  assigned_tier: string | null; // null: automatic placement
  assigned_tier_id: number | null;
  personal_use: boolean;
  engines: string[];
  purpose: string[];
  copies: { tier: string; state: string; path: string }[];
  dependencies: string[];
  note: string | null; // the user's own text; read-only on a superseded artifact
}

export const NOTE_MAX = 4000;

export interface Job {
  id: number;
  op: "copy" | "remove" | "download" | "import";
  artifact: string;
  artifact_id: number;
  tier: string;
  source_tier: string | null;
  state: "proposed" | "queued" | "running" | "done" | "failed" | "cancelled";
  rule: string;
  reason: string;
  detail: string | null;
  bytes_total: number;
  bytes_done: number;
  attempts: number;
  has_agent: boolean;
}

export interface DownloadOptions {
  default_tier_id: number | null;
  alias: string; // suggested for a new registry entry
  tiers: {
    id: number;
    name: string;
    level: number;
    role: TierRole;
    host: string;
    free_bytes: number | null; // null: the tier has no budget
    has_agent: boolean;
  }[];
}

export interface DownloadRequest {
  repo: string;
  variant: string;
  revision: string | null;
  alias: string | null;
  tier_id: number | null;
  assignment: number | "automatic" | null;
  personal_use: boolean | null;
}

export interface Scan {
  id: number;
  tier: string;
  tier_id: number;
  state: string;
  detail: string | null;
  found: number;
}

export interface Candidate {
  confidence: "likely" | "repository" | "none";
  reason: string;
  repo: string | null;
  variant: string | null;
  revision: string | null;
  license: string | null; // as the source states it
  alias: string | null;
}

export interface FoundModel {
  id: number;
  tier: string;
  tier_id: number;
  path: string;
  display_path: string;
  key: string;
  layout: string;
  format: string;
  quantization: string | null;
  repo: string | null;
  revision: string | null;
  total_bytes: number;
  files: { path: string; size: number }[];
  state: "new" | "importing" | "imported" | "ignored";
  artifact_id: number | null;
  match: Candidate | null;
  candidates: Candidate[];
}

export interface ImportRequest {
  alias?: string | null;
  local?: boolean;
  name?: string | null;
  assignment?: number | "automatic" | null;
  protected?: boolean | null;
  personal_use?: boolean | null;
}

export type Mode = "off" | "propose" | "auto";
export type MoveSource = "ui" | "api" | "agent" | "mcp";

export interface Automation {
  demand: Mode;
  idle: Mode;
  pressure: Mode;
  protected: Mode;
  idle_days: number | null; // null: the config default
  demand_uses: number;
  demand_days: number;
  window_start: string | null; // "HH:MM"
  window_end: string | null;
  dismiss_days: number;
  requests: Record<MoveSource, Mode>;
}

export interface AutomationState {
  settings: Automation;
  default_idle_days: number;
  in_window: boolean;
}

export interface Move {
  id: number;
  artifact: string;
  artifact_id: number;
  tier: string;
  source: MoveSource;
  assign: boolean;
  remove_hotter: boolean;
  state: "pending" | "approved" | "done" | "cancelled";
  note: string | null;
  detail: string | null;
}

export interface Jobs {
  jobs: Job[];
  waiting: { op: string; artifact: string; tier: string; reason: string }[];
  warnings: string[];
  local_agent: string | null;
}

export interface Tier {
  id: number;
  name: string;
  level: number; // Tier 1 (hottest) .. Tier 10 (coldest)
  host: string;
  root: string;
  budget_gb: number | null;
  budget_bytes: number | null;
  high_water: number;
  low_water: number;
  used_bytes: number;
  copies: number;
  role: TierRole;
  has_agent: boolean; // an agent works on this tier's host
}

export type TierRole = "serving" | "ready" | "archive";
export const TIER_ROLES: TierRole[] = ["serving", "ready", "archive"];

export interface TierInput {
  name: string;
  level: number;
  role: TierRole;
  host: string;
  root: string;
  budget_gb: number | null;
  high_water: number;
  low_water: number;
}

export const TIER_LEVELS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];

export interface Proposal {
  trigger: { kind: string; aliases: string[]; op: string | null; tier: string | null };
  actions: { op: string; alias: string; tier: string; bytes: number; rule: string;
             reason: string; source_tier: string | null }[];
  blocked: { op: string; alias: string; tier: string; rule: string; reason: string }[];
  warnings: string[];
  usage_before: Record<string, number>;
  usage_after: Record<string, number>;
}

async function req<T>(path: string, init?: RequestInit, text = false): Promise<T> {
  const r = await fetch(path, {
    ...init,
    headers: init?.body ? { "Content-Type": "application/json" } : undefined,
  });
  if (!r.ok) {
    let detail: unknown = r.statusText;
    try {
      detail = (await r.json()).detail ?? detail;
    } catch {
      /* not JSON */
    }
    // FastAPI validation errors are a list of {loc, msg}.
    if (Array.isArray(detail)) detail = detail.map((d) => `${d.loc?.at(-1)}: ${d.msg}`).join("; ");
    throw new Error(String(detail));
  }
  if (r.status === 204) return undefined as T;
  return (text ? r.text() : r.json()) as Promise<T>;
}

const post = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });
const enc = (repo: string) => repo.split("/").map(encodeURIComponent).join("/");

export const api = {
  search: (q: string, format: Format, sort: Sort, limit = 40) =>
    req<ModelSummary[]>(
      `/api/sources/hf/models?${new URLSearchParams({ q, format, sort, limit: String(limit) })}`,
    ),
  detail: (repo: string) => req<ModelDetail>(`/api/sources/hf/models/${enc(repo)}`),
  card: (repo: string) => req<string>(`/api/sources/hf/card/${enc(repo)}`, undefined, true),
  registryEntry: (repo: string, variant: string) =>
    req<string>(
      `/api/sources/hf/registry-entry/${enc(repo)}?${new URLSearchParams({ variant })}`,
      undefined,
      true,
    ),
  lookup: (repos: string[]) =>
    req<Record<string, string[]>>(
      `/api/catalog/lookup?${new URLSearchParams({ repos: repos.join(",") })}`,
    ),
  artifacts: () => req<Artifact[]>("/api/catalog/artifacts"),
  importRegistry: () =>
    req<{ created: string[]; updated: string[]; unlocked: string[]; warnings: string[] }>(
      "/api/catalog/import/registry",
      { method: "POST" },
    ),
  settings: () => req<AppSettings>("/api/settings"),
  setHardware: (memory_gb: number, memory_budget_gb: number) =>
    req<Hardware>("/api/settings/hardware", {
      method: "PUT",
      body: JSON.stringify({ memory_gb, memory_budget_gb }),
    }),
  resetHardware: () => req<Hardware>("/api/settings/hardware", { method: "DELETE" }),
  setLocalAgent: (enabled: boolean) =>
    req<LocalAgentSetting>("/api/settings/local-agent", {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    }),
  byRepo: (repo: string) => req<Artifact[]>(`/api/catalog/by-repo/${enc(repo)}`),
  assignTier: (id: number, tierId: number | null) =>
    req<Artifact>(`/api/catalog/artifacts/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ assigned_tier_id: tierId }),
    }),
  setNote: (id: number, note: string | null) =>
    req<Artifact>(`/api/catalog/artifacts/${id}`, { method: "PATCH", body: JSON.stringify({ note }) }),
  jobs: () => req<Jobs>("/api/jobs?limit=30"),
  downloadOptions: (repo: string, quantization: string | null) =>
    req<DownloadOptions>(
      `/api/downloads/options?repo=${encodeURIComponent(repo)}` +
        (quantization ? `&quantization=${encodeURIComponent(quantization)}` : ""),
    ),
  startDownload: (body: DownloadRequest) =>
    req<{ artifact: Artifact; job: Job }>("/api/downloads", { method: "POST", body: JSON.stringify(body) }),
  approveJob: (id: number) => req<Job>(`/api/jobs/${id}/approve`, { method: "POST" }),
  automation: () => req<AutomationState>("/api/automation"),
  setAutomation: (body: Automation) =>
    req<AutomationState>("/api/automation", { method: "PUT", body: JSON.stringify(body) }),
  moves: () => req<Move[]>("/api/moves"),
  requestMove: (artifact: number, tier: number) =>
    req<Move>("/api/moves", { method: "POST", body: JSON.stringify({ artifact, tier, source: "ui" }) }),
  approveMove: (id: number) => req<Move>(`/api/moves/${id}/approve`, { method: "POST" }),
  cancelMove: (id: number) => req<Move>(`/api/moves/${id}/cancel`, { method: "POST" }),
  cancelJob: (id: number) => req<Job>(`/api/jobs/${id}/cancel`, { method: "POST" }),
  retryJob: (id: number) => req<Job>(`/api/jobs/${id}/retry`, { method: "POST" }),
  scans: () => req<Scan[]>("/api/scans"),
  scan: (tierId: number | null) =>
    req<Scan[]>("/api/scans", post(tierId === null ? { all: true } : { tier_id: tierId })),
  cancelScan: (id: number) => req<Scan>(`/api/scans/${id}/cancel`, { method: "POST" }),
  found: () => req<FoundModel[]>("/api/found"),
  matchFound: (id: number, body: { repo?: string | null; variant?: string | null; revision?: string | null }) =>
    req<FoundModel>(`/api/found/${id}/match`, post(body)),
  importFound: (id: number, body: ImportRequest) =>
    req<{ artifact: Artifact; job: Job; warning: string | null }>(`/api/found/${id}/import`, post(body)),
  importFoundMany: (ids: number[], choices: Pick<ImportRequest, "assignment" | "protected" | "personal_use"> = {}) =>
    req<{ id: number; ok: boolean; error: string | null; artifact: string | null }[]>(
      "/api/found/import",
      post({ ids, ...choices }),
    ),
  ignoreFound: (id: number) => req<FoundModel>(`/api/found/${id}/ignore`, { method: "POST" }),
  restoreFound: (id: number) => req<FoundModel>(`/api/found/${id}/restore`, { method: "POST" }),
  tiers: () => req<Tier[]>("/api/tiers"),
  addTier: (body: TierInput) => req<Tier>("/api/tiers", post(body)),
  updateTier: (id: number, body: Partial<TierInput> & { clear_budget?: boolean; swap?: boolean }) =>
    req<Tier>(`/api/tiers/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  removeTier: (id: number) => req<void>(`/api/tiers/${id}`, { method: "DELETE" }),
  evaluate: (body: { kind: string; aliases: string[]; op: string | null; tier: string | null }) =>
    req<Proposal>("/api/tiers/evaluate", post(body)),
  summarize: (repo: string) =>
    req<{ summary: string; strengths: string[]; cautions: string[]; use_cases: string[] }>(
      "/api/assistant/summarize",
      post({ repo }),
    ),
  recommend: (repo: string) =>
    req<{ variant: string | null; reason: string; valid: boolean }>(
      "/api/assistant/recommend",
      post({ repo }),
    ),
  parseSearch: (text: string) =>
    req<{ query: string; format: Format; sort: Sort; max_gb: number | null }>(
      "/api/assistant/search",
      post({ text }),
    ),
  explain: (proposal: Proposal) =>
    req<{ explanation: string }>("/api/assistant/explain", post({ proposal })),
};

export const gb = (bytes: number | null | undefined) =>
  bytes == null ? "—" : `${(bytes / 1e9).toFixed(bytes < 10e9 ? 2 : 1)} GB`;

export const compact = (n: number | null | undefined) =>
  n == null ? "—" : Intl.NumberFormat("en", { notation: "compact" }).format(n);

export function ago(iso: string | null): string {
  if (!iso) return "—";
  const days = Math.floor((Date.now() - new Date(iso).getTime()) / 86_400_000);
  if (days < 1) return "today";
  if (days < 30) return `${days}d ago`;
  if (days < 365) return `${Math.floor(days / 30)}mo ago`;
  return `${Math.floor(days / 365)}y ago`;
}

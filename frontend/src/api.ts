// Typed wrappers over the ModelHarbor API (backend/src/modelharbor/api).
import type { ModelType, TypeFilter } from "./modelType";
import type { SoundFacts } from "./soundLabels";

export type Format = "gguf" | "mlx" | "safetensors"; // none selected: any format
// Search filters, as the assistant suggests them and the Discover screen runs them.
export interface SearchFilters {
  query: string;
  formats: Format[];
  sort: Sort;
  max_gb: number | null;
}
// One current artifact from a repository, with the tiers holding a verified copy.
export interface LibraryEntry {
  alias: string;
  tiers: string[];
}
export type Sort = "best" | "downloads" | "likes" | "updated" | "trending";

export interface ModelSummary extends SoundFacts {
  repo: string;
  author: string | null;
  downloads: number | null;
  likes: number | null;
  last_modified: string | null;
  pipeline_tag: string | null;
  model_type?: ModelType; // what the model produces; absent from an older service
  library: string | null;
  formats: string[];
  gated: boolean | string | null;
  tags: string[];
  family: string; // the family the repo belongs to: its base repo, without a quantization suffix
  members: string[]; // sibling repos folded into this entry, itself included
  quantizations: string[];
  smallest_bytes: number | null; // only read for a search with a size limit
}

export interface FileInfo {
  path: string;
  size: number | null;
  sha256: string | null;
}

// How a variant's size compares with the memory budget. Null: no verdict, because the size does
// not tell the memory it needs (a video model).
export type Fit = "fits" | "tight" | "too-large" | null;

export interface Variant extends SoundFacts {
  id: string; // unique on a model page
  repo: string; // the repository this variant downloads from
  revision: string | null;
  key: string;
  format: string;
  quantization: string | null;
  total_bytes: number; // on disk
  // What llama.cpp keeps of it in memory, which `fit` goes by: less than `total_bytes` when it
  // reads a table from the file as needed (memorySize.ts). Absent from an older service.
  memory_bytes?: number;
  fit: Fit;
  files: FileInfo[];
  dependencies: FileInfo[];
  include: string[];
  // A split build: the repository's companion tables, of which it needs exactly one, and
  // the one the page selects first. `files`, `dependencies` and `include` leave the table
  // out; `total_bytes` and `fit` count the suggested one (see variantTable.ts). Empty for
  // every other variant, and absent from an older service.
  tables?: TableInfo[];
  suggested_table?: string | null;
  // GGUF: the repository's vision projectors, the default first, and the one counted in
  // `dependencies`, `include` and `total_bytes` (see projectorChoice.ts). Absent from an
  // older service.
  projectors?: ProjectorInfo[];
  projector?: string | null;
  architecture?: string | null; // as the source names it; absent from an older service
  // How many model files it holds that are not parts of one numbered set, when several;
  // else 0 (see separateFiles.ts). Absent from an older service.
  separate_files?: number;
  // The model files Download brings beyond those the library's entry has. Absent from an older service.
  library_lacks?: OtherFile[];
  // The format its entry in the library is recorded with, when the source labels the same
  // files with another one (modelLink.ts, isRecordedAs). Absent from an older service.
  library_format?: string | null;
}

export interface TableInfo extends FileInfo {
  total_bytes: number; // the variant with this table (or projector)
  memory_bytes?: number; // the same in memory; a table's only
  fit: Fit;
}

export interface ProjectorInfo extends TableInfo {
  // What its own header says it reads; null when it was not read, absent from an older service.
  reads?: ("images" | "sound")[] | null;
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
  best_fit: string | null; // a variant id; null for a video model, whose variants have no fit
  repos: string[];
}

export interface Hardware {
  memory_gb: number;
  memory_budget_gb: number;
  source: "manual" | "config" | "detected";
}

// What notes and tags leave ModelHarbor through, and whether an MCP client may report usage.
export interface McpAssistant {
  mcp_notes: boolean;
  assistant_notes: boolean;
  mcp_tags: boolean;
  assistant_tags: boolean;
  mcp_usage: boolean;
}

// The provider the assistant's LLM calls go to (issue 138). Values saved in Settings override
// harbor.yml's `llm:` section; the key is only an environment variable, never sent here.
export interface LLMProviderValues {
  base_url: string;
  model: string; // a model or workload name
  timeout_s: number;
}

export interface LLMProvider extends LLMProviderValues {
  enabled: boolean; // llm.enabled in harbor.yml
  source: "manual" | "config";
  file: LLMProviderValues; // harbor.yml's values, what Reset goes back to
  key_env: string;
  key_set: boolean;
}

export interface LLMProviderTest {
  ok: boolean;
  result: "ok" | "unreachable" | "unauthorized" | "model_not_listed" | "error";
  message: string;
  base_url: string;
  model: string;
  models: string[];
}

export interface AppSettings {
  hardware: Hardware;
  host: string;
  fit_overhead: number;
  fits_below: number;
  mcp_assistant: McpAssistant;
  llm?: LLMProvider; // absent from an older service
  release_check: boolean; // the weekly release check is on
}

export interface RevisionEntry {
  revision: string | null;
  became_current: string | null;
}

// The Splash draft that goes with a model. No alias and no job: see `note`.
// The Splash draft or the codec that goes with a model.
export interface Draft {
  alias: string | null;
  job: Job | null; // null: the library has it or is getting it
  note: string | null;
}

// The codec that a download of a speech model brings.
export interface CodecInfo {
  repo: string;
  library: string | null; // the library's, which the download uses
  choices: { path: string; bytes: number; default: boolean }[]; // empty when the library has one
}

export interface Artifact {
  alias: string;
  label: string;
  superseded: boolean;
  superseded_by: string | null;
  protected: boolean;
  held: boolean; // Hold revision: another commit is refused and offered as a new alias
  folder: string; // its folder on every tier, relative to the tier's model folder
  repo: string;
  revision: string | null;
  format: string;
  quantization: string | null;
  model_type?: ModelType; // as its source says; "unknown" when never found, absent from an older service
  role: string;
  total_bytes: number | null;
  // The alias's dates, the same for every revision: added to the library, and moved to its
  // current revision. null: not known; absent from an older service.
  added?: string | null;
  updated?: string | null;
  id: number;
  storage_policy: string;
  assigned_tier: string | null; // null: automatic placement
  assigned_tier_id: number | null;
  personal_use: boolean;
  engines: string[];
  purpose: string[];
  copies: {
    tier: string;
    state: string;
    path: string;
    path_mismatch: boolean;
    filename_problem?: string | null;
    extra_files?: string[]; // projector files given up and not removed yet
    missing_files?: string[]; // files of the lock not added to it yet
  }[];
  dependencies: string[];
  files?: { path: string; size: number; sha256: string | null }[]; // the lock
  follows: string[]; // a dependency takes the tier of these models; empty otherwise
  note: string | null; // the user's own text; read-only on a superseded artifact
  tags: string[]; // the user's own tags, sorted; read-only on a superseded artifact
  last_used: string | null; // last time an engine or client reported it used
  requests_30d: number; // requests over 30 days, estimates included
  loaded_on: string[]; // engines that report it loaded now
  in_use: InUse[]; // why it is in use (the in-use guard reads the same); empty when it is not
  in_use_unknown?: string | null; // why its use is not known; null: `in_use` says all there is
  // Its archive copy; null with no archive tier (and for a superseded or removed artifact without one)
  archive: ArchiveState | null;
  // Remove model: "removing" while copy records remain, "removed" once none does; null in the library
  removed: "removing" | "removed" | null;
  removed_at: string | null;
  // The update check's last result (docs/tiering.md, "Updates"); null: never checked, or an older service
  update?: UpdateState | null;
  not_offered?: string | null; // why the front door is not offered it; null too with no front door
  // The vision projectors to choose one of, the default first; empty when there is no choice.
  choose_projector?: { path: string; size: number }[];
  // A speech model: a codec it needs and is not linked to, or whether it may need more files.
  needs?: "codec" | "more" | null;
  engine_support?: EngineSupport[]; // every engine type and its state; absent from an older service
}

// What setting several models to Automatic would do, or why the service refuses it now
// (docs/tiering.md, "Setting several to automatic").
export interface AutomaticPreview {
  allowed: boolean;
  refusals: string[];
  models: { id: number; label: string; assigned_tier: string | null }[];
  dependencies: string[]; // they follow the models, and become automatic too
  actions: { op: string; artifact: string; tier: string; source_tier: string | null; bytes: number; rule: string;
             reason: string; start: "now" | "approval" | "later"; note: string | null }[];
  blocked: { op: string; artifact: string; tier: string; rule: string; reason: string }[];
  withdrawn: { op: string; artifact: string; tier: string; state: "queued" | "proposed" }[];
  warnings: string[];
  archive_only: string[]; // the models whose only verified copy is on the archive tier
  updates: string[]; // retired until now, with an update the update rule left alone
  pressure: Mode;
  window: boolean; // a housekeeping window is set
}

// What choosing one projector would remove, or why the service refuses it now.
export interface ProjectorPreview {
  artifact: string;
  allowed: boolean;
  refusals: string[];
  projectors: { path: string; size: number }[];
  copies: { tier: string; role: string; state: string; kept: string[] }[];
}

// Whether a model works with one engine type (CONTEXT.md, "Engine support").
export interface EngineSupport {
  type: string;
  state: "incompatible" | "verified" | "compatible" | "unknown";
  last_seen: string | null; // when an engine of the type last reported it loaded
  works?: boolean; // the user set it as working; absent from an older service
  needs_draft?: boolean; // splash only: not offered until the model has a linked draft
}

// The drafts a model depends on, and those that could be linked to it.
export interface ModelDrafts {
  linked: { id: number; label: string }[];
  candidates: { id: number; label: string }[];
}

// The codec or the voice file of a speech model, and what could be linked as one.
export interface SpeechFile {
  kind: "codec" | "voice";
  linked: { id: number; label: string } | null;
  candidates: { id: number; label: string; named: boolean }[]; // named: its file name says so
  warning: string | null; // what linking one takes away, to be said before
}

// An update: a newer commit of the variant whose files differ from the lock (CONTEXT.md, "Update"),
// or, with the artifact's own commit as latest_revision, the files its entry lacks there.
// A separate model file, or a numbered set of parts, that the source has in a variant and the
// library's entry does not: `path` is its first part, `size` that of all parts.
export interface OtherFile {
  path: string;
  size: number;
  parts: number;
}

export interface UpdateState {
  state: "current" | "available" | "held" | "retired" | "error";
  latest_revision: string | null;
  files: string[]; // the files that changed, or that are missing
  checked_at: string | null;
  error: string | null; // the source's reason, with state "error"
  // With the update rule on automatic, this update still waits for the user; absent from an older service.
  asks_first?: boolean;
  other_files?: OtherFile[]; // never fetched by an update; absent from an older service
}

// What an update check asked for did (Check now, or a model page being opened).
export interface UpdateCheck {
  checked: Artifact[];
  rate_limited: boolean; // the source refused a request for too many: the check stopped there
  not_reached: Artifact[]; // left as they were because of that
  retry_after: number | null; // seconds the source asked to wait, when it said so
}

export interface UpdateStatus {
  last_check_at: string | null;
  check_hours: number; // the effective update interval; 0: only when asked
}

// What Remove model would delete, or why the service refuses it now.
export interface RemovalCopy {
  tier: string;
  role: string;
  state: string;
  bytes: number | null;
  path: string;
}
export interface RemovalPreview {
  artifact: string; // the label the confirmation names
  allowed: boolean;
  refusals: string[];
  notes: string[]; // what confirming also does, such as having the front door unload the model
  going: { label: string; total_bytes: number | null; copies: RemovalCopy[] }[]; // the model, then its dependencies
  kept: { label: string; used_by: string[] }[]; // its dependencies that stay
}

// One reason an artifact is in use: an engine reports it loaded, an active engine profile or a
// workload points to it, or it is a dependency of a model that is in use.
export interface InUse {
  kind: "loaded" | "profile" | "workload" | "dependency";
  name: string; // the engine, "engine/profile", the workload, or the model that needs it
}

export interface ArchiveState {
  state: "archived" | "not archived yet" | "waiting";
  detail: string | null; // what the copy is doing, or why it waits
}

export interface Usage {
  by_hour: number[]; // 24 values, hour of day in UTC, last 30 days
  by_day: { day: string; requests: number }[]; // 30 entries
  estimated: boolean; // some counts are estimates
  seconds_loaded: number;
  tests: number; // requests of ModelKnots' tests, which are not in the counts
}

// The latest test of one model with one preset in ModelKnots. Null: not measured.
export interface MeasuredResult {
  source_repository: string | null;
  quantization: string | null;
  revision: string | null;
  provider: string;
  model: string; // as the engine names it
  preset: string;
  engine: string;
  engine_version: string | null;
  prompt: string;
  prompt_tokens: number | null;
  output_tokens: number;
  samples: string | null; // valid or unverified
  samples_used: number | null;
  prompt_tokens_per_s: number | null;
  generation_tokens_per_s: number | null;
  time_to_first_token_s: number | null;
  load_s: number | null;
  load_from_memory: boolean | null;
  end_to_end_s: number | null;
  end_to_end_is_incomplete: boolean | null;
  started: string;
  url: string; // its run in ModelKnots
  series_url: string; // the same model over time
}

export interface Measured {
  url: string | null; // where a browser opens ModelKnots; null: there is none
  problem: string | null; // why it could not be read
  results: MeasuredResult[];
}

export const NOTE_MAX = 4000;

export interface Job {
  id: number;
  op: "copy" | "remove" | "download" | "import" | "trim" | "repair";
  artifact: string;
  artifact_id: number;
  tier: string;
  source_tier: string | null;
  state: "proposed" | "queued" | "running" | "cancelling" | "done" | "failed" | "cancelled";
  rule: string;
  reason: string;
  detail: string | null;
  bytes_total: number;
  bytes_done: number;
  attempts: number;
  retry: number; // automatic retries after temporary failures, the pending one included
  retry_limit: number;
  retry_at: string | null; // set while the job waits for an automatic retry
  started: string | null;
  finished: string | null;
  has_agent: boolean;
  agent: string | null; // who runs it: an agent's name, or "local"
  waits_for: string | null; // why a queued job has no agent
}

// Transfer statistics for one operation and pair of tiers (GET /api/jobs/stats). A null
// figure is not known. A null tier name with its id set is a tier that is gone.
export interface TransferGroup {
  op: string;
  source_tier_id: number | null;
  source_tier: string | null;
  tier_id: number;
  tier: string | null;
  done: number;
  failed: number | null;
  failed_at_least: boolean; // there may have been more
  bytes: number | null; // size of the models of the done jobs
  bytes_at_least: boolean; // some of their sizes are not known
  timed: number; // the done jobs the medians are from
  median_seconds: number | null;
  median_bytes_per_s: number | null;
}

export interface TransferStats {
  days: number; // 0: every stored job
  since: string | null;
  until: string;
  groups: TransferGroup[];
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
  new_alias?: boolean; // Add as a new alias, beside a held entry of the variant
  table?: string | null; // a split build: the path of the companion table chosen for it
  projector?: string | null; // the path of the vision projector chosen for it
  codec?: string | null; // a speech model: the codec file chosen to come with it
}

// A download or import refused because the variant's entry is held at another commit.
export interface HeldRefusal {
  alias: string; // the held entry
  revision: string; // the commit it is held at
  requested: string; // the commit asked for
  suggested_alias: string; // proposed for Add as a new alias
}

// An API error. `body` is the error detail as the service sent it; a held refusal carries
// what Add as a new alias needs.
export class ApiError extends Error {
  body: unknown;
  constructor(message: string, body: unknown) {
    super(message);
    this.body = body;
  }
}

export function heldRefusal(e: unknown): HeldRefusal | null {
  const body = e instanceof ApiError ? (e.body as { held?: HeldRefusal } | null) : null;
  return body && typeof body === "object" && body.held ? body.held : null;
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
  by_hash: boolean; // the hashes a failed import read agree with this commit
}

// After an import failed on a hash mismatch: the search for the commit the files came from.
export interface HashCheck {
  state: "searching" | "found" | "none" | "error";
  repo: string | null;
  failed: string | null; // the commit whose hashes disagreed
  revision: string | null; // the commit whose hashes agree, when found
  variant: string | null;
  reason: string | null;
  checked: number | null; // commits read, once the search has ended
  unchecked: number; // of those, commits the source lists no sha256 for these files at
}

// What a GGUF header says: untrusted text from the file, shown as plain text only.
export interface FoundHint {
  name: string | null;
  basename: string | null;
  file_type: string | null; // the quantization the header names
  quantized_by: string | null;
  repos: string[];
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
  hint: FoundHint | null; // null for other formats, an unreadable header, or an older scan
  local_name: string; // an import as a local artifact starts from these
  local_quantization: string | null;
  state: "new" | "importing" | "imported" | "ignored";
  artifact_id: number | null;
  match: Candidate | null;
  candidates: Candidate[];
  hash_check: HashCheck | null; // null unless an import failed on a hash mismatch
  filename_problem?: string | null;
  import_error?: string | null; // why the last import failed or was refused
}

export interface ImportRequest {
  alias?: string | null;
  local?: boolean;
  name?: string | null;
  quantization?: string | null;
  assignment?: number | "automatic" | null;
  protected?: boolean | null;
  personal_use?: boolean | null;
  new_alias?: boolean; // Add as a new alias, beside a held entry of the variant
}

export type Mode = "off" | "propose" | "auto";
export type MoveSource = "ui" | "api" | "agent" | "mcp" | "front_door";

export interface Automation {
  demand: Mode;
  idle: Mode;
  pressure: Mode;
  archive: Mode;
  update?: Mode; // starts automatic; missing from an older service
  update_check_hours?: number | null; // null: the config default; 0: only when asked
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
  tier: string | null; // null: back to automatic placement
  automatic: boolean;
  source: MoveSource;
  assign: boolean;
  remove_hotter: boolean;
  state: "pending" | "approved" | "done" | "cancelled";
  note: string | null;
  detail: string | null;
  // What it is doing now, computed on read (docs/tiering.md, "Following a request").
  phase: MovePhase;
  reason: string | null;
  progress: number | null;
}

export type MovePhase =
  | "pending"
  | "queued"
  | "running"
  | "waiting_room"
  | "waiting_agent"
  | "blocked"
  | "failed"
  | "done"
  | "cancelled";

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
  folder: string; // the folder that holds its models under each machine's root ("" = the root)
  local_root: string | null; // the local agent's root for it on the service's machine
  local_root_from: "harbor.yml" | "database" | null; // local_roots, or kept from the old root
  local_path: string | null; // the model folder the local agent opens: root + folder
  folder_warning: string | null; // agents report different folders for it
  folder_waiting: string | null; // no agent reports a model folder for it, and no local root
  storage_warning: string | null; // agents that reach it read different storage ids
  budget_gb: number | null;
  budget_bytes: number | null;
  high_water: number;
  low_water: number;
  used_bytes: number;
  copies: number;
  role: TierRole;
  local_agent: boolean; // the local agent does this tier's file work, or is the fallback
  agent_id: number | null; // the host agent that does this tier's file work
  agent: string | null; // its name
  agent_warning: string | null; // it does not reach the tier, or is not connected
  marker_written: boolean; // the tier marker was written
  marker_lost?: boolean; // the local agent no longer finds it: Write marker is offered again
  access_error: string | null; // a failed read or write check of the agent doing its file work
  has_agent: boolean; // an agent may write this tier now: imports and downloads run
  can_scan: boolean; // an agent may read this tier now: a scan runs (read-only is enough)
  // The tier's drive space: the volume with the least free space among its agents' current
  // reports; null when no agent reports any. Stale: every report is old.
  reported_free: number | null;
  reported_total: number | null;
  space_stale: boolean;
  space_reported: string | null; // when it was read, ISO 8601
  space_warning: string | null; // its disk is past the tier's high-water mark (not the archive tier)
  water_warning: string | null; // the archive tier is past its high-water mark
  read_only_note: string | null; // the agent doing its file work has it read-only: nothing writes it
  local_read_only: boolean; // set read-only for the local agent (issue 32)
  read_only_agents: number[]; // host agents it is set read-only for
  agents: TierAgent[]; // its agent list: one row per agent that has the tier
}

// One row of a tier's agent list (issue 32). Read-only only narrows what the agent may do.
export interface TierAgent {
  agent_id: number | null; // null: the local agent
  name: string;
  part: "file work" | "fallback" | "mapped";
  read_only: boolean; // set read-only for it here, on the Tiers page
  access: string; // as shown: "reads and writes", "read-only (agent.yml)", a failed check
  error: boolean; // `access` is a failed check or a missing map; read-only never is
  // Where it has the tier, as last reported (the local agent: its local root).
  root?: string | null;
  folder?: string | null;
  path?: string | null; // the model folder: root + folder
  mount?: boolean | null; // the root is a mount point; null: not asked (mount: true not set)
  mount_source?: string | null;
  // The volume it has the tier on, as it last reported (the local agent: read now).
  space_free?: number | null; // null: it reports none
  space_total?: number | null;
  space_reported?: string | null;
  space_stale?: boolean; // three scheduled reports missed
}

export interface Engine {
  engine: string;
  model: string;
  artifact: string | null;
  loaded: boolean;
  busy: boolean;
}

export type AgentStatus = "active" | "inactive" | "never connected" | "revoked";

// The Engines page (issue 139): what agents reported of each engine they watch.
export type EngineStatus = "reachable" | "not reachable" | "stale" | "not reported" | "needs upgrade";

export type Capability = "loaded" | "busy" | "requests" | "tokens" | "backend" | "refresh";

export interface MonitoredEngine {
  undiscovered?: string[]; // folders a refresh should have found
  unlisted?: string[]; // behind a front door: folders oMLX has not been seen to list; no fault
  // oMLX lists none of the views of builds stored too deep for it: the folder it needs, and for which models
  unlisted_views?: { folder: string; aliases: string[] } | null;
  pending_refresh?: { engine_id: number; change: string; approved: boolean } | null;
  name: string;
  type: string | null;
  status: EngineStatus;
  seen: string | null; // the last report
  answered: string | null; // the last report in which it answered
  error: string | null; // why it did not answer
  url: string | null; // where its agent reads it
  ui_url: string | null; // its web UI: only a URL configured for it
  activity: "api" | "log" | null; // where its activity is read from
  loads: string | null; // itself | at-start
  front_door: string | null; // the front door on this host that it is behind
  lifecycle_owner: "front_door" | "engine" | "host" | null; // who has models loaded and unloaded
  client_url: string | null; // where clients may reach it: only as configured
  restrictions: string | null; // who may use it and how, as configured
  // What its agent can read or do, by its last answer; null: not reported. A name in neither list is not known.
  capabilities: { version: number; supported: Capability[]; unsupported: Capability[] } | null;
  configured: boolean; // its agent lists it now
  // A front door's workloads as it last named them; null for another engine, absent from an older
  // service. `entries` null: it never reported any. An alias may be one no artifact has.
  workloads?: {
    reported: string | null; // when it gave them: its last answer, which `status` says is current or not
    age_s: number | null;
    entries: { name: string; alias: string; draft: string | null }[] | null;
  } | null;
  models: {
    model: string;
    artifact_id: number | null;
    artifact: string | null;
    loaded: boolean;
    busy: boolean;
    backend: string | null; // the engine that really runs it; null: not reported
    past_front_door?: boolean; // in the memory of `backend`, and not loaded by this front door
  }[];
  // A front door's engines by its last answer; null: not said, as for any other engine. `others`: whether the
  // models it did not load there are known; null: an older front door, which never says.
  behind?: { name: string; type: string | null; reachable: boolean; others: "known" | "unknown" | null }[] | null;
  profile: { name: string; artifact_id: number | null; artifact: string | null } | null;
}

export interface EngineHost {
  agent_id: number | null; // null: the local agent
  host: string;
  agent_status: AgentStatus;
  engines: MonitoredEngine[];
}

// Nothing watches the engines on the serving tier: what is loaded there is not known.
export interface Unwatched {
  tier: string;
  hosts: string[]; // the agents that work on it, "local" for the local agent; may be empty
  reason: string;
}

export interface EnginesPage {
  hosts: EngineHost[];
  unwatched?: Unwatched | null;
  engine_interval_s: number;
  stale_after_s: number;
}

export interface AgentTierReport {
  tier: string;
  root: string | null; // the tier's root on that host (agent.yml, local_roots)
  folder: string | null; // the tier's folder it used under the root
  path: string | null; // the model folder: root + folder
  mount: boolean | null; // the root is a mount point; null: not asked (mount: true not set)
  mount_source: string | null; // what is mounted there
  present: boolean;
  reached: boolean;
  why: string | null;
  free: number | null;
  total: number | null;
  read: boolean | null; // the read check; null when not checked
  read_why: string | null;
  write: boolean | null; // the write check; null when not checked or read-only
  write_why: string | null;
  read_only: boolean; // set in the agent's agent.yml: expected, not an error
  read_only_set: boolean; // set read-only for it on the Tiers page: expected too
  read_speed: number | null; // how fast its drive reads, in bytes per second
  read_speed_at: string | null; // when the agent measured that
  read_speed_why: string | null; // why it has not; null too when the agent does not say
  checked: string | null; // when the checks were received
  error: string | null; // a failed check, as shown ("Write failed: …")
}

// Which build something runs (GET /api/agents, GET /api/health; docs/host-agent.md, "Versions").
export interface Build {
  version: string | null;
  commit: string | null; // the 40-character commit it was built from
  commit_note: string | null; // why that is not known or not all; both null: it did not say
}

export interface HostAgent extends Build {
  id: number;
  name: string;
  status: AgentStatus;
  last_ping: string | null;
  changed: string | null; // when it last became active or inactive
  doing: string | null;
  protocol: number | null;
  needs_upgrade: boolean;
  os: string | null;
  tiers: AgentTierReport[];
  chosen_by: string[]; // tiers whose file work it does
  job: number | null;
  engines: Engine[];
}

export interface Agents {
  local: Build & { // the service's own build
    active: boolean;
    last_pass: string | null;
    works: string[];
    fallback_for: string[];
    tiers: AgentTierReport[]; // its read and write checks of those tiers' model folders
    engines: Engine[];
  };
  agents: HostAgent[];
  ping_interval_s: number;
}

export interface AgentCreated {
  agent: HostAgent;
  token: string; // shown once
  env: string;
  config: string;
}

// What someone installing a host agent needs (GET /api/agents/install, issue 143).
export interface AgentInstall {
  version: string; // the version this service runs
  ref: string; // the release tag, or the default branch when none is configured
  ref_is_tag: boolean;
  service: string; // this service's address as an agent should name it
  https: boolean; // false: an agent refuses it unless allow_http is set (or it is loopback)
  uv_source: string; // for `uv tool install "<uv_source>"`
  common: string; // deploy/agent/README.md at `ref`
  example: string; // deploy/agent/agent.example.yml at `ref`
  config: string; // an agent.yml to start from, never with a token
  systems: { id: "macos" | "windows" | "linux"; label: string; readme: string;
    files: { label: string; url: string }[] }[];
}

export interface Health extends Build {
  ok: boolean;
  llm_enabled: boolean;
  agents: { active: number; inactive: number; never_connected: number };
  repo_url: string; // the configured repository (agents.repo_url)
  newer_release: { version: string; url: string } | null; // null too when the check is off
}

export type TierRole = "serving" | "ready" | "archive";
export const TIER_ROLES: TierRole[] = ["serving", "ready", "archive"];

export interface TierInput {
  name: string;
  level: number;
  role: TierRole;
  host: string;
  folder: string; // relative, the same on every machine; each machine names the root
  local_agent: boolean;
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

// With MODELHARBOR_ADMIN_TOKEN set on the server, every call that is not a read (a few listed
// exceptions aside: backend api/auth.py) answers 401 until this browser sends the admin token.
// Every call goes through req(), which asks for it once and resends. Where the server signs
// people in (`oidc`), it answers SIGN_IN_NEEDED instead, and the user signs in in the navigation.
const ADMIN_KEY = "modelharbor.adminToken";
const ADMIN_NEEDED = "this needs the admin token";
const SIGN_IN_NEEDED = "this needs a sign-in or the admin token";
export const SIGNED_OUT = "modelharbor:signed-out"; // window event: the server wants a sign-in

// Whether this browser can sign in, and who is signed in.
export interface Session {
  available: boolean;
  name: string | null;
}

export const loginHref = (hash: string) => `/api/auth/login?next=${encodeURIComponent(hash.replace(/^#/, ""))}`;

interface ReqOptions {
  text?: boolean;
  retried?: boolean;
  quiet?: boolean; // the user did not ask for this call: never ask them for the token over it
}

function headers(init?: RequestInit): Record<string, string> {
  const h: Record<string, string> = {};
  if (init?.body) h["Content-Type"] = "application/json";
  const admin = localStorage.getItem(ADMIN_KEY);
  if (admin) h["X-Admin-Token"] = admin;
  return h;
}

async function req<T>(path: string, init?: RequestInit, options: ReqOptions = {}): Promise<T> {
  const { text = false, retried = false, quiet = false } = options;
  const r = await fetch(path, { ...init, headers: headers(init) });
  if (!r.ok) {
    let detail: unknown = r.statusText;
    try {
      detail = (await r.json()).detail ?? detail;
    } catch {
      /* not JSON */
    }
    if (r.status === 401 && detail === SIGN_IN_NEEDED) {
      window.dispatchEvent(new Event(SIGNED_OUT));
      throw new Error("Sign in to do this.");
    }
    if (r.status === 401 && detail === ADMIN_NEEDED) {
      // A stored token that no longer works is forgotten; ask once and try again.
      if (retried) localStorage.removeItem(ADMIN_KEY);
      const given = retried || quiet ? null : window.prompt("This needs the admin token (MODELHARBOR_ADMIN_TOKEN):");
      if (given && given.trim()) {
        localStorage.setItem(ADMIN_KEY, given.trim());
        return req<T>(path, init, { ...options, retried: true });
      }
      throw new Error(retried ? "The admin token was not accepted." : "This needs the admin token.");
    }
    // FastAPI validation errors are a list of {loc, msg}.
    if (Array.isArray(detail)) detail = detail.map((d) => `${d.loc?.at(-1)}: ${d.msg}`).join("; ");
    // A structured error (a held refusal) has a message, and data for the caller.
    if (detail && typeof detail === "object" && "message" in detail)
      throw new ApiError(String((detail as { message: unknown }).message), detail);
    throw new ApiError(String(detail), detail);
  }
  if (r.status === 204) return undefined as T;
  return (text ? r.text() : r.json()) as Promise<T>;
}

const post = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });
const enc = (repo: string) => repo.split("/").map(encodeURIComponent).join("/");

// One copy that marking a tier's storage as replaced marks missing.
export interface LostCopy {
  artifact: string; // its label
  artifact_id: number;
  state: string;
  bytes: number;
  removed: boolean; // being removed from the library
  local: boolean; // no source to download it from again
  others: string[]; // tiers with a verified copy, hottest first
  back: "now" | "approval" | "later" | "waits" | null; // what the next pass does for it
  source: string | null;
  note: string | null;
}

export interface StorageReplacedPreview {
  tier: string;
  allowed: boolean;
  refusals: string[];
  copies: LostCopy[]; // those with no other copy first
  bytes_back: number; // copied back with no further approval
  jobs_ended: string[];
  token: string;
}

export const api = {
  // `type`: only models of that type; the assistant suggests none, so it is not a SearchFilter.
  search: (f: SearchFilters & { type?: TypeFilter }, limit = 40) => {
    const p = new URLSearchParams({ q: f.query, sort: f.sort, limit: String(limit) });
    f.formats.forEach((x) => p.append("format", x));
    if (f.max_gb) p.set("max_gb", String(f.max_gb));
    if (f.type && f.type !== "any") p.set("type", f.type);
    return req<ModelSummary[]>(`/api/sources/hf/models?${p}`);
  },
  detail: (repo: string, revision?: string | null) =>
    req<ModelDetail>(
      `/api/sources/hf/models/${enc(repo)}` + (revision ? `?${new URLSearchParams({ revision })}` : ""),
    ),
  card: (repo: string, revision?: string | null) =>
    req<string>(
      `/api/sources/hf/card/${enc(repo)}` + (revision ? `?${new URLSearchParams({ revision })}` : ""),
      undefined,
      { text: true },
    ),
  lookup: (repos: string[]) =>
    req<Record<string, LibraryEntry[]>>(
      `/api/catalog/lookup?${new URLSearchParams({ repos: repos.join(",") })}`,
    ),
  artifacts: () => req<Artifact[]>("/api/catalog/artifacts"),
  importRegistry: () =>
    req<{
      created: string[];
      updated: string[];
      unlocked: string[];
      superseded: string[];
      restored_held: string[];
      skipped: string[]; // held aliases the lock has at another commit
      warnings: string[];
    }>(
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
  setMcpAssistant: (value: McpAssistant) =>
    req<McpAssistant>("/api/settings/mcp-assistant", { method: "PUT", body: JSON.stringify(value) }),
  setLLMProvider: (value: LLMProviderValues) =>
    req<LLMProvider>("/api/settings/llm", { method: "PUT", body: JSON.stringify(value) }),
  setReleaseCheck: (enabled: boolean) =>
    req<{ enabled: boolean }>("/api/settings/release-check", { method: "PUT", body: JSON.stringify({ enabled }) }),
  resetLLMProvider: () => req<LLMProvider>("/api/settings/llm", { method: "DELETE" }),
  testLLMProvider: () => req<LLMProviderTest>("/api/settings/llm/test", { method: "POST" }),
  byRepo: (repo: string) => req<Artifact[]>(`/api/catalog/by-repo/${enc(repo)}`),
  assignTier: (id: number, tierId: number | null) =>
    req<Artifact>(`/api/catalog/artifacts/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ assigned_tier_id: tierId }),
    }),
  automaticPreview: (ids: number[]) =>
    req<AutomaticPreview>(`/api/catalog/automatic?${new URLSearchParams(ids.map((id) => ["ids", String(id)]))}`),
  // The user's confirmed change: all of these models, or none when one is refused.
  setAutomatic: (ids: number[]) => req<{ models: string[] }>("/api/catalog/automatic", post({ ids })),
  setProtected: (id: number, value: boolean) =>
    req<Artifact>(`/api/catalog/artifacts/${id}`, { method: "PATCH", body: JSON.stringify({ protected: value }) }),
  setHeld: (id: number, value: boolean) =>
    req<Artifact>(`/api/catalog/artifacts/${id}`, { method: "PATCH", body: JSON.stringify({ held: value }) }),
  removal: (id: number) => req<RemovalPreview>(`/api/catalog/artifacts/${id}/removal`),
  // The user's confirmed Remove model; `confirm` is the label the confirmation named.
  removeModel: (id: number, confirm: string) =>
    req<RemovalPreview>(`/api/catalog/artifacts/${id}/remove`, post({ confirm })),
  projectorPreview: (id: number) => req<ProjectorPreview>(`/api/catalog/artifacts/${id}/projector`),
  // The user's confirmed choice; `remove` is every file the confirmation named.
  chooseProjector: (id: number, projector: string, remove: string[]) =>
    req<Artifact>(`/api/catalog/artifacts/${id}/projector`, post({ projector, remove })),
  setNote: (id: number, note: string | null) =>
    req<Artifact>(`/api/catalog/artifacts/${id}`, { method: "PATCH", body: JSON.stringify({ note }) }),
  // Every tag the model is to have, in place of those it has.
  setTags: (id: number, tags: string[]) =>
    req<Artifact>(`/api/catalog/artifacts/${id}`, { method: "PATCH", body: JSON.stringify({ tags }) }),
  // Every engine type the user sets as working and as not working with it, in place of those before.
  setEngines: (id: number, works: string[], not: string[]) =>
    req<Artifact>(`/api/catalog/artifacts/${id}`, {
      method: "PATCH", body: JSON.stringify({ compatible_engines: works, incompatible_engines: not }),
    }),
  // On every model that carries the tag; `models` counts them, superseded and removed included.
  renameTag: (tag: string, to: string) =>
    req<{ tag: string; models: number }>("/api/catalog/tags/rename", post({ tag, to })),
  deleteTag: (tag: string) =>
    req<{ tag: null; models: number }>(`/api/catalog/tags?tag=${encodeURIComponent(tag)}`, { method: "DELETE" }),
  // Every job that is not over, however old; the limit counts only the finished ones.
  jobs: () => req<Jobs>("/api/jobs?limit=30"),
  transferStats: (days: number) => req<TransferStats>(`/api/jobs/stats?days=${days}`),
  downloadOptions: (repo: string, quantization: string | null) =>
    req<DownloadOptions>(
      `/api/downloads/options?repo=${encodeURIComponent(repo)}` +
        (quantization ? `&quantization=${encodeURIComponent(quantization)}` : ""),
    ),
  startDownload: (body: DownloadRequest) =>
    req<{ artifact: Artifact; job: Job; draft?: Draft | null; codec?: Draft | null }>("/api/downloads", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getDraft: (artifactId: number) => req<Draft>("/api/downloads/drafts", post({ artifact_id: artifactId })),
  codecFor: (architecture: string) =>
    req<CodecInfo>(`/api/downloads/codec?architecture=${encodeURIComponent(architecture)}`),
  getCodec: (artifactId: number) => req<Draft>("/api/downloads/codecs", post({ artifact_id: artifactId })),
  modelDrafts: (id: number) => req<ModelDrafts>(`/api/catalog/artifacts/${id}/drafts`),
  linkDraft: (id: number, draftId: number) =>
    req<Artifact>(`/api/catalog/artifacts/${id}/drafts`, post({ draft_id: draftId })),
  unlinkDraft: (id: number, draftId: number) =>
    req<Artifact>(`/api/catalog/artifacts/${id}/drafts/${draftId}`, { method: "DELETE" }),
  speechFiles: (id: number) => req<SpeechFile[]>(`/api/catalog/artifacts/${id}/speech-files`),
  // `anyway`: the user was shown the warning.
  linkSpeechFile: (id: number, kind: SpeechFile["kind"], fileId: number, anyway: boolean) =>
    req<Artifact>(`/api/catalog/artifacts/${id}/speech-files`, post({ file_id: fileId, kind, anyway })),
  unlinkSpeechFile: (id: number, fileId: number) =>
    req<Artifact>(`/api/catalog/artifacts/${id}/speech-files/${fileId}`, { method: "DELETE" }),
  setRole: (id: number, role: "target" | "draft") =>
    req<Artifact>(`/api/catalog/artifacts/${id}`, { method: "PATCH", body: JSON.stringify({ role }) }),
  // The update check: every artifact, or one; answers the artifacts checked, and those a rate
  // limit kept it from.
  checkUpdates: (artifactId?: number) =>
    req<UpdateCheck>("/api/catalog/updates/check", post(artifactId === undefined ? {} : { artifact_id: artifactId })),
  // The update check of the current artifacts from these repositories, which a model page starts
  // by itself. Without the right to change things it is left out.
  checkUpdatesFor: (repos: string[]) =>
    req<UpdateCheck>("/api/catalog/updates/check", post({ repos }), { quiet: true }),
  updateStatus: () => req<UpdateStatus>("/api/catalog/updates/status"),
  // Update: approves that one update now (a held artifact is refused with `detail.held`).
  applyUpdate: (id: number) =>
    req<{ artifact: Artifact; job: Job }>(`/api/catalog/artifacts/${id}/update`, { method: "POST" }),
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
  hashCheckFound: (id: number) => req<FoundModel>(`/api/found/${id}/hash-check`, { method: "POST" }),
  ignoreFound: (id: number) => req<FoundModel>(`/api/found/${id}/ignore`, { method: "POST" }),
  restoreFound: (id: number) => req<FoundModel>(`/api/found/${id}/restore`, { method: "POST" }),
  tiers: () => req<Tier[]>("/api/tiers"),
  addTier: (body: TierInput) => req<Tier>("/api/tiers", post(body)),
  updateTier: (
    id: number,
    body: Partial<TierInput> & {
      clear_budget?: boolean;
      swap?: boolean;
      agent_id?: number;
      clear_agent?: boolean;
      local_read_only?: boolean;
      read_only_agents?: number[];
    },
  ) =>
    req<Tier>(`/api/tiers/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  forceRemoveTier: ({ id, name, copies }: Pick<Tier, "id" | "name" | "copies">) => {
    const params = new URLSearchParams({ force: "true", expected_name: name, expected_copies: String(copies) });
    return req<void>(`/api/tiers/${id}?${params}`, { method: "DELETE" });
  },
  removeTier: (id: number) => req<void>(`/api/tiers/${id}`, { method: "DELETE" }),
  storageReplacedPreview: (id: number) => req<StorageReplacedPreview>(`/api/tiers/${id}/storage-replaced`),
  // The user's confirmation; `token` names the preview it was shown.
  storageReplaced: (id: number, confirm: string, token: string) =>
    req<StorageReplacedPreview>(`/api/tiers/${id}/storage-replaced`, post({ confirm, token })),
  writeMarker: (id: number) => req<Tier>(`/api/tiers/${id}/marker`, { method: "POST" }),
  revisionHistory: (id: number) =>
    req<RevisionEntry[]>(`/api/catalog/artifacts/${id}/history`),
  usage: (id: number) => req<Usage>(`/api/catalog/artifacts/${id}/usage`),
  results: (repos: string[]) =>
    req<Measured>(`/api/results?${new URLSearchParams(repos.map((r) => ["repo", r]))}`),
  health: () => req<Health>("/api/health"),
  session: async () => {
    const session = await req<Session>("/api/auth/session");
    // A token kept from before would let this browser go on without a sign-in.
    if (session.available) localStorage.removeItem(ADMIN_KEY);
    return session;
  },
  logout: () => req<void>("/api/auth/logout", { method: "POST" }),
  agents: () => req<Agents>("/api/agents"),
  agentInstall: () => req<AgentInstall>("/api/agents/install"),
  engines: () => req<EnginesPage>("/api/engines"),
  refreshEngine: (engine_id: number, change: string) =>
    req<void>("/api/engines/refresh", post({ engine_id, change, confirm_unload: true })),
  addAgent: (name: string, token: string | null) =>
    req<AgentCreated>("/api/agents", post(token ? { name, token } : { name })),
  replaceToken: (id: number, token: string | null) =>
    req<AgentCreated>(`/api/agents/${id}/token`, post(token ? { token } : {})),
  revokeAgent: (id: number) => req<HostAgent>(`/api/agents/${id}/revoke`, { method: "POST" }),
  removeAgent: (id: number) => req<void>(`/api/agents/${id}`, { method: "DELETE" }),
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
    req<SearchFilters>(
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

// Seconds-to-days precision, for agent pings and usage.
export function since(iso: string | null): string {
  if (!iso) return "—";
  const s = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86_400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86_400)}d ago`;
}

export function ago(iso: string | null): string {
  if (!iso) return "—";
  const days = Math.floor((Date.now() - new Date(iso).getTime()) / 86_400_000);
  if (days < 1) return "today";
  if (days < 30) return `${days}d ago`;
  if (days < 365) return `${Math.floor(days / 30)}mo ago`;
  return `${Math.floor(days / 365)}y ago`;
}

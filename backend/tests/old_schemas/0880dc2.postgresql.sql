CREATE TYPE dependencykind AS ENUM ('draft', 'projector', 'tokenizer', 'adapter', 'other');
CREATE TYPE copystate AS ENUM ('verified', 'transferring', 'partial', 'missing');
CREATE TYPE jobstate AS ENUM ('proposed', 'queued', 'running', 'cancelling', 'done', 'failed', 'cancelled');
CREATE TABLE agent (
  id SERIAL NOT NULL,
  name VARCHAR(60) NOT NULL,
  token_sha256 VARCHAR(64) NOT NULL,
  revoked BOOLEAN NOT NULL,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  last_seen TIMESTAMP WITH TIME ZONE,
  last_hello TIMESTAMP WITH TIME ZONE,
  last_ping TIMESTAMP WITH TIME ZONE,
  ping_state VARCHAR(20),
  ping_job_id INTEGER,
  active BOOLEAN NOT NULL,
  changed TIMESTAMP WITH TIME ZONE,
  version VARCHAR(40),
  protocol INTEGER,
  refused BOOLEAN,
  ops JSON,
  os VARCHAR(100),
  tiers JSON,
  engines JSON,
  PRIMARY KEY (id),
  UNIQUE (name)
);
CREATE INDEX ix_agent_token_sha256 ON agent (token_sha256);
CREATE TABLE setting (
  key VARCHAR(60) NOT NULL,
  value JSON NOT NULL,
  updated TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (key)
);
CREATE TABLE tier (
  id SERIAL NOT NULL,
  name VARCHAR(40) NOT NULL,
  level INTEGER NOT NULL,
  role VARCHAR(20) NOT NULL,
  host VARCHAR(100) NOT NULL,
  root VARCHAR(500) NOT NULL,
  folder VARCHAR(200),
  local_root VARCHAR(500),
  local_agent BOOLEAN NOT NULL,
  agent_id INTEGER,
  marker_id VARCHAR(36),
  serving_change VARCHAR(32),
  marker_written TIMESTAMP WITH TIME ZONE,
  local_access JSON,
  local_read_only BOOLEAN NOT NULL,
  budget_gb FLOAT,
  high_water FLOAT NOT NULL,
  low_water FLOAT NOT NULL,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  CONSTRAINT ck_tier_level CHECK (level BETWEEN 1 AND 10),
  UNIQUE (name),
  FOREIGN KEY(agent_id) REFERENCES agent (id)
);
CREATE TABLE front_door_workload (
  id SERIAL NOT NULL,
  agent_id INTEGER,
  engine VARCHAR(60) NOT NULL,
  name VARCHAR(100) NOT NULL,
  alias VARCHAR(100) NOT NULL,
  draft VARCHAR(100),
  PRIMARY KEY (id),
  FOREIGN KEY(agent_id) REFERENCES agent (id)
);
CREATE INDEX ix_front_door_workload_agent_id ON front_door_workload (agent_id);
CREATE TABLE engine_status (
  id SERIAL NOT NULL,
  agent_id INTEGER,
  engine VARCHAR(60) NOT NULL,
  type VARCHAR(40) NOT NULL,
  url VARCHAR(500),
  ui_url VARCHAR(500),
  activity VARCHAR(20),
  loads VARCHAR(20),
  capabilities JSON,
  reachable BOOLEAN NOT NULL,
  error VARCHAR(200),
  seen TIMESTAMP WITH TIME ZONE NOT NULL,
  front_door VARCHAR(60),
  refresh_approval VARCHAR(32),
  approval_until TIMESTAMP WITH TIME ZONE,
  refresh_claim VARCHAR(32),
  refresh_until TIMESTAMP WITH TIME ZONE,
  discovery_polls INTEGER,
  discovered JSON,
  refreshed_change VARCHAR(32),
  answered TIMESTAMP WITH TIME ZONE,
  PRIMARY KEY (id),
  FOREIGN KEY(agent_id) REFERENCES agent (id)
);
CREATE INDEX ix_engine_status_agent_id ON engine_status (agent_id);
CREATE TABLE tier_read_only (
  tier_id INTEGER NOT NULL,
  agent_id INTEGER NOT NULL,
  PRIMARY KEY (tier_id, agent_id),
  FOREIGN KEY(tier_id) REFERENCES tier (id),
  FOREIGN KEY(agent_id) REFERENCES agent (id)
);
CREATE TABLE staging_cleanup (
  id SERIAL NOT NULL,
  tier_id INTEGER NOT NULL,
  folder VARCHAR(200) NOT NULL,
  since TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (tier_id, folder),
  FOREIGN KEY(tier_id) REFERENCES tier (id)
);
CREATE TABLE artifact (
  id SERIAL NOT NULL,
  alias VARCHAR(100) NOT NULL,
  superseded_by_id INTEGER,
  source VARCHAR(40) NOT NULL,
  repo VARCHAR(200) NOT NULL,
  revision VARCHAR(64),
  format VARCHAR(20) NOT NULL,
  quantization VARCHAR(40),
  role VARCHAR(20) NOT NULL,
  license VARCHAR(100),
  personal_use BOOLEAN NOT NULL,
  total_bytes BIGINT,
  include JSON,
  engines JSON NOT NULL,
  purpose JSON NOT NULL,
  assigned_tier_id INTEGER,
  protected BOOLEAN NOT NULL,
  archive_approved BOOLEAN,
  held BOOLEAN NOT NULL,
  folder VARCHAR(300),
  removed_at TIMESTAMP WITH TIME ZONE,
  validation JSON,
  notes VARCHAR(2000),
  user_note TEXT,
  tags JSON,
  last_used TIMESTAMP WITH TIME ZONE,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  update_state VARCHAR(20),
  update_revision VARCHAR(64),
  update_files JSON,
  update_error VARCHAR(500),
  update_checked_at TIMESTAMP WITH TIME ZONE,
  update_approved BOOLEAN,
  updated_by_user BOOLEAN,
  retired_by_user BOOLEAN,
  PRIMARY KEY (id),
  UNIQUE (alias, revision),
  FOREIGN KEY(superseded_by_id) REFERENCES artifact (id),
  FOREIGN KEY(assigned_tier_id) REFERENCES tier (id)
);
CREATE INDEX ix_artifact_alias ON artifact (alias);
CREATE INDEX ix_artifact_repo ON artifact (repo);
CREATE UNIQUE INDEX uq_artifact_current_alias ON artifact (alias) WHERE superseded_by_id IS NULL;
CREATE TABLE scan (
  id SERIAL NOT NULL,
  tier_id INTEGER NOT NULL,
  state VARCHAR(20) NOT NULL,
  detail VARCHAR(500),
  found INTEGER NOT NULL,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  finished TIMESTAMP WITH TIME ZONE,
  agent_id INTEGER,
  claim_id VARCHAR(16),
  lease_until TIMESTAMP WITH TIME ZONE,
  report JSON,
  PRIMARY KEY (id),
  FOREIGN KEY(tier_id) REFERENCES tier (id),
  FOREIGN KEY(agent_id) REFERENCES agent (id)
);
CREATE TABLE revision_event (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  became_current TIMESTAMP WITH TIME ZONE,
  PRIMARY KEY (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id) ON DELETE CASCADE
);
CREATE INDEX ix_revision_event_artifact_id ON revision_event (artifact_id);
CREATE TABLE artifact_file (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  path VARCHAR(500) NOT NULL,
  size BIGINT NOT NULL,
  sha256 VARCHAR(64),
  blob_id VARCHAR(40),
  required BOOLEAN NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (artifact_id, path),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);
CREATE TABLE dependency (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  requires_id INTEGER NOT NULL,
  kind dependencykind NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (artifact_id, requires_id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id),
  FOREIGN KEY(requires_id) REFERENCES artifact (id)
);
CREATE TABLE copy (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  tier_id INTEGER NOT NULL,
  path VARCHAR(500) NOT NULL,
  state copystate NOT NULL,
  bytes BIGINT,
  verified_at TIMESTAMP WITH TIME ZONE,
  discovery_id VARCHAR(32),
  path_mismatch BOOLEAN,
  PRIMARY KEY (id),
  UNIQUE (artifact_id, tier_id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id),
  FOREIGN KEY(tier_id) REFERENCES tier (id)
);
CREATE TABLE workload (
  id SERIAL NOT NULL,
  name VARCHAR(100) NOT NULL,
  artifact_id INTEGER NOT NULL,
  engine VARCHAR(40) NOT NULL,
  profile JSON,
  local_only BOOLEAN NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (name),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);
CREATE TABLE engine_profile (
  id SERIAL NOT NULL,
  host VARCHAR(100) NOT NULL,
  agent_id INTEGER,
  engine VARCHAR(40) NOT NULL,
  name VARCHAR(100) NOT NULL,
  artifact_id INTEGER,
  active BOOLEAN NOT NULL,
  settings JSON,
  PRIMARY KEY (id),
  UNIQUE (host, engine, name),
  FOREIGN KEY(agent_id) REFERENCES agent (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);
CREATE TABLE transfer_job (
  id SERIAL NOT NULL,
  op VARCHAR(10) NOT NULL,
  artifact_id INTEGER NOT NULL,
  tier_id INTEGER NOT NULL,
  source_tier_id INTEGER,
  state jobstate NOT NULL,
  rule VARCHAR(40) NOT NULL,
  reason VARCHAR(300) NOT NULL,
  detail VARCHAR(500),
  bytes_total BIGINT NOT NULL,
  bytes_done BIGINT NOT NULL,
  attempts INTEGER NOT NULL,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  started TIMESTAMP WITH TIME ZONE,
  finished TIMESTAMP WITH TIME ZONE,
  agent_id INTEGER,
  claim_id VARCHAR(16),
  lease_until TIMESTAMP WITH TIME ZONE,
  not_before TIMESTAMP WITH TIME ZONE,
  releases INTEGER,
  wait_reason VARCHAR(300),
  staging VARCHAR(200),
  untouched BOOLEAN,
  revision VARCHAR(64),
  wrote_entry BOOLEAN,
  PRIMARY KEY (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id),
  FOREIGN KEY(tier_id) REFERENCES tier (id),
  FOREIGN KEY(source_tier_id) REFERENCES tier (id),
  FOREIGN KEY(agent_id) REFERENCES agent (id)
);
CREATE INDEX ix_transfer_job_artifact_id ON transfer_job (artifact_id);
CREATE TABLE move_request (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  tier_id INTEGER NOT NULL,
  source VARCHAR(20) NOT NULL,
  members JSON,
  assign BOOLEAN NOT NULL,
  remove_hotter BOOLEAN NOT NULL,
  state VARCHAR(20) NOT NULL,
  note VARCHAR(300),
  detail VARCHAR(300),
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  finished TIMESTAMP WITH TIME ZONE,
  agent_id INTEGER,
  PRIMARY KEY (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id),
  FOREIGN KEY(tier_id) REFERENCES tier (id),
  FOREIGN KEY(agent_id) REFERENCES agent (id)
);
CREATE INDEX ix_move_request_artifact_id ON move_request (artifact_id);
CREATE TABLE usage_event (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  engine VARCHAR(40) NOT NULL,
  at TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);
CREATE INDEX ix_usage_event_artifact_id ON usage_event (artifact_id);
CREATE TABLE engine_state (
  id SERIAL NOT NULL,
  agent_id INTEGER,
  engine VARCHAR(60) NOT NULL,
  model VARCHAR(500) NOT NULL,
  artifact_id INTEGER,
  loaded BOOLEAN NOT NULL,
  busy BOOLEAN NOT NULL,
  scoped BOOLEAN NOT NULL,
  front_door VARCHAR(60),
  backend VARCHAR(120),
  resident BOOLEAN,
  seen TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  FOREIGN KEY(agent_id) REFERENCES agent (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);
CREATE INDEX ix_engine_state_agent_id ON engine_state (agent_id);
CREATE TABLE usage_hour (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  engine VARCHAR(60) NOT NULL,
  agent VARCHAR(60) NOT NULL,
  hour TIMESTAMP WITH TIME ZONE NOT NULL,
  requests INTEGER NOT NULL,
  tokens_in BIGINT NOT NULL,
  tokens_out BIGINT NOT NULL,
  seconds_loaded INTEGER NOT NULL,
  estimated BOOLEAN NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (artifact_id, engine, agent, hour),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);
CREATE INDEX ix_usage_hour_hour ON usage_hour (hour);
CREATE INDEX ix_usage_hour_artifact_id ON usage_hour (artifact_id);
CREATE TABLE found_model (
  id SERIAL NOT NULL,
  tier_id INTEGER NOT NULL,
  path VARCHAR(500) NOT NULL,
  key VARCHAR(40) NOT NULL,
  layout VARCHAR(20) NOT NULL,
  format VARCHAR(20) NOT NULL,
  quantization VARCHAR(40),
  repo VARCHAR(200),
  revision VARCHAR(64),
  files JSON NOT NULL,
  extras JSON NOT NULL,
  hint JSON,
  total_bytes BIGINT NOT NULL,
  state VARCHAR(20) NOT NULL,
  candidates JSON,
  artifact_id INTEGER,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  hashes JSON,
  hash_check JSON,
  import_error VARCHAR(500),
  PRIMARY KEY (id),
  UNIQUE (tier_id, path, key),
  FOREIGN KEY(tier_id) REFERENCES tier (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);

CREATE TYPE dependencykind AS ENUM ('draft', 'projector', 'tokenizer', 'adapter', 'other');
CREATE TYPE copystate AS ENUM ('verified', 'transferring', 'partial', 'missing');
CREATE TYPE jobstate AS ENUM ('proposed', 'queued', 'running', 'done', 'failed', 'cancelled');
CREATE TABLE tier (
  id SERIAL NOT NULL,
  name VARCHAR(40) NOT NULL,
  level INTEGER NOT NULL,
  role VARCHAR(20) NOT NULL,
  host VARCHAR(100) NOT NULL,
  root VARCHAR(500) NOT NULL,
  budget_gb FLOAT,
  high_water FLOAT NOT NULL,
  low_water FLOAT NOT NULL,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  CONSTRAINT ck_tier_level CHECK (level BETWEEN 1 AND 10),
  UNIQUE (name)
);
CREATE TABLE setting (
  key VARCHAR(60) NOT NULL,
  value JSON NOT NULL,
  updated TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (key)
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
  validation JSON,
  notes VARCHAR(2000),
  user_note TEXT,
  last_used TIMESTAMP WITH TIME ZONE,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (alias, revision),
  FOREIGN KEY(superseded_by_id) REFERENCES artifact (id),
  FOREIGN KEY(assigned_tier_id) REFERENCES tier (id)
);
CREATE UNIQUE INDEX uq_artifact_current_alias ON artifact (alias) WHERE superseded_by_id IS NULL;
CREATE INDEX ix_artifact_alias ON artifact (alias);
CREATE INDEX ix_artifact_repo ON artifact (repo);
CREATE TABLE scan (
  id SERIAL NOT NULL,
  tier_id INTEGER NOT NULL,
  state VARCHAR(20) NOT NULL,
  detail VARCHAR(500),
  found INTEGER NOT NULL,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  finished TIMESTAMP WITH TIME ZONE,
  PRIMARY KEY (id),
  FOREIGN KEY(tier_id) REFERENCES tier (id)
);
CREATE TABLE artifact_file (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  path VARCHAR(500) NOT NULL,
  size BIGINT NOT NULL,
  sha256 VARCHAR(64),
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
  engine VARCHAR(40) NOT NULL,
  name VARCHAR(100) NOT NULL,
  artifact_id INTEGER,
  active BOOLEAN NOT NULL,
  settings JSON,
  PRIMARY KEY (id),
  UNIQUE (host, engine, name),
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
  PRIMARY KEY (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id),
  FOREIGN KEY(tier_id) REFERENCES tier (id),
  FOREIGN KEY(source_tier_id) REFERENCES tier (id)
);
CREATE INDEX ix_transfer_job_artifact_id ON transfer_job (artifact_id);
CREATE TABLE move_request (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  tier_id INTEGER NOT NULL,
  source VARCHAR(20) NOT NULL,
  assign BOOLEAN NOT NULL,
  remove_hotter BOOLEAN NOT NULL,
  state VARCHAR(20) NOT NULL,
  note VARCHAR(300),
  detail VARCHAR(300),
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  finished TIMESTAMP WITH TIME ZONE,
  PRIMARY KEY (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id),
  FOREIGN KEY(tier_id) REFERENCES tier (id)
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
  total_bytes BIGINT NOT NULL,
  state VARCHAR(20) NOT NULL,
  candidates JSON,
  artifact_id INTEGER,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (tier_id, path, key),
  FOREIGN KEY(tier_id) REFERENCES tier (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);

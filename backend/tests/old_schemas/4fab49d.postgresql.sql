CREATE TYPE storagepolicy AS ENUM ('pinned', 'cached', 'nas-only', 'archived');
CREATE TYPE dependencykind AS ENUM ('draft', 'projector', 'tokenizer', 'adapter', 'other');
CREATE TYPE copystate AS ENUM ('verified', 'transferring', 'partial', 'missing');
CREATE TABLE tier (
  id SERIAL NOT NULL,
  name VARCHAR(40) NOT NULL,
  level INTEGER NOT NULL,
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
  storage_policy storagepolicy NOT NULL,
  protected BOOLEAN NOT NULL,
  preferred_tier_id INTEGER,
  validation JSON,
  notes VARCHAR(2000),
  last_used TIMESTAMP WITH TIME ZONE,
  created TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (alias, revision),
  FOREIGN KEY(superseded_by_id) REFERENCES artifact (id),
  FOREIGN KEY(preferred_tier_id) REFERENCES tier (id) ON DELETE SET NULL
);
CREATE INDEX ix_artifact_alias ON artifact (alias);
CREATE INDEX ix_artifact_repo ON artifact (repo);
CREATE UNIQUE INDEX uq_artifact_current_alias ON artifact (alias) WHERE superseded_by_id IS NULL;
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
CREATE TABLE usage_event (
  id SERIAL NOT NULL,
  artifact_id INTEGER NOT NULL,
  engine VARCHAR(40) NOT NULL,
  at TIMESTAMP WITH TIME ZONE NOT NULL,
  PRIMARY KEY (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);
CREATE INDEX ix_usage_event_artifact_id ON usage_event (artifact_id);

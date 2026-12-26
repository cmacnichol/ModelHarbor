CREATE TABLE tier (
  id INTEGER NOT NULL,
  name VARCHAR(40) NOT NULL,
  level INTEGER NOT NULL,
  host VARCHAR(100) NOT NULL,
  root VARCHAR(500) NOT NULL,
  budget_gb FLOAT,
  high_water FLOAT NOT NULL,
  low_water FLOAT NOT NULL,
  created DATETIME NOT NULL,
  PRIMARY KEY (id),
  CONSTRAINT ck_tier_level CHECK (level BETWEEN 1 AND 10),
  UNIQUE (name)
);
CREATE TABLE artifact (
  id INTEGER NOT NULL,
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
  storage_policy VARCHAR(8) NOT NULL,
  protected BOOLEAN NOT NULL,
  preferred_tier_id INTEGER,
  validation JSON,
  notes VARCHAR(2000),
  last_used DATETIME,
  created DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (alias, revision),
  FOREIGN KEY(superseded_by_id) REFERENCES artifact (id),
  FOREIGN KEY(preferred_tier_id) REFERENCES tier (id) ON DELETE SET NULL
);
CREATE INDEX ix_artifact_alias ON artifact (alias);
CREATE INDEX ix_artifact_repo ON artifact (repo);
CREATE UNIQUE INDEX uq_artifact_current_alias ON artifact (alias) WHERE superseded_by_id IS NULL;
CREATE TABLE artifact_file (
  id INTEGER NOT NULL,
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
  id INTEGER NOT NULL,
  artifact_id INTEGER NOT NULL,
  requires_id INTEGER NOT NULL,
  kind VARCHAR(9) NOT NULL,
  PRIMARY KEY (id),
  UNIQUE (artifact_id, requires_id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id),
  FOREIGN KEY(requires_id) REFERENCES artifact (id)
);
CREATE TABLE copy (
  id INTEGER NOT NULL,
  artifact_id INTEGER NOT NULL,
  tier_id INTEGER NOT NULL,
  path VARCHAR(500) NOT NULL,
  state VARCHAR(12) NOT NULL,
  bytes BIGINT,
  verified_at DATETIME,
  PRIMARY KEY (id),
  UNIQUE (artifact_id, tier_id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id),
  FOREIGN KEY(tier_id) REFERENCES tier (id)
);
CREATE TABLE workload (
  id INTEGER NOT NULL,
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
  id INTEGER NOT NULL,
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
  id INTEGER NOT NULL,
  artifact_id INTEGER NOT NULL,
  engine VARCHAR(40) NOT NULL,
  at DATETIME NOT NULL,
  PRIMARY KEY (id),
  FOREIGN KEY(artifact_id) REFERENCES artifact (id)
);
CREATE INDEX ix_usage_event_artifact_id ON usage_event (artifact_id);

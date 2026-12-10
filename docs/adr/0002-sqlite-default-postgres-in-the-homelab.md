# SQLite by default, PostgreSQL in the homelab deployment

ModelHarbor's Docker image must run standalone with no external services, but its database is authoritative (ADR 0001) and the homelab runs it as a service on a container cluster. We decided SQLite is the default (standalone image and test suite) and the homelab deployment points `database_url` at the existing PostgreSQL server; the test suite also runs once against a throwaway Postgres container so both stay supported. SQLite needs nothing extra and is enough for a single service process (agents write through the API, never to the database), while PostgreSQL in the homelab avoids SQLite's corruption risk on a network filesystem and reuses existing backups.

## Considered options

- **SQLite everywhere**, pinned to one cluster node with a local volume and file backups. Rejected for the homelab: it gives up rescheduling to another node and adds a backup job PostgreSQL already has.
- **PostgreSQL everywhere**, with a bundled database container for standalone use. Rejected: standalone users would need a second container for a few hundred rows.

## Consequences

- Code stays on portable SQLAlchemy; no SQLite- or Postgres-only SQL without a test on both.
- One service process writes to SQLite; scaling to several replicas requires PostgreSQL.

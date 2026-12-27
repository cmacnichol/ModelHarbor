# Separate permissions and an audit log for operations

ModelHarbor has one admin token, and one group whose members may sign in instead ([ADR 0008](../docs/adr/0008-the-service-signs-people-in.md)). It does not split permissions for engine refreshes, release requests or agent tokens, and it keeps no history of who used them.

## Why this is out of scope

ModelHarbor is run by one person for one self-hosted setup. Split permissions only help when different people, or clients with different trust, administer the same service. Agents already have tokens of their own, limited to their host's work, and MCP clients have a token of theirs.

The operations that most needed a record moved away. The front door owns workloads, loading and memory ([ADR 0007](../docs/adr/0007-the-front-door-owns-workloads.md)), and it has its own admin key.

What is left is mostly recorded already. Each transfer job says what was done to a model's files, on which tier, when, by which agent and with what result. An engine refresh changes no file.

A second administrator would be a reason to look at this again.

## Prior requests

- #233: "[MH02] Record engine and host operations and who may run them"

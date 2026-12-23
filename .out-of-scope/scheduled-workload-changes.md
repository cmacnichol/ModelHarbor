# Scheduled workload changes and performance-driven engine choice

ModelHarbor does not change what a workload points to on a schedule, and does not compare engines to recommend one.

## Why this is out of scope

Workloads, engine choice, engine profiles, loading and memory belong to the front door, Berth ([ADR 0007](../docs/adr/0007-the-front-door-owns-workloads.md)). ModelHarbor says which models exist and where their files are. It has no way to change a workload, and only reads the ones Berth reports so that it does not remove their files.

Performance is measured where requests pass, which is also Berth. ModelHarbor sees no request, so any comparison it made would rest on data it does not have.

A request for this belongs in [Berth's repository](https://github.com/cmacnichol/Berth). Automation rules for copies between tiers are something else, and are part of ModelHarbor.

## Prior requests

- #248: "[MH17] Evaluate scheduled changes and optional optimization"

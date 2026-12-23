# The front door owns workloads

[ADR 0006](0006-serving-moves-to-a-front-door.md) moved serving to a separate project, [Berth](https://github.com/cmacnichol/Berth), but kept workloads, engine choice and engine profiles in ModelHarbor. We decided that these belong to Berth too. ModelHarbor says which models exist and where their files are; the front door says how they are served. Decided on 2026-12-21. It replaces the workload, hook and gateway-sync parts of ADR 0006; the rest of that decision stands. Status is in [the plan](../plan.md#decisions).

**Status 2026-12-23:** ModelHarbor's own workload model is removed (issue 269). The in-use guard knows only the workloads the front door reports.

- **Berth owns** workloads, the choice of engine, each model's default engine and engine profile, and the UI that edits them. It also runs without ModelHarbor.
- **ModelHarbor owns** artifacts, locks, revisions, dependencies, copies, tiers, transfers and the guards. It is one of Berth's two sources of models, and the user turns it on in Berth.
- **ModelHarbor builds no workload editor**, stores no engine profiles for the front door and does not sync names to the LLM gateway. It may show Berth's workloads read-only, with a link to Berth.
- **Draft matching stays here.** Which drafts fit an artifact is a fact about the artifact. Whether a model is served with one, and which, is Berth's setting.
- **The hooks work by alias** ([hook contract](https://github.com/cmacnichol/Berth/blob/main/docs/hook-contract.md)). Inventory lists each artifact with its files, dependencies and every matching draft, and no workloads. Prepare takes an alias and, when drafting is wanted, one draft's alias. State adds every workload with the artifact and draft it uses. Release is unchanged.

## Protecting files without owning workloads

A workload still puts its artifact, the draft it uses and their dependencies in use. ModelHarbor learns of it from Berth's state, read by the host agent, instead of from its own table.

- A state without its list of workloads is unreadable, not empty. While Berth cannot be read, the last report keeps guarding.
- Before a serving copy is removed or replaced, the agent's fresh read ([host-agent.md](../host-agent.md), step 10) covers Berth's workloads as well as its loads. **If Berth does not answer, the job is released and nothing is removed.** For any other engine the fresh read passes over one that is not reachable and relies on its last report. That is not enough here, because a workload may have changed since.
  **Changed 2026-12-23 (issue 295):** another engine that does not answer now holds the job too, but only until a regular report says that it is down ([host-agent.md](../host-agent.md), step 10). A front door still holds it for as long as it does not answer.
- Remove model needs a report from Berth that is not stale. Without one it is refused with that reason, also when no serving copy exists.
- A workload names an alias, so it follows the alias to a newer revision. It guards the alias's current artifact. An older revision is guarded only while Berth has it loaded or loading; otherwise a workload would hold back every update of its model. **Hold revision** is how the user keeps a model at one commit.
- Taking Berth out of the agent's configuration is how the user says it is gone, as for any engine.

## Considered options

- **Keep workloads in ModelHarbor (ADR 0006).** Rejected: ModelHarbor does not know the host's engines, allowed settings or memory, so it would edit settings only Berth can check. Workloads could not change while ModelHarbor is down. Berth needs an editor of its own to be usable alone.
- **Edit in both and sync, or let the owner depend on whether ModelHarbor is connected.** Rejected: copies that can disagree, or two editors to maintain.
- **Merge Berth into ModelHarbor.** Rejected for the reasons in ADR 0006, and because Berth is meant to be usable alone. Its one real gain is that the guard could read workloads from the same database; the rules above cost a delayed removal instead.

## Consequences

- The guard depends on another service's report. When Berth is down, removals and replacements on the serving tier wait.
- The `workload` table was read by the guard until Berth's workloads were (#264). Its model and uses are now removed (issue 269). Startup drops no table, so an existing database keeps it, unread; dropping it is an optional manual step ([architecture.md](../architecture.md#the-old-workload-table)).
- The table's local-only flag goes with it. Keeping personal-use models off cloud routes is the LLM gateway's job; whether inventory should pass the mark on is open.
- Open issues that build workload editing, versioned assignments, reconciling them through the agent, or llama-swap mappings no longer apply. Those about engine observation, compatibility and exact revisions need a narrower scope.
- The provisioning repo's decision that ModelHarbor owns workload assignments has to be replaced there.
- With several inference hosts, each front door has its own workloads. ModelHarbor's part is a serving tier per host (issue 134).

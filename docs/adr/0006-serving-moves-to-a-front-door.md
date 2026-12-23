# Serving moves to a separate front door

**Changed 2026-12-21 by [ADR 0007](0007-the-front-door-owns-workloads.md):** workloads, engine choice, engine profiles and the gateway sync belong to the front door, and the hooks work by alias. Where the text below says otherwise, ADR 0007 wins.

ModelHarbor's long-term goal was for its host agent to answer model requests: llama-swap in front of engines started by a command, and a small proxy inside the agent ("the agent in the path") for engines that load models themselves. We decided instead that a separate project, [Berth](https://github.com/cmacnichol/Berth), is the **front door** on the inference host. It receives model requests, starts or loads the model, holds the request until it is ready, and decides which loaded models leave memory. ModelHarbor stays a model and storage manager and answers the front door's questions. Decided in a design session on 2026-12-18 and 2026-12-19. Nothing is built; see [the plan](../plan.md#decisions) for status and Berth's own design document for the front door's side.

- **ModelHarbor does not sit on the request path.** It starts no engine, holds no request and unloads nothing itself. A request for a loaded model reaches no ModelHarbor code.
- **llama-swap is no longer the plan.** The front door owns every engine it fronts. The `ready` command and the llama-swap adapter stay until the front door has served the inference host for a while, then both are removed.
- **The host agent answers two hooks** on the inference host, over loopback: **inventory** (every workload and alias that can be served, with its engine, engine profile, size and whether it is on the serving tier) and **prepare** (make one artifact and its dependencies ready on the serving tier, and answer with the file paths, progress or a refusal). Prepare reuses the make-ready logic built for llama-swap. The agent keeps the last workloads it was given, so inventory answers while the service is down.
- **Prepare is a move request from a new kind of requester, the front door,** with its own mode. It starts automatic. A request for a retired artifact is still refused.
- **The agent reads the front door's state** (loaded models, requests in flight, last request time) for the engines it fronts, and keeps its direct adapters for engines it does not. This feeds the in-use guard and the idle rule.
- **Release.** ModelHarbor may ask the front door to unload one artifact, only as part of an action the user started (applying an update, removing a model, retiring). No automation rule asks for a release to free a model that is in use. The front door may refuse; the action then waits.
  **Changed 2026-12-23 (issue 276):** a second use, for every removal or replacement on the serving tier, automatic ones included. Just before the files change, and only after a fresh read found nothing of that alias loaded, the agent asks for a release so that the front door stops using the paths it kept for it. It is not meant to unload anything ([host-agent.md](../host-agent.md#front-door-hooks)). The rule here used to say that no automation rule sends a release at all.
  The first use is built since issue 267; which actions count is in [tiering.md](../tiering.md#a-loaded-model-and-the-users-actions).
- **Workloads are managed in ModelHarbor.** A workload maps a name to one artifact, an engine and an **engine profile**, which now means the load settings the workload carries: named settings from a fixed list per engine kind, never free-text arguments. Each artifact has a default engine and default engine profile, used when a request names its alias. "One active profile per engine" is retired; what an engine is configured to serve on its own still counts for the in-use guard.
- **Engine definitions are not managed in ModelHarbor.** Each engine's kind, address, command template, allowed settings and memory pool are in the front door's host config, installed with the host.
- **The LLM gateway lists workloads only.** They are added there by hand at first; later, a "Sync to gateway" action that shows the changes and applies them on the user's click. Nothing syncs to the gateway automatically.
- **The playground** calls the front door by alias, so an artifact can be tried before a workload points to it. The assistant keeps using the LLM gateway.
- **Memory.** The front door keeps loaded models inside a declared budget, using the sizes from ModelHarbor's lock. **Resident** (an engine profile mark: never unloaded) is separate from pinned (a storage policy).

## Considered options

- **Build it into the host agent (the earlier plan).** Rejected: the agent runs long file jobs and changes often, and the request path should do neither. Inference would also stop when ModelHarbor's agent did.
- **Keep llama-swap, with the agent in front of self-loading engines.** Rejected: two components would decide what is in memory with no shared budget, llama-swap cannot hold a request in front of an engine it did not start, and it has no call-out before a load.
- **The LLM gateway alone.** Rejected: it does not know what is loaded and cannot hold a request while a model loads.
- **An existing project.** A survey on 2026-12-18 (documentation only) found none that combines a memory budget across self-loading engines with a call-out to a catalog before a load.

## Consequences

- A second repository and a second service on the inference host, with its own keys and firewall rule. The provisioning repo's choice of llama-swap as the front door has to be replaced there.
- The plan's rule "ModelHarbor does not route client traffic" holds again without exception.
- ModelHarbor needs: the two hooks and a workload cache in the agent, a front-door state adapter, the front door as a move-request requester, workload pages, and default engine and engine profile per artifact.
- The stored record of what agents observed each engine serving is no longer an "engine profile" and needs a new name when that code is next touched.
- `CONTEXT.md` (Engine, Engine instance, Engine profile, Resident, Front door, In use, Move request, Workload), [host-agent.md](../host-agent.md) and [plan.md](../plan.md) follow this decision.

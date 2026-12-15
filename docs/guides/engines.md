# Supported engines

ModelHarbor never starts, stops or polls an engine itself. An agent on the engine's host reads it over localhost and reports what it has loaded; that report feeds the in-use guard, the usage counts and the [Engines page](usage.md#engines). An engine nobody lists is invisible, and a model it has loaded is not protected from removal.

## Listing an engine

- **On a host agent**: an entry under `engines:` in that host's `agent.yml` (template: [deploy/agent/agent.example.yml](../../deploy/agent/agent.example.yml)).
- **On the service's own machine**: an entry under `engines` in `harbor.yml`, read by the local agent. The keys are the same; see `engines[]` in the [configuration reference](../reference/config.md#engines).

Each entry names the engine, its `type` (below), the `url` the agent reads, and optionally `loads`, `profile`, `models`, `key_env`, `config` and `ui_url`. What `loads` means, how a loaded model is matched to an artifact, and the fail-safe rules: [host-agent.md](../host-agent.md), step 10 ("Engine monitoring"). An admin key is never written in the file: `key_env` names the environment variable on the agent's host that holds it.

For a `llama-swap` entry, `modelharbor-agent check` makes the same calls the agent does and says what it found ([command line](../reference/cli.md#modelharbor-agent-check)).

## Engine types

Which endpoint each type reads, and whether that was checked against a live engine, is in the table in [host-agent.md](../host-agent.md), step 10. Most adapters were built from documentation and have not read a live engine yet; that table says which.

| `type` | What the entry needs besides `name`, `type` and `url` |
|---|---|
| `llama-server` | Nothing for one model started with `-m`; the same type covers router mode |
| `llama-swap` | `key_env` when llama-swap asks for a key (a key that may read only its two status endpoints is enough); `config`, its config file, when its status does not carry each model's `cmd`. Starting models through `ready`: [llama-swap](llama-swap.md) |
| `lm-studio` | `models`, mapping LM Studio's model ids to tier-relative folders, for a model whose path it does not give: [host-agent.md](../host-agent.md), "LM Studio on macOS" |
| `omlx` | `key_env` for its main key; `models` as for LM Studio when an id is not enough: [host-agent.md](../host-agent.md), "oMLX on macOS" |
| `splash` | `profile`, the profile file the process was started with, since Splash reports no loaded state |

An engine of another type is not read. Engines that load any model on request and engines that serve the one model they started with are both supported; `loads` says which an entry is when the type's default does not fit.

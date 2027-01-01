# Supported engines

ModelHarbor never starts, stops or polls an engine itself. An agent on the engine's host reads it over localhost and reports what it has loaded; that report feeds the in-use guard, the usage counts and the [Engines page](usage.md#engines). An engine nobody lists is invisible, and a model it has loaded is not protected from removal.

While no engine is listed for the serving tier, ModelHarbor cannot know what is loaded there. The Engines page then warns and says what to add, and the Library shows the use of a model there as **Not known** instead of **Not in use**. Removals and automatic demotions still go ahead, so list the engines, or the front door, first. When exactly this applies: [host-agent.md](../host-agent.md#unwatched-serving-tier).

## Listing an engine

- **On a host agent**: an entry under `engines:` in that host's `agent.yml` (template: [deploy/agent/agent.example.yml](../../deploy/agent/agent.example.yml)).
- **On the service's own machine**: an entry under `engines` in `harbor.yml`, read by the local agent. The keys are the same; see `engines[]` in the [configuration reference](../reference/config.md#engines).

Each entry names the engine, its `type` (below), the `url` the agent reads, and optionally `loads`, `profile`, `models`, `model_dir`, `key_env`, `config`, `ui_url`, `front_door`, `client_url` and `restrictions`. What `loads` means, how a loaded model is matched to an artifact, and the fail-safe rules: [host-agent.md](../host-agent.md), step 10 ("Engine monitoring"). An admin key is never written in the file: `key_env` names the environment variable on the agent's host that holds it.

`ui_url` is optional on every engine, Berth included: the address of its web UI as you open it in a browser. The Engines page then links to it (**Open web UI**). For Berth that is its `public_url`, or else its `listen` address, not the hook address in `url`.

`client_url` and `restrictions` are where clients send requests and who may, shown under **Clients use**. An engine behind Berth is shown with those of Berth's entry, so give them there.

An engine behind Berth needs no entry from Berth `1.0.0rc2` on. What you lose without one, and when to keep it: [Integration with Berth](berth.md#add-berth-as-an-engine).

For a `llama-swap` entry, `modelharbor-agent check` makes the same calls the agent does and says what it found ([command line](../reference/cli.md#modelharbor-agent-check)).

## Engine types

See step 10 of the [host agent specification](../host-agent.md) for the endpoints each adapter reads and the scope of live testing.

| `type` | What the entry needs besides `name`, `type` and `url` |
|---|---|
| `berth` | The front door. `url` is its hook address and `key_env` names the token both sides share. Add it only once Berth runs: until it answers, nothing on the serving tier is removed or replaced ([front door hooks](../host-agent.md#front-door-hooks)) |
| `llama-server` | Nothing for one model started with `-m`; the same type covers router mode. `key_env` when started with `--api-key`. Start it with `--metrics`, or its use is not counted: [host-agent.md](../host-agent.md), step 10 |
| `llama-swap` | `key_env` when llama-swap asks for a key (see the [monitoring key permissions](../host-agent.md) for the two status endpoints and the operator grant); `config`, its config file, when its status does not carry each model's `cmd`. Starting models through `ready`: [llama-swap](llama-swap.md) |
| `lm-studio` | `models`, mapping LM Studio's model ids to tier-relative folders, for a model whose path it does not give: [host-agent.md](../host-agent.md), "LM Studio on macOS" |
| `omlx` | `key_env` for its main key; `models` as for LM Studio when an id is not enough: [host-agent.md](../host-agent.md), "oMLX on macOS". An entry for one behind Berth needs `front_door`, or ModelHarbor goes on refreshing it and can unload what Berth is using: [oMLX behind Berth](../host-agent.md#omlx-behind-berth) |
| `splash` | `profile`, the profile file the process was started with, since Splash reports no loaded state |
| `basalt` | Nothing when started with `--model-path` and an absolute folder; `models`, mapping the repository name, when started with `--model`, also together with `--model-path`; `key_env` when it asks for a key |
| `mlx-serve` | Only for a server that Berth does not start. `model_dir`, the folder it was given as `--model-dir`; `key_env` when it asks for a key. Start it with `--metrics`, or its use is not counted: [host-agent.md](../host-agent.md), step 10 |

An engine of another type is not read. Engines that load any model on request and engines that serve the one model they started with are both supported; `loads` says which an entry is when the type's default does not fit.

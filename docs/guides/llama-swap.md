# Using ModelHarbor with llama-swap

[llama-swap](https://github.com/mostlygeek/llama-swap) starts an engine for a model when a request names it. With `modelharbor-agent ready` as the start command, a request for a model that is not yet on the serving tier asks ModelHarbor to copy it there, waits while the copy runs, and then starts the engine. llama-swap is also an engine an agent can watch, so ModelHarbor sees what it has loaded.

What `ready` does, step by step, its exit codes and what happens when llama-swap stops are owned by [host-agent.md](../host-agent.md), "Making a model ready for llama-swap". Its options: [`modelharbor-agent ready`](../reference/cli.md#modelharbor-agent-ready).

## Setting it up

1. **Run the agent daemon** on the inference host (`modelharbor-agent run --execute`, as a service: [deploy/agent/README.md](../../deploy/agent/README.md)), with `ready_listen` set to a loopback address in its `agent.yml` ([agent.example.yml](../../deploy/agent/agent.example.yml)). `ready` talks only to this daemon; it never holds the agent's token.
2. **Wrap each model's `cmd`** in llama-swap's config with `modelharbor-agent ready <alias> --port ${PORT} -- <the engine command>`. The alias is the model's alias in the Library. `--port ${PORT}` lets `ready` answer llama-swap's health checks while it waits, which keeps llama-swap from giving up while a large copy runs. The example entry is in [host-agent.md](../host-agent.md), "Existing products as the man in the middle".
3. **Decide who approves.** `ready` makes a one-time move request with source `agent`. On the Settings page, under **Move requests**, the mode for agent requests says whether it is approved at once or waits for you ([tiering.md](../tiering.md), "Move requests"). While it waits for you, `ready` keeps waiting and says so in its health answer.
4. **Make room automatically, if you want it.** A promotion removes other models from the serving tier only when the `pressure` rule is automatic (Settings, **Automation**; [tiering.md](../tiering.md), "Automation").
5. **Let an agent watch llama-swap** with an `engines:` entry of type `llama-swap`, so a model it has loaded is in use and its copy is not removed: [Supported engines](engines.md).

## When it will not start a model

`ready` ends without starting the engine when the request is refused or the move is blocked: an unknown alias, a model assigned to another tier, retired or removed, a dependency of other models, agent requests turned off, or a guard that blocks the copy. The reason is on its standard error; a move request that was accepted is listed in the Library with its phase and reason while it is open. The full list is the exit-code table in [host-agent.md](../host-agent.md).

## What is not verified

The runs and checks so far, and what still waits for the real hosts, are listed in [host-agent.md](../host-agent.md) (the end of "Making a model ready for llama-swap") and the [plan](../plan.md), open question 7.

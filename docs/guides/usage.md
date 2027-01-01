# Using ModelHarbor

The UI has six pages, linked in the navigation bar. Each section below says what the page is for and where its rules are written down. The same actions are open to scripts through the [HTTP API](../reference/http-api.md), and the reads and requests to MCP clients through the [MCP tools](../reference/mcp-tools.md).

Where the service [signs people in](../../README.md#sign-in), **Sign in** is at the end of the navigation bar, and until then you can look but not change anything. Otherwise, when the service has an admin token, the UI asks for it the first time an action needs it ([plan](../plan.md), "Known gaps", "Access control").

## Discover

Search Hugging Face, open a model's page, pick a variant and download it.

- Search, model families, the model page and the fit badge: [model-browser.md](../model-browser.md) ("Model families", "Model detail page", "Fit badge").
- **Download** writes the registry entry, locks the commit and queues a download job to the tier you choose. The click is the approval for that one download: [model-browser.md](../model-browser.md), "Download". A held model offers **Add as a new alias** instead: [tiering.md](../tiering.md), "Held revisions".
- The fit badge reads the memory budget set on the Settings page.
- **Measured speed** shows the latest results of [ModelKnots](https://github.com/cmacnichol/ModelKnots) for the model, with links to them. The box is there when `harbor.yml` has the address of one ([config reference](../reference/config.md)). Its tests are left out of the usage counts: [host-agent.md](../host-agent.md), step 11.

## Library

Select a model to see its copies, usage, dependencies, note and tags in the inspector. **Model card** opens its page in Discover at the card. On small screens the inspector opens below the list. Switch to its **Transfers** tab to monitor activity without leaving the catalog: it lists and counts the selected model's transfers. **N active** above the list shows every model's there instead.

- **Assign** a model to a tier, or leave it automatic. The assignment approves the transfers it needs: [tiering.md](../tiering.md), "Assignment and transfer jobs".
- **Protected**, **Hold revision** and the **note** are yours alone to set: [tiering.md](../tiering.md), "Held revisions"; [CONTEXT.md](../../CONTEXT.md), **Protected** (under Storage policy) and **Note**.
- **Engines** in the inspector: set each engine type to **Not set**, **Allowed** or **Denied**. The front door chooses between several Allowed types: [host-agent.md](../host-agent.md), "Engine support".
- **Tags** are your own labels for grouping models: add them in the inspector, click one to filter by it, and rename or delete one everywhere under **Filters → Tags**: [model-browser.md](../model-browser.md), "Tags".
- **Updates**: [model-browser.md](../model-browser.md), "Updates in the Library", and [tiering.md](../tiering.md), "Updates".
- **Filters** and **sorting**, by size for example: [model-browser.md](../model-browser.md), "Filtering the Library".
- **Remove model** deletes every copy after you type the alias: [tiering.md](../tiering.md), "Removing a model".
- **Found models** are files a scan found on a tier that no copy covers; import or ignore them: [tiering.md](../tiering.md), "Importing models already on a tier".

## Transfers

**Started** shows when an agent first claimed the transfer job. **Finished** shows when it completed, failed or was cancelled. Times are in UTC. A retry keeps the original start and clears the finish until the job ends again. Unknown times are omitted.

A transfer that fails for a temporary reason, such as a network error or a busy source, is tried again by itself up to 3 times; the page says when. **Retry now** does not wait, and **Cancel** gives it up. See [tiering.md](../tiering.md#automatic-retries).

The sidebar count combines proposed jobs and pending move requests. **Needs approval** keeps their controls separate. Bulk approval and dismissal apply only to selected proposed jobs. Open **Transfers** to review requests, track progress, cancel eligible jobs or retry failures. The page shows every job that waits for you or for an agent (proposed, queued, running, cancelling or failed), however old, the latest 30 that are done or cancelled, every open move request and current waits. A failed job that a newer job for the same operation, model and tier replaced leaves the page with the finished ones. See [tiering.md](../tiering.md), “Automation” and “Move requests”.

**Statistics**, at the end of the page, shows for a period you choose how many transfers were done and failed, their size, and their median duration and speed, per operation and pair of tiers. What each figure covers: [tiering.md](../tiering.md#transfer-statistics).

## Tiers

The storage tiers, hottest first: add, rename, re-level or remove a tier, set its budget and water marks, choose its agent, and tick **Local agent** for a tier the service itself works on.

- What a tier is, its roles and its budget: [tiering.md](../tiering.md), "Tiers and budgets", and the archive sections after it.
- The folder and the root on each machine: [host-agent.md](../host-agent.md), "Tier paths".
- Drive space and its warnings: [tiering.md](../tiering.md), "Drive space".
- **Storage replaced…**, for a drive or share that was replaced or erased, marks the copies there missing so that the models are put back. It shows first what is lost and what is copied back: [tiering.md](../tiering.md#storage-that-was-replaced).
- **Evaluate a trigger** shows the proposal the policy engine makes now, and changes nothing: [tiering.md](../tiering.md), "Rules" and "Guards".
- Seeding tiers from `harbor.yml`: the `tiers[]` keys in the [configuration reference](../reference/config.md#tiers).

## Agents

The local agent and every host agent: their state, version and commit, tiers, access and engines, and an **Install an agent** panel.

- The page itself: [host-agent.md](../host-agent.md), "Agents page".
- Installing and running an agent on macOS, Windows or Linux: [deploy/agent/README.md](../../deploy/agent/README.md). Its command line: [`modelharbor-agent`](../reference/cli.md#modelharbor-agent).
- How a tier picks the agent that does its file work: [host-agent.md](../host-agent.md), "Each tier chooses its agent".

## Engines

The inference engines the agents watch, grouped by host, with what each has loaded, what it supports and where clients may reach it. For a pending oMLX refresh, **Refresh now** asks for confirmation before unloading all loaded models.

- The page: [host-agent.md](../host-agent.md), "Engines page".
- Which engines are supported and how to list one: [Supported engines](engines.md).

## Settings

- **Automation**: the mode of each automation rule (off, propose, automatic), the housekeeping window and the update check interval: [tiering.md](../tiering.md), "Automation" and "Update check".
- **Move requests**: for each kind of requester (the UI, an API client, an agent, an MCP client), whether a request is approved at once or waits for you: [tiering.md](../tiering.md), "Move requests".
- **Inference host memory**: the memory budget the fit badge reads: [model-browser.md](../model-browser.md), "Fit badge".
- **Assistant provider**: where the assistant's LLM calls go: [architecture.md](../architecture.md), "The assistant's provider".
- **Release check**: once a week, look for a newer ModelHarbor and show a notice in the sidebar; off by default: [architecture.md](../architecture.md), "Release check".
- **MCP clients and the assistant**: whether notes and tags reach MCP clients and the assistant, and whether MCP clients may report usage: [tiering.md](../tiering.md), "Move requests".

A value saved here overrides `harbor.yml` until you reset it ([ADR 0005](../adr/0005-ui-settings-override-harbor-yml.md)). The file's keys and defaults: [configuration reference](../reference/config.md).

## MCP clients

`modelharbor-mcp` lets an MCP client (usually a model) read the library, tiers, agents, engines, workloads, jobs, transfer statistics, the automation modes, the Evaluate proposal and the model source, ask for a move, automatic placement or a download, withdraw a request made over MCP that still waits, set which engine types a model works with, write notes and tags, set **Hold revision** and **Protected** (it cannot clear them), link a codec or voice file to a speech model and check for updates. A request from it waits for your approval: a move or automatic-placement request by default, and a download request always. No tool removes a model or a copy, or approves a transfer.

- Starting it and its options: [`modelharbor-mcp`](../reference/cli.md#modelharbor-mcp).
- Its tools: [MCP tools](../reference/mcp-tools.md).
- Tokens, access and the rules for its requests: [tiering.md](../tiering.md), "Move requests".

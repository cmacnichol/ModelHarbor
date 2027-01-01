# Integration with Berth

[Berth](https://github.com/cmacnichol/Berth) is the front door ModelHarbor is built against: clients send model requests to it, and it loads and forwards them. ModelHarbor owns the model files, Berth owns the workloads ([ADR 0007](../adr/0007-the-front-door-owns-workloads.md)).

This guide has ModelHarbor's side of the link. The order of all the steps, Berth's side, checking the link and what to do when it does not work are in Berth's [Integration with ModelHarbor](https://github.com/cmacnichol/Berth/blob/main/docs/integration.md). How the hooks behave is in [host-agent.md](../host-agent.md#front-door-hooks).

## What is connected

The **host agent** on the inference host is the whole of ModelHarbor's side. It and Berth talk over loopback, with one token they share. The service needs no setting and no network path to Berth.

| Call | Direction | Listens |
|---|---|---|
| Inventory, prepare | Berth asks ModelHarbor | The agent, `ready_listen` |
| State, release | ModelHarbor asks Berth | Berth, its hook address |

## Set up the agent

Needs a host agent that maps the serving tier and runs with `run --execute` ([running the agent](../../deploy/agent/README.md)). Without `--execute` it does not listen.

1. Make one long random token: printable ASCII, no spaces. It is not the agent's token.
2. Add it to the agent's `agent.env`: `MODELHARBOR_BERTH_TOKEN=<token>`.
3. Add to `agent.yml`, with a free loopback port:

   ```yaml
   ready_listen: 127.0.0.1:8770
   ```

4. Restart the agent once it is idle.
5. Set up Berth's side: the same token, this address and the catalog as its model source ([Berth's steps](https://github.com/cmacnichol/Berth/blob/main/docs/integration.md#set-it-up)).

## Add Berth as an engine

Do this only once Berth runs with the catalog source. **From the moment the entry is there, nothing on the serving tier is removed or replaced until Berth answers.**

Add to `agent.yml` and restart the agent:

```yaml
engines:
  - name: berth
    type: berth
    url: http://127.0.0.1:8767          # Berth's hook address, not the one clients use
    key_env: MODELHARBOR_BERTH_TOKEN
    ui_url: https://berth.example.lan/  # optional: Berth's web UI
    client_url: https://berth.example.lan/v1  # optional: where clients reach Berth
```

From Berth `1.0.0rc2` on, the engines Berth sends requests to need no entry of their own: Berth reports them. Without one, ModelHarbor has no token counts for them and does not see which folders oMLX lists ([details](../host-agent.md#front-door-hooks), "Engines behind Berth"). If you keep an entry, or Berth is older, give it `front_door: berth`. An oMLX needs that ([why](../host-agent.md#omlx-behind-berth)).

## Settings and models

- **Settings, requester modes, Front door:** whether a copy that Berth asks for runs at once, the default, or waits for approval.
- **Library, engine types:** setting one to **Allowed** tells Berth which engine to use for a model ([engine support](../host-agent.md#engine-support)).
- A model is offered to Berth once it has a verified copy that may be on the serving tier ([what is left out](../host-agent.md#front-door-hooks)).

## Check it

On the **Engines** page, `berth` is reachable, its report time advances, and it lists Berth's engines and workloads. Under **Engines** it says so when Berth or the agent is too old to report them. Berth's side of the check is in [its guide](https://github.com/cmacnichol/Berth/blob/main/docs/integration.md#check-the-link).

# Running the host agent as a service

A host agent (`modelharbor-agent`) does the file work for the tiers on its machine: downloads, copies, removals, and reading the engines there. It only connects out to ModelHarbor. Design: [docs/host-agent.md](../../docs/host-agent.md).

| OS | Service | Files |
|---|---|---|
| macOS (inference host), first | LaunchDaemon | [macos/](macos/README.md) |
| Windows (download host), second | Scheduled task | [windows/](windows/README.md) |
| Linux, third | systemd unit | [linux/](linux/README.md) |

[`agent.example.yml`](agent.example.yml) has a configuration example for each.

The Agents page has an **Install an agent** panel with the first command for each OS, links to these pages and an `agent.yml` to start from ([docs/host-agent.md](../../docs/host-agent.md), "Agents page"); the steps below stay the owner of the details.

## Steps on every OS

1. **Add the agent** on the Agents page. Its token is shown once: keep it for step 3.
2. **Install the command**: `uv tool install` of the backend package, as the OS page says. It gives `modelharbor-agent`.
3. **Write `agent.env`**, readable only by the service account (mode 600, or an ACL on Windows): `MODELHARBOR_AGENT_TOKEN=...`, plus `HF_TOKEN=...` and engine admin keys as needed. The service definition names this file in `MODELHARBOR_AGENT_TOKEN_FILE`; no token is ever in `agent.yml`, on a command line, or in the service definition.
4. **Write `agent.yml`**: the service's https address, the agent's name, each tier's **root** on this machine, and any engines to watch. A root is a local folder or the mount point of a share; the service adds the tier's folder (`models` by default), so never name the model folder itself. Shares are mounted by the administrator for the whole system, as the OS page says; the agent never mounts one.

   | OS | Default location |
   |---|---|
   | macOS | `/Library/Application Support/ModelHarbor/agent.yml` |
   | Windows | `%ProgramData%\ModelHarbor\agent.yml` |
   | Linux | `/etc/modelharbor/agent.yml` |

   `MODELHARBOR_AGENT_CONFIG` overrides it.

   **Engine monitoring requires an explicit list.** The starter file on the Agents page has a commented example. If you leave `engines` out on the host with the serving tier, the agent can be active and report every tier while ModelHarbor does not know which models are loaded. The Engines page and `check` then warn, and the Library shows the use of those models as not known. Removals and automatic demotions still go ahead ([unwatched serving tier](../../docs/host-agent.md#unwatched-serving-tier)).

   For oMLX, add this entry at the top level of `agent.yml`, or append the list item to an existing `engines` list. Use the address the engine actually listens on. Loopback works only if the engine accepts connections there.

   ```yaml
   engines:
     - name: omlx
       type: omlx
       url: http://192.0.2.10:8001
       loads: itself
       key_env: OMLX_ADMIN_KEY
       ui_url: http://192.0.2.10:8001/admin
   ```

   Set `OMLX_ADMIN_KEY` in the service account's protected `agent.env`. The optional `ui_url` is the link opened by the user's browser. Every engine entry takes `ui_url`, Berth's too. See [agent.example.yml](agent.example.yml) for other engines.
5. **Check** as the service account, the way the OS page shows: `modelharbor-agent check`. It prints the token's source, whether the service answers, and one block per tier: root, folder, model folder, mount, state, free space, read, read-only and write. On each reached tier that is not read-only it writes a probe (`.modelharbor-probe-<agent name>`, created and deleted in the model folder); that is the only change it makes. Exit code 0 is the test of a correct install; 1 means a check failed, and the output says which. A line that starts with `warning:` about engines does not fail it. Run it as the service account, a standard account, never as yourself or an administrator: what your own login can open proves nothing about the service.
6. **Write each tier's marker**: `modelharbor-agent init-tier <name>` (dry run), then `init-tier <name> --execute`, then `check` again. A tier is used only once its marker matches. A tier is one storage location: several agents map a tier only when it is the same share, and a disk of its own on another host is another tier. So `init-tier` refuses to write a second marker for a tier whose marker was written already; `--replace` overrides that, only for storage that was replaced or an empty tier whose marker was deleted.
7. **Choose the agent** for each of those tiers on the Tiers page (File work by), with the local agent as fallback if wanted.
8. **Start the service**. The Agents page shows the agent active within one ping interval.

   After changing either file on an existing installation, wait until the agent is idle and restart the agent service. On the [Engines page](../../docs/host-agent.md#engines-page), check that the engine is listed as `reachable` and that its report time advances. If the host is missing, check which configuration file the service reads. For `not reachable`, check the listening address and credentials. For a loaded model, confirm the matching Library artifact is marked in use.

Every mutating command is dry-run unless given `--execute` (`-Execute` for the Windows installer). The service account must be able to write each tier's model folder (read it, for a `read_only` tier); ModelHarbor sets no permissions.

## Upgrading

Upgrade the service and its agents together: the service refuses an agent below protocol 5. On each host, `uv tool upgrade modelharbor` (as the OS page shows), then restart the service. The Agents page flags an agent that needs an upgrade, and shows the version and commit the restarted agent runs; `modelharbor-agent --version` says it for the installed command. `uv tool upgrade` can print "Nothing to upgrade" although it installed a newer commit of the same version, so go by the commit. Which agents work with which service: [docs/releasing.md](../../docs/releasing.md#which-agents-work-with-which-service).

From an agent before protocol 5: each tier's value in `agent.yml` becomes its root, so remove the trailing tier folder (`/opt/ai/models` becomes `/opt/ai`). Until then the agent reports the tier not present and says so. Then run `check`.

# Running the host agent as a service

A host agent (`modelharbor-agent`) does the file work for the tiers on its machine: downloads, copies, removals, and reading the engines there. It only connects out to ModelHarbor. Design: [docs/host-agent.md](../../docs/host-agent.md).

| OS | Service | Files |
|---|---|---|
| macOS (inference host), first | LaunchDaemon | [macos/](macos/README.md) |
| Windows (download host), second | Scheduled task | [windows/](windows/README.md) |
| Linux, third | systemd unit | [linux/](linux/README.md) |

[`agent.example.yml`](agent.example.yml) has a configuration example for each.

## Steps on every OS

1. **Add the agent** on the Agents page. Its token is shown once: keep it for step 3.
2. **Install the command**: `uv tool install` of the backend package, as the OS page says. It gives `modelharbor-agent`.
3. **Write `agent.env`**, readable only by the service account (mode 600, or an ACL on Windows): `MODELHARBOR_AGENT_TOKEN=...`, plus `HF_TOKEN=...` and engine admin keys as needed. The service definition names this file in `MODELHARBOR_AGENT_TOKEN_FILE`; no token is ever in `agent.yml`, on a command line, or in the service definition.
4. **Write `agent.yml`**: the service's https address, the agent's name, each tier's path on this machine, and any engines to watch.

   | OS | Default location |
   |---|---|
   | macOS | `/Library/Application Support/ModelHarbor/agent.yml` |
   | Windows | `%ProgramData%\ModelHarbor\agent.yml` |
   | Linux | `/etc/modelharbor/agent.yml` |

   `MODELHARBOR_AGENT_CONFIG` overrides it.
5. **Check** as the service account: `modelharbor-agent check`. It changes nothing; it shows each tier as present and reached or not, free space, where the token came from, and whether the service answers.
6. **Write each tier's marker**: `modelharbor-agent init-tier <name>` (dry run), then `init-tier <name> --execute`. A tier is used only once its marker matches.
7. **Choose the agent** for each of those tiers on the Tiers page (File work by), with the local agent as fallback if wanted.
8. **Start the service**. The Agents page shows the agent active within one ping interval.

Every mutating command is dry-run unless given `--execute` (`-Execute` for the Windows installer). The service account must be able to open every tier path; ModelHarbor sets no permissions.

To upgrade: `uv tool upgrade modelharbor` on the host, then restart the service. The Agents page flags an agent that needs an upgrade.

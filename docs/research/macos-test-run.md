# macOS test run (issue 94): what was found

Run on an Apple silicon Mac (macOS 27.2, commit 9b3192c) against the test plan in issue 92. Results per check are in issue 94; this note keeps the facts that shape the design, so they are in one place. Names of hosts, accounts and shares are left out.

## Facts that affect the design

- **Mounts from a daemon.** A mount made in a desktop login (Finder, or `mount volume`) belongs to that login. A LaunchDaemon with nobody logged in does not see it. Automount entries run by root do work at boot.
- **Keychains.** A root `mount_smbfs -N` reads the System keychain. A user's `mount_smbfs -N` reads that user's login keychain, where Finder saves the SMB credential. In testing the root mount was rejected with "Authentication error" from the System keychain, and the same credential worked from the user's session.
- **Mount owner.** An SMB mount is owned by the account that mounted it. `mount_smbfs` has no option to set the owner (`-o uid=` is refused). A non-root account can write only through a mode open to everyone (`-d`, `-f`).
- **NFS.** The NAS answers NFS and lists exports. The model shares were exported to the host by the NAS administrator. NFS with system authentication needs no password on the Mac.
- **Read-only mounts.** A read-only automount for another account still lets the agent read and refuses its writes. A permission error on a mount that a different account created is expected.
- **Daemon at boot.** A LaunchDaemon with `RunAtLoad` and `KeepAlive` started at boot with nobody logged in, ran as its service account, and restarted after a kill. `bootout` unloaded it cleanly.
- **Logs.** The agent writes its output to the stderr log file; the stdout file stayed empty. The README names both.
- **Engine accounts.** A `ready` command run under another account cannot read the agent's token file. The loopback listener works across accounts.

## Facts about the engines and the assistant

- **llama.cpp (1.1.1, Homebrew)** serves a verified copy; `--metrics` makes it count tokens. The agent does not yet read those counts (steps 10 and 11 of the spec).
- **llama-swap (v282)** starts `ready` as the model's command when the environment has the config path in the model's `env:` list. Without it `ready` exits with code 2 and llama-swap reports only "upstream command exited prematurely". Stopping llama-swap with SIGTERM leaves the engine it started running on its port.
- **APFS copies are fast.** A 398 MB copy between tiers on the same volume finished in about 0.2 s, so a wait in `ready` comes from the worker pass that queues the job, not from the copy.
- **The assistant needs JSON.** Every assistant call expects one JSON object back. A 135 million parameter model does not produce it; a 0.5 billion parameter model returns it for three of four calls.
- **LM Studio** listens on all interfaces when its server is enabled, not only on loopback.

## Behaviours to fix or decide

These are filed in issues; the list is here so the design work can see them together.

- A replaced move request leaves its queued copy job (#106).
- A tier budget cannot be cleared with `null` (#107).
- No download is proposed when no agent can make a copy (#108).
- A copy waiting for a route is `queued` with a reason, not `waiting` (#108).
- The registry import returns HTTP 500 for an alias over 100 characters on PostgreSQL (#112).
- A refused symlink import leaves an empty artifact in the registry (#113).
- An import of a retired artifact removes its working copy straight after (#114, needs a decision).
- On a case-insensitive volume an import whose folder differs only in case merges into an existing folder (#120).
- Startup with no config does not say where it looked (#99).
- `modelharbor-agent check` does not report a read-only tier as read-only.
- An agent's tier report can lack free space for one tier.
- Engine usage counts are not stored yet (steps 10 and 11 of the spec).

## Decisions taken in the run

- Network shares for the model storage are NFS. The SMB user-and-password route is postponed (see `host-agent.md`, "Network shares are mounted by the administrator").
- Tiers store a relative folder, and each agent names its root (see `host-agent.md`, "Tier paths").

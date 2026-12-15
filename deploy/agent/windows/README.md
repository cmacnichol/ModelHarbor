# Host agent on Windows (scheduled task)

Runs `modelharbor-agent run --execute` at startup as a named account, whether or not anyone is logged on, and starts it again when it exits. Design: [docs/host-agent.md](../../../docs/host-agent.md), step 12. Common steps for every OS: [../README.md](../README.md).

Placeholders: `EXAMPLE\svc-modelharbor` is the service account; `nas.example.lan` is the NAS.

## Install

From an elevated PowerShell, in this order.

1. **Service account.** A domain or local account that can read and write every tier root in `agent.yml` (the NAS shares) and nothing more; it needs no administrator rights. For a local account, give the name as `COMPUTERNAME\name` or `.\name`. It needs the user right **Log on as a batch job**, which the task uses to log on. Task Scheduler does not grant it when the task is registered: a new local standard account did not have it in the Windows run (issue 115), and the task never started. The installer checks it (step 3).

2. **Install the command** where the service account can run it but not change it. `uv tool install` normally installs into the installing user's profile, which the service account cannot read, so point uv's tool, executable and Python folders at a shared location, and make uv copy files rather than hard-link them from its cache:

   ```powershell
   $env:UV_TOOL_DIR = "$env:ProgramFiles\ModelHarbor\tools"
   $env:UV_TOOL_BIN_DIR = "$env:ProgramFiles\ModelHarbor\bin"
   $env:UV_PYTHON_INSTALL_DIR = "$env:ProgramFiles\ModelHarbor\python"
   $env:UV_LINK_MODE = "copy"
   uv tool install <path-to-checkout>\backend
   # or: uv tool install "git+https://github.com/<owner>/ModelHarbor#subdirectory=backend"
   & "$env:ProgramFiles\ModelHarbor\bin\modelharbor-agent.exe" --help
   ```

   `UV_LINK_MODE=copy` matters because a hard link keeps the ACL of the file in your own uv cache, which the service account cannot read, while a copy takes the ACL of `Program Files` (issue 116: the agent failed with `PermissionError` as the service account although `--help` worked for the administrator). The `check` below, run as the service account, is the test.

3. **Run the installer, dry-run first**:

   ```powershell
   .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor'            # prints what it would do
   .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor' -Execute   # asks for the password, then acts
   ```

   With `-Execute` it:

   1. asks for the password with `Get-Credential` (never a parameter, never written anywhere; it is handed to Task Scheduler);
   2. checks that the account holds **Log on as a batch job**, directly or through a group, and is not denied it. If not, it stops before changing anything and says why. Run it again with `-GrantBatchLogonRight` to grant the right to that one account (dry-run without `-Execute` like every step), or grant it yourself in `secpol.msc`, Local Policies, User Rights Assignment. For a domain account, grant it by group policy instead: a policy that sets this right replaces a local grant at its next refresh. A deny ("Deny log on as a batch job") wins over any grant, and the installer stops on it whatever the switch;
   3. creates `%ProgramData%\ModelHarbor` and its `logs` folder, and gives the account modify rights on `logs`;
   4. creates `agent.env` empty if missing and restricts it with `icacls` to the account (read) and Administrators (no inherited access);
   5. registers the task **ModelHarbor agent**.

   `-AgentExe` and `-DataDir` override the defaults.

   **How the token file reaches the agent.** A scheduled task has no field for environment variables, and it throws away a program's output. So the task's action is `cmd.exe /d /c "set "MODELHARBOR_AGENT_TOKEN_FILE=..." && set "MODELHARBOR_AGENT_CONFIG=..." && "...\modelharbor-agent.exe" run --execute >> ...\logs\agent.log 2>&1"`: the variables are set for that one process only, they hold paths and never a token, and the output lands in a log file.

   **Restarts.** The task starts at boot and has a second trigger every 5 minutes; while the agent runs, that start is ignored (`MultipleInstances IgnoreNew`), so an agent that exited is running again within 5 minutes. The task's restart-on-failure setting (every minute, up to 999 times) covers a start that fails. The task has no time limit.

   **Not verified on a host:** a boot with nobody logged on (the Windows run started the task by hand, with an administrator logged on), and a start that fails, so whether restart-on-failure starts it again. Microsoft's documentation does not say which failures it counts (a start that fails, or also an agent that exits with a non-zero code); until a run shows it, count on the 5-minute trigger.

4. **Write `agent.env`** with an editor running as an administrator (Notepad from an elevated prompt), never with a command that puts the token on a command line:

   ```text
   MODELHARBOR_AGENT_TOKEN=<token shown once on the Agents page>
   HF_TOKEN=<Hugging Face token, for gated repositories>
   ```

   Check the ACL with `icacls "$env:ProgramData\ModelHarbor\agent.env"`: only the service account and Administrators. `check` cannot test file modes on Windows, so this is the test.

5. **Write `agent.yml`** in `%ProgramData%\ModelHarbor` from the Windows example in [`../agent.example.yml`](../agent.example.yml), with each tier's **root** (next section).

6. **Run `check` as the service account** (below). On a new tier it reports `no marker`.

7. **Write each tier's marker** as the service account, dry-run first (below). Then run `check` again: **a correct install is `check`, run as the service account, exiting 0.**

8. **Choose this agent** for those tiers on the Tiers page (File work by), then `Start-ScheduledTask -TaskName 'ModelHarbor agent'` or reboot.

## Paths in `agent.yml`

- **A tier's value is its root, not its model folder.** The service adds the tier's folder (`models` by default), so give `'\\nas.example.lan\models-flash'`, not `'\\nas.example.lan\models-flash\models'`. A value that still names the model folder makes the agent report the tier not present, with the fix in the reason.
- **Use network (UNC) paths** for the NAS tiers. A drive letter mapped in a desktop session (Explorer, `net use` in your own prompt) belongs to that logon session; the task runs in its own session, where the letter does not exist. `check` says so: for a drive-letter root that is not there it adds a hint to give the network path instead. The installer's task maps no drive.
- **Credentials for the share** are the service account's own: a domain account the NAS trusts, or for a local account a NAS user the NAS accepts for it. The Windows run reached its share this way and needed no stored credential, so no `cmdkey` line is needed then. A saved credential is needed only when the NAS does not accept the service account itself: a local account with no NAS user of the same name and password, or a share that must be reached as another NAS user. It would have to be saved with `cmdkey` in the service account's own profile (run as that account); that is not tested. Verify on the host after a reboot with nobody logged in.
- **Long paths.** The agent opens every path under a tier root in extended-length form (`\\?\`, `\\?\UNC\`), so model folders deep in a share work past 260 characters; one name over 255 characters still fails, with a reason that says so. Other tools (Explorer, some backup tools) may still fail on them; setting `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem\LongPathsEnabled` to 1 helps those that support it. ModelHarbor does not change it.
- **Files in use.** A file another program has open (an engine, an antivirus scan, an Explorer preview) cannot be replaced or deleted; that job fails with the reason and the rest of the artifact is left as it was. Retry it from the Jobs list.

## Run `check` and `init-tier` as the service account

`check` and `init-tier` must run as the service account, with the task's environment, to see the paths and credentials the task will. `runas` cannot do this from a remote or scripted session, since it asks for the password in a console (issue 129). The installer runs them from a one-off scheduled task instead:

```powershell
.\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor' -AgentCommand check -Execute
.\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor' -AgentCommand init-tier -Tier nas-flash -Execute               # init-tier's dry run
.\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor' -AgentCommand init-tier -Tier nas-flash -WriteMarker -Execute  # writes the marker
```

It asks for the password, checks the batch logon right, registers a task with the same logon type and the same two variables as the agent's task, starts it, waits (up to 10 minutes), prints the output and the exit code, and removes the task. The output stays in `%ProgramData%\ModelHarbor\logs\agent-command.log` (replaced each time). Without `-Execute` it only shows the task it would register. Run the install first. A switch was chosen over commands in this README because it builds the task's command line in the same place as the agent's task, so the two cannot drift apart, and it removes the one-off task even when the command fails. `-ReplaceMarker` passes `--replace`, which `init-tier` needs to write a marker for a tier whose marker the service already has but this folder lacks (replaced storage, or a marker deleted on an empty tier; [docs/host-agent.md](../../../docs/host-agent.md), "Tier marker").

**What `check` prints**: where the config and token came from and whether the service answers, then one block per tier: root, folder, model folder, mount, state (`reached`, `not there: ...`, `no marker: ...` or `not reached: ...`), free space, and the read, read-only and write results, each failure with the operating system's reason. Full example: [docs/host-agent.md](../../../docs/host-agent.md), step 5.

**`check` writes one file.** On each reached tier that is not read-only for this agent it creates, reads back and deletes `.modelharbor-probe-<agent name>` in the model folder, to prove the account can write there. It changes nothing else. It exits 0 when everything passes (a read-only tier is not a failure), 1 when anything fails, and 2 when the config cannot be read.

## When the task does not start

`Get-ScheduledTaskInfo -TaskName 'ModelHarbor agent'` shows `LastTaskResult` 267011 (`0x41303`, "the task has not yet run") after a start, and the Security log has event 4625 at each attempt: logon type 4 (batch), the service account, status `0xC000015B` ("not been granted the requested logon type"). The account lacks **Log on as a batch job**: run the installer again with `-GrantBatchLogonRight -Execute`, or grant it as in install step 3.

## Logs

`%ProgramData%\ModelHarbor\logs\agent.log` (`Get-Content -Wait`). The agent does not rotate it. Task history: Task Scheduler, the task's History tab (enable "All Tasks History" if it is off), or `Get-ScheduledTaskInfo -TaskName 'ModelHarbor agent'` for the last result.

## Stopping

`Stop-ScheduledTask -TaskName 'ModelHarbor agent'` (End in Task Scheduler) ends the agent; the Windows run found no agent process left afterwards. Within 5 minutes the repeating trigger starts it again unless the task is disabled: `Disable-ScheduledTask -TaskName 'ModelHarbor agent'` keeps it stopped (seen in the same run: no restart for 5.5 minutes).

**Not verified:** what End does to a job that is running. The agent releases its job between chunks on a console stop event (`CTRL_BREAK`, `CTRL_CLOSE`), but whether End sends one or ends the process outright has not been shown: the agent was idle when it was ended. Microsoft's documentation of the stop call (`RegisteredTask.Stop`) says only that it "stops all instances of the task", not how; documented, not verified here. To settle it on the host: start a large transfer job, End the task while the job runs, then read `agent.log` for the agent's own stop line (`stopping: the running job is released between chunks`), check that no `modelharbor-agent` process is left, and read the Jobs list for whether the job was released at once or only when its lease ran out. If it ends the process, the job's lease runs out and the service queues the job again ([docs/host-agent.md](../../../docs/host-agent.md), "Claims and leases").

## Upgrading

Upgrade the service and its agents together: the service refuses an agent below the protocol it needs (5 since tier folders); the Agents page flags it and its tiers' jobs wait. On this host:

1. `Stop-ScheduledTask -TaskName 'ModelHarbor agent'`.
2. In an elevated PowerShell, set the four variables of install step 2 (`UV_LINK_MODE` included) and run `uv tool upgrade modelharbor`.
3. For an agent from before tier folders (protocol 5): change each tier's value in `agent.yml` to its root, dropping the trailing `\models`. Until then `check` and the Agents page report that tier not present, with that fix.
4. Run `check` as the service account (it must exit 0), then `Start-ScheduledTask -TaskName 'ModelHarbor agent'`.

## Removing

`.\install-agent.ps1 -Uninstall -Execute` stops and removes the task. It leaves the data folder (`agent.yml`, `agent.env`, `logs`) and the account's batch logon right; remove those by hand if nothing else needs them.

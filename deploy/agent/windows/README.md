# Host agent on Windows (scheduled task)

Runs `modelharbor-agent run --execute` at startup as a named account, whether or not anyone is logged on, and starts it again when it exits. Design: [docs/host-agent.md](../../../docs/host-agent.md), step 12. Common steps for every OS: [../README.md](../README.md).

Placeholders: `EXAMPLE\svc-modelharbor` is the service account; `nas.example.lan` is the NAS.

## Install

From an elevated PowerShell.

1. **Service account.** A domain or local account that can read and write every tier path in `agent.yml` (the NAS shares) and nothing more; it needs no administrator rights. Task Scheduler grants it "Log on as a batch job" when the task is registered with its password; if a group policy removes that right, the task fails to start: check `secpol.msc` on the host. For a local account, give the name as `COMPUTERNAME\name`.

2. **Install the command** where the service account can run it but not change it. `uv tool install` normally installs into the installing user's profile, which the service account cannot read, so point uv's tool, executable and Python folders at a shared location:

   ```powershell
   $env:UV_TOOL_DIR = "$env:ProgramFiles\ModelHarbor\tools"
   $env:UV_TOOL_BIN_DIR = "$env:ProgramFiles\ModelHarbor\bin"
   $env:UV_PYTHON_INSTALL_DIR = "$env:ProgramFiles\ModelHarbor\python"
   uv tool install <path-to-checkout>\backend
   # or: uv tool install "git+https://github.com/<owner>/ModelHarbor#subdirectory=backend"
   & "$env:ProgramFiles\ModelHarbor\bin\modelharbor-agent.exe" --help
   ```

   Upgrade later with the same three variables set and `uv tool upgrade modelharbor`, then restart the task. Check after the first install that the service account can run the executable (the `check` below does).

3. **Run the installer, dry-run first**:

   ```powershell
   .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor'            # prints what it would do
   .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor' -Execute   # asks for the password, then acts
   ```

   It creates `%ProgramData%\ModelHarbor` and its `logs` folder, creates `agent.env` empty if missing and restricts it with `icacls` to the service account (read) and Administrators (no inherited access), and registers the task **ModelHarbor agent**. The password is asked for by `Get-Credential` at run time and handed to Task Scheduler; the script never takes it as a parameter and never writes it anywhere. `-AgentExe` and `-DataDir` override the defaults; `-Uninstall -Execute` removes the task and leaves the data folder.

   **How the token file reaches the agent.** A scheduled task has no field for environment variables, and it throws away a program's output. So the task's action is `cmd.exe /d /c "set "MODELHARBOR_AGENT_TOKEN_FILE=..." && set "MODELHARBOR_AGENT_CONFIG=..." && "...\modelharbor-agent.exe" run --execute >> ...\logs\agent.log 2>&1"`: the variables are set for that one process only (nothing machine-wide), they hold paths and never a token, and the output lands in a log file. A separate wrapper script would do the same with one more file to keep in step.

   **Restarts.** The task starts at boot and has a second trigger every 5 minutes; while the agent runs, that start is ignored (`MultipleInstances IgnoreNew`), so an agent that exited is running again within 5 minutes. The task's restart-on-failure setting (every minute, up to 999 times) covers a start that fails. The task has no time limit.

4. **Write `agent.env`** with an editor running as an administrator (Notepad from an elevated prompt), never with a command that puts the token on a command line:

   ```text
   MODELHARBOR_AGENT_TOKEN=<token shown once on the Agents page>
   HF_TOKEN=<Hugging Face token, for gated repositories>
   ```

   Check the ACL with `icacls "$env:ProgramData\ModelHarbor\agent.env"`: only the service account and Administrators. `check` cannot test file modes on Windows, so this is the test.

5. **Write `agent.yml`** in `%ProgramData%\ModelHarbor` (the agent's default location there) from the Windows example in [`../agent.example.yml`](../agent.example.yml).

6. **Check, write markers, start** (sections below), then `Start-ScheduledTask -TaskName 'ModelHarbor agent'` or reboot.

Logs: `%ProgramData%\ModelHarbor\logs\agent.log` (`Get-Content -Wait`). The agent does not rotate it. Task history: Task Scheduler, the task's History tab (enable "All Tasks History" if it is off), or `Get-ScheduledTaskInfo -TaskName 'ModelHarbor agent'` for the last result.

## Paths in `agent.yml`

- **Use network (UNC) paths** for the NAS tiers: `'\\nas.example.lan\models-flash\models'`. A drive letter mapped in a desktop session (Explorer, `net use` in your own prompt) belongs to that logon session; the task runs in its own session, where the letter does not exist. If a tier must use a drive letter, map it in the task's own session under the same account before the agent starts (for example `net use M: \\nas.example.lan\models-flash /persistent:no` as the first command of the action), and confirm with `check` run as that account. `check` accepts a drive letter only when it finds it in its own session.
- **Credentials for the share** are the service account's own (a domain account the NAS trusts), or saved for that account with `cmdkey /add:nas.example.lan /user:<nas-user> /pass` run as the service account, which prompts for the password. Verify on the host after a reboot with nobody logged in.
- **Long paths.** The agent opens every path under a tier root in extended-length form (`\\?\`, `\\?\UNC\`), so model folders deep in a share work past 260 characters; one name over 255 characters still fails, with a reason that says so. Other tools (Explorer, some backup tools) may still fail on them; setting `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem\LongPathsEnabled` to 1 helps those that support it. ModelHarbor does not change it.
- **Files in use.** A file another program has open (an engine, an antivirus scan, an Explorer preview) cannot be replaced or deleted; that job fails with the reason and the rest of the artifact is left as it was. Retry it from the Jobs list.

## Check and write markers as the service account

Run `check` as the service account, with the task's environment, so it sees the paths and credentials the task will:

```powershell
runas /user:EXAMPLE\svc-modelharbor "cmd /k set MODELHARBOR_AGENT_TOKEN_FILE=%ProgramData%\ModelHarbor\agent.env&& \"%ProgramFiles%\ModelHarbor\bin\modelharbor-agent.exe\" check"
```

`runas` asks for the account's password and opens a window that stays open (`cmd /k`) to show the result. `check` changes nothing: it reports each tier as present or not and reached or not, free space, where the token came from, and whether the service answers.

In that same window, write the marker of each tier that is present but not yet reached, dry-run first:

```bat
"%ProgramFiles%\ModelHarbor\bin\modelharbor-agent.exe" init-tier nas-flash
"%ProgramFiles%\ModelHarbor\bin\modelharbor-agent.exe" init-tier nas-flash --execute
```

## Stopping

`Stop-ScheduledTask -TaskName 'ModelHarbor agent'` (or End in Task Scheduler) ends the agent. On a console stop event (`CTRL_BREAK`, `CTRL_CLOSE`) the agent releases its job between chunks; whether Task Scheduler's End delivers such an event or ends the process outright is to be verified on the host. If it ends the process, the job's lease runs out and the service queues it again (docs/host-agent.md, "Claims and leases"). Within 5 minutes the repeating trigger starts the agent again unless the task is disabled: `Disable-ScheduledTask -TaskName 'ModelHarbor agent'` to keep it stopped.

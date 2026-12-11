<#
.SYNOPSIS
    Installs (or removes) the ModelHarbor host agent as a scheduled task on Windows.

.DESCRIPTION
    Dry-run by default: prints what it would do and changes nothing. Pass -Execute to act.

    With -Execute it:
      - asks for the service account and its password with Get-Credential (never a
        parameter, never stored by this script);
      - creates the data folder and its logs folder;
      - creates agent.env empty if it is missing, and restricts it with icacls to the service
        account and Administrators (you then write the tokens into it with an editor);
      - registers the task "ModelHarbor agent": it runs as that account whether or not it
        is logged on, at startup and every 5 minutes (a start while it runs is ignored, so
        this restarts it after an exit), restarts on failure, and has no time limit.

    The task's action is cmd.exe, which sets MODELHARBOR_AGENT_TOKEN_FILE and
    MODELHARBOR_AGENT_CONFIG for this one process and appends the agent's output to
    logs\agent.log: a scheduled task has no field for environment variables and keeps no
    output. Only paths are in the task definition, never a token.

    Run from an elevated PowerShell (Windows PowerShell 5.1 or PowerShell 7).

.PARAMETER Execute
    Make the changes. Without it, only print them.

.PARAMETER Uninstall
    Remove the scheduled task. Leaves the data folder, agent.env, agent.yml and the logs.

.PARAMETER Account
    The service account, e.g. EXAMPLE\svc-modelharbor or .\svc-modelharbor. Only the
    prompt's default user name; the password is asked for at run time.

.PARAMETER AgentExe
    Full path of modelharbor-agent.exe (see README.md for the shared uv tool install).

.PARAMETER DataDir
    Folder holding agent.yml and agent.env. Default: %ProgramData%\ModelHarbor.

.EXAMPLE
    .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor'
    .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor' -Execute
    .\install-agent.ps1 -Uninstall -Execute
#>
[CmdletBinding()]
param(
    [switch]$Execute,
    [switch]$Uninstall,
    [string]$Account,
    [string]$AgentExe = (Join-Path $env:ProgramFiles 'ModelHarbor\bin\modelharbor-agent.exe'),
    [string]$DataDir = (Join-Path $env:ProgramData 'ModelHarbor'),
    [string]$TaskName = 'ModelHarbor agent'
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$EnvFile = Join-Path $DataDir 'agent.env'
$ConfigFile = Join-Path $DataDir 'agent.yml'
$LogDir = Join-Path $DataDir 'logs'
$LogFile = Join-Path $LogDir 'agent.log'
$AdminsSid = '*S-1-5-32-544'   # BUILTIN\Administrators, whatever the system language

function Invoke-HarborStep {
    param([string]$Description, [scriptblock]$Action)
    if ($Execute) {
        Write-Host "* $Description"
        & $Action
    } else {
        Write-Host "[dry-run] would $Description"
    }
}

function Test-Elevated {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal $id).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

if ($Execute -and -not (Test-Elevated)) {
    throw 'Run this from an elevated PowerShell (Run as administrator).'
}
if (-not $Execute) {
    Write-Host 'Dry run: nothing is changed. Pass -Execute to make these changes.'
}

# ---------------------------------------------------------------------- uninstall
if ($Uninstall) {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -eq $task) {
        Write-Host "No scheduled task named '$TaskName'; nothing to remove."
        return
    }
    Invoke-HarborStep "stop the scheduled task '$TaskName'" {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
    Invoke-HarborStep "remove the scheduled task '$TaskName'" {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    Write-Host "Left in place: $DataDir (agent.yml, agent.env, logs). Remove them by hand if wanted."
    return
}

# ---------------------------------------------------------------------- install
if (-not (Test-Path -LiteralPath $AgentExe -PathType Leaf)) {
    $msg = "modelharbor-agent not found at $AgentExe (see README.md, or pass -AgentExe)."
    if ($Execute) { throw $msg } else { Write-Warning $msg }
}

# The account and its password: asked for only when acting, never taken as a parameter.
$cred = $null
$user = $Account
if ($Execute) {
    $prompt = "Service account for the '$TaskName' task"
    if ($Account) {
        $cred = Get-Credential -UserName $Account -Message $prompt
    } else {
        $cred = Get-Credential -Message $prompt
    }
    if ($null -eq $cred) { throw 'No credential given.' }
    $user = $cred.UserName
} elseif (-not $user) {
    $user = '<the account Get-Credential asks for>'
}

# The task's action. cmd /d skips AutoRun; `set "NAME=value"` keeps trailing spaces out.
$cmdLine = 'set "MODELHARBOR_AGENT_TOKEN_FILE=' + $EnvFile + '"' +
           ' && set "MODELHARBOR_AGENT_CONFIG=' + $ConfigFile + '"' +
           ' && "' + $AgentExe + '" run --execute >> "' + $LogFile + '" 2>&1'
$actionArgs = '/d /c "' + $cmdLine + '"'

Invoke-HarborStep "create the folders $DataDir and $LogDir" {
    New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
}

Invoke-HarborStep "give $user modify rights on $LogDir (for agent.log)" {
    & icacls.exe $LogDir /grant "${user}:(OI)(CI)M" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls failed on $LogDir" }
}

if (-not (Test-Path -LiteralPath $EnvFile)) {
    Invoke-HarborStep "create $EnvFile empty (write the tokens into it afterwards)" {
        New-Item -ItemType File -Path $EnvFile | Out-Null
    }
}

Invoke-HarborStep "restrict $EnvFile to $user (read) and Administrators (full): no inherited access" {
    & icacls.exe $EnvFile /inheritance:r /grant:r "${user}:(R)" "${AdminsSid}:(F)" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls failed on $EnvFile" }
}

if (-not (Test-Path -LiteralPath $ConfigFile)) {
    Write-Warning "$ConfigFile does not exist yet: write it from deploy\agent\agent.example.yml (Windows document)."
}

Write-Host ''
Write-Host "Scheduled task '$TaskName':"
Write-Host "  runs as    $user, whether or not it is logged on (password stored by Task Scheduler)"
Write-Host '  triggers   at startup; every 5 minutes (ignored while it runs)'
Write-Host '  settings   restart every 1 minute on failure, up to 999 times; no time limit'
Write-Host "  action     cmd.exe $actionArgs"

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$verb = 'register'
if ($null -ne $existing) { $verb = 'replace' }

Invoke-HarborStep "$verb the scheduled task '$TaskName'" {
    $action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\cmd.exe" `
        -Argument $actionArgs -WorkingDirectory $DataDir
    $atStartup = New-ScheduledTaskTrigger -AtStartup
    # No RepetitionDuration: the repetition runs indefinitely.
    $every5Min = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
        -RepetitionInterval (New-TimeSpan -Minutes 5)
    $settings = New-ScheduledTaskSettingsSet `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew `
        -StartWhenAvailable `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $plain = $cred.GetNetworkCredential().Password
    try {
        Register-ScheduledTask -TaskName $TaskName -Force `
            -Description 'ModelHarbor host agent: modelharbor-agent run --execute' `
            -Action $action -Trigger @($atStartup, $every5Min) -Settings $settings `
            -User $cred.UserName -Password $plain -RunLevel Limited | Out-Null
    } finally {
        $plain = $null
    }
}

Write-Host ''
Write-Host 'Next:'
Write-Host "  1. Write the tokens into $EnvFile (MODELHARBOR_AGENT_TOKEN=..., HF_TOKEN=...)."
Write-Host "  2. Run 'modelharbor-agent check' as $user (README.md), then init-tier per tier."
Write-Host "  3. Start-ScheduledTask -TaskName '$TaskName'   (or reboot)."

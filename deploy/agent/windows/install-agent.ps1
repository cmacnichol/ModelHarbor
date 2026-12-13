<#
.SYNOPSIS
    Installs (or removes) the ModelHarbor host agent as a scheduled task on Windows, and runs
    the agent's check and init-tier as the service account.

.DESCRIPTION
    Dry-run by default: prints what it would do and changes nothing. Pass -Execute to act.

    With -Execute it:
      - asks for the service account and its password with Get-Credential (never a
        parameter, never stored by this script);
      - checks that the account holds "Log on as a batch job" (SeBatchLogonRight) and is not
        denied it: without the right the task never starts. It stops with the reason and the
        fix, or grants the right when -GrantBatchLogonRight is given. It reads the rights
        before any change, so a stop leaves the machine as it was;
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

    With -AgentCommand it installs nothing: it runs `modelharbor-agent check` or `init-tier`
    once as the service account, from a one-off scheduled task with the same logon type and
    environment as the agent's task, writes the output to logs\agent-command.log, prints it,
    and removes the one-off task. Run the install first.

    Run from an elevated PowerShell (Windows PowerShell 5.1 or PowerShell 7).

.PARAMETER Execute
    Make the changes. Without it, only print them.

.PARAMETER Uninstall
    Remove the scheduled task. Leaves the data folder, agent.env, agent.yml, the logs and the
    batch logon right.

.PARAMETER Account
    The service account, e.g. EXAMPLE\svc-modelharbor or .\svc-modelharbor. Only the
    prompt's default user name; the password is asked for at run time.

.PARAMETER GrantBatchLogonRight
    Grant the account "Log on as a batch job" when it does not hold it. Without this switch
    a missing right stops the script with the fix.

.PARAMETER AgentCommand
    check or init-tier: run that agent command once as the service account (see above).

.PARAMETER Tier
    The tier for -AgentCommand init-tier.

.PARAMETER WriteMarker
    With -AgentCommand init-tier: pass --execute, so init-tier writes the marker. Without it
    init-tier only says what it would write.

.PARAMETER ReplaceMarker
    With -AgentCommand init-tier: pass --replace (docs/host-agent.md, "Tier marker").

.PARAMETER AgentExe
    Full path of modelharbor-agent.exe (see README.md for the shared uv tool install).

.PARAMETER DataDir
    Folder holding agent.yml and agent.env. Default: %ProgramData%\ModelHarbor.

.EXAMPLE
    .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor'
    .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor' -Execute
    .\install-agent.ps1 -Account '.\svc-modelharbor' -GrantBatchLogonRight -Execute
    .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor' -AgentCommand check -Execute
    .\install-agent.ps1 -Account 'EXAMPLE\svc-modelharbor' -AgentCommand init-tier -Tier nas-flash -WriteMarker -Execute
    .\install-agent.ps1 -Uninstall -Execute
#>
[CmdletBinding()]
param(
    [switch]$Execute,
    [switch]$Uninstall,
    [string]$Account,
    [switch]$GrantBatchLogonRight,
    [ValidateSet('check', 'init-tier')]
    [string]$AgentCommand,
    [string]$Tier,
    [switch]$WriteMarker,
    [switch]$ReplaceMarker,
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
$CommandLog = Join-Path $LogDir 'agent-command.log'
$AdminsSid = '*S-1-5-32-544'   # BUILTIN\Administrators, whatever the system language
$BatchRight = 'SeBatchLogonRight'
$DenyBatchRight = 'SeDenyBatchLogonRight'
$TaskNotRun = 267011            # 0x41303: the task has not yet run
$OneOffMinutes = 10             # how long a one-off command may run before it is ended

function Invoke-HarborStep {
    param([string]$Description, [scriptblock]$Action)
    if ($Execute) {
        Write-Host "* $Description"
        & $Action
    } else {
        Write-Host "[dry-run] would $Description"
    }
}

# A problem that stops the script when acting, and is a warning in a dry run.
function Write-HarborProblem {
    param([string]$Message)
    if ($Execute) { throw $Message } else { Write-Warning $Message }
}

function Test-Elevated {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal $id).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

# ------------------------------------------------------------------ user rights
# Reads and grants user rights through the LSA policy API: no temporary files, no secedit
# database. Reading needs an elevated prompt; granting changes only the one right named.
function Add-HarborLsaType {
    if ('HarborLsa' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;

public static class HarborLsa
{
    [StructLayout(LayoutKind.Sequential)]
    private struct LsaUnicodeString { public ushort Length; public ushort MaximumLength; public IntPtr Buffer; }

    [StructLayout(LayoutKind.Sequential)]
    private struct LsaObjectAttributes
    {
        public int Length; public IntPtr RootDirectory; public IntPtr ObjectName; public uint Attributes;
        public IntPtr SecurityDescriptor; public IntPtr SecurityQualityOfService;
    }

    [DllImport("advapi32.dll")]
    private static extern uint LsaOpenPolicy(IntPtr systemName, ref LsaObjectAttributes attributes, uint access, out IntPtr handle);
    [DllImport("advapi32.dll")]
    private static extern uint LsaEnumerateAccountsWithUserRight(IntPtr handle, ref LsaUnicodeString right, out IntPtr buffer, out uint count);
    [DllImport("advapi32.dll")]
    private static extern uint LsaAddAccountRights(IntPtr handle, byte[] sid, LsaUnicodeString[] rights, uint count);
    [DllImport("advapi32.dll")]
    private static extern uint LsaFreeMemory(IntPtr buffer);
    [DllImport("advapi32.dll")]
    private static extern uint LsaClose(IntPtr handle);
    [DllImport("advapi32.dll")]
    private static extern int LsaNtStatusToWinError(uint status);

    private const uint PolicyViewLocalInformation = 0x1;
    private const uint PolicyCreateAccount = 0x10;
    private const uint PolicyLookupNames = 0x800;
    private const uint StatusNoMoreEntries = 0x8000001A;

    private static void Check(uint status)
    {
        if (status != 0) { throw new Win32Exception(LsaNtStatusToWinError(status)); }
    }

    private static IntPtr Open(uint access)
    {
        LsaObjectAttributes attributes = new LsaObjectAttributes();
        attributes.Length = Marshal.SizeOf(typeof(LsaObjectAttributes));
        IntPtr handle;
        Check(LsaOpenPolicy(IntPtr.Zero, ref attributes, access, out handle));
        return handle;
    }

    private static LsaUnicodeString Text(string value)
    {
        LsaUnicodeString text = new LsaUnicodeString();
        text.Buffer = Marshal.StringToHGlobalUni(value);
        text.Length = (ushort)(value.Length * 2);
        text.MaximumLength = (ushort)(value.Length * 2 + 2);
        return text;
    }

    // The SIDs of the accounts and groups that hold a right themselves (not through a group).
    public static string[] Holders(string right)
    {
        IntPtr handle = Open(PolicyLookupNames | PolicyViewLocalInformation);
        LsaUnicodeString name = Text(right);
        try
        {
            IntPtr buffer;
            uint count;
            uint status = LsaEnumerateAccountsWithUserRight(handle, ref name, out buffer, out count);
            if (status == StatusNoMoreEntries) { return new string[0]; }
            Check(status);
            try
            {
                List<string> sids = new List<string>();
                for (int i = 0; i < count; i++)
                {
                    sids.Add(new SecurityIdentifier(Marshal.ReadIntPtr(buffer, i * IntPtr.Size)).Value);
                }
                return sids.ToArray();
            }
            finally { LsaFreeMemory(buffer); }
        }
        finally { Marshal.FreeHGlobal(name.Buffer); LsaClose(handle); }
    }

    public static void Grant(string sid, string right)
    {
        SecurityIdentifier id = new SecurityIdentifier(sid);
        byte[] bytes = new byte[id.BinaryLength];
        id.GetBinaryForm(bytes, 0);
        IntPtr handle = Open(PolicyLookupNames | PolicyCreateAccount);
        LsaUnicodeString name = Text(right);
        try { Check(LsaAddAccountRights(handle, bytes, new LsaUnicodeString[] { name }, 1)); }
        finally { Marshal.FreeHGlobal(name.Buffer); LsaClose(handle); }
    }
}
'@
}

# Pure: does the account hold a right, given the right's holders and each holder's members?
# $Members maps a holder SID to the SIDs of its members (nested included), to an empty list
# for a holder that is not a group, or to $null when they could not be read. Returns State
# ('held', 'missing' or 'unknown'), Via (the holder that gives it) and Unread (holders whose
# members could not be read).
function Resolve-HarborRight {
    param([string]$AccountSid, [string[]]$Holders, [hashtable]$Members)
    # Everyone, BATCH and Authenticated Users are in every batch logon's token.
    $everyAccount = @('S-1-1-0', 'S-1-5-3', 'S-1-5-11')
    foreach ($holder in $Holders) {
        if ($holder -eq $AccountSid -or $everyAccount -contains $holder) {
            return [pscustomobject]@{ State = 'held'; Via = $holder; Unread = @() }
        }
    }
    $unread = @()
    foreach ($holder in $Holders) {
        if (-not $Members.ContainsKey($holder) -or $null -eq $Members[$holder]) {
            $unread += $holder
            continue
        }
        if (@($Members[$holder]) -contains $AccountSid) {
            return [pscustomobject]@{ State = 'held'; Via = $holder; Unread = @() }
        }
    }
    if ($unread.Count -gt 0) {
        return [pscustomobject]@{ State = 'unknown'; Via = $null; Unread = $unread }
    }
    return [pscustomobject]@{ State = 'missing'; Via = $null; Unread = @() }
}

# The members of a group (nested included) as SIDs; an empty list for a SID that is not a
# group; $null when they cannot be read (a domain that does not answer, an orphaned member).
function Get-HarborMemberSid {
    param([string]$GroupSid)
    try {
        Add-Type -AssemblyName System.DirectoryServices.AccountManagement
        $kinds = @('Machine')
        if ((Get-CimInstance -ClassName Win32_ComputerSystem).PartOfDomain) { $kinds += 'Domain' }
        foreach ($kind in $kinds) {
            $context = New-Object System.DirectoryServices.AccountManagement.PrincipalContext $kind
            $found = [System.DirectoryServices.AccountManagement.Principal]::FindByIdentity(
                $context, [System.DirectoryServices.AccountManagement.IdentityType]::Sid, $GroupSid)
            if ($null -eq $found) { continue }
            if ($found -isnot [System.DirectoryServices.AccountManagement.GroupPrincipal]) { return , @() }
            return , @($found.GetMembers($true) | ForEach-Object { $_.Sid.Value })
        }
        return , @()    # neither a local nor a domain account: a well-known or orphaned SID
    } catch {
        return $null
    }
}

function Get-HarborSidName {
    param([string]$Sid)
    try {
        return (New-Object Security.Principal.SecurityIdentifier $Sid).Translate(
            [Security.Principal.NTAccount]).Value
    } catch {
        return $Sid
    }
}

function Get-HarborAccountSid {
    param([string]$Name)
    if ($Name.StartsWith('.\')) { $Name = "$env:COMPUTERNAME\" + $Name.Substring(2) }
    return (New-Object Security.Principal.NTAccount $Name).Translate(
        [Security.Principal.SecurityIdentifier]).Value
}

function Get-HarborRightState {
    param([string]$AccountSid, [string]$Right)
    $holders = @([HarborLsa]::Holders($Right))
    $members = @{}
    foreach ($holder in $holders) {
        if ($holder -ne $AccountSid) { $members[$holder] = Get-HarborMemberSid $holder }
    }
    return Resolve-HarborRight -AccountSid $AccountSid -Holders $holders -Members $members
}

# Checks "Log on as a batch job" for the account before anything is changed. The task (and a
# one-off command) logs on as a batch job; without the right Task Scheduler never starts it.
function Confirm-HarborBatchRight {
    param([string]$User, [switch]$Grant)
    try {
        $sid = Get-HarborAccountSid $User
    } catch {
        Write-HarborProblem "Cannot find the account '$User' on this machine or its domain: $($_.Exception.Message)"
        return
    }
    try {
        Add-HarborLsaType
        $deny = Get-HarborRightState -AccountSid $sid -Right $DenyBatchRight
        $allow = Get-HarborRightState -AccountSid $sid -Right $BatchRight
    } catch {
        $reason = $_.Exception
        if ($null -ne $reason.InnerException) { $reason = $reason.InnerException }
        Write-HarborProblem ("Could not read this machine's user rights to check 'Log on as a batch job' " +
            "for ${User} (run from an elevated PowerShell): $($reason.Message)")
        return
    }
    if ($deny.State -eq 'held') {
        Write-HarborProblem ("$User is denied 'Log on as a batch job' (Deny log on as a batch job, through " +
            "$(Get-HarborSidName $deny.Via)). A deny wins over any grant, so the task could not start. " +
            'Remove the account from that setting in secpol.msc (Local Policies, User Rights ' +
            'Assignment), or from the group policy that sets it.')
        return
    }
    if ($deny.State -eq 'unknown') {
        $names = ($deny.Unread | ForEach-Object { Get-HarborSidName $_ }) -join ', '
        Write-Warning "Could not read the members of $names, which are denied 'Log on as a batch job'; check that $User is not one of them."
    }
    if ($allow.State -eq 'held') {
        Write-Host "$User holds 'Log on as a batch job' (through $(Get-HarborSidName $allow.Via))."
        return
    }
    if ($Grant) {
        Invoke-HarborStep "grant 'Log on as a batch job' ($BatchRight) to $User" {
            [HarborLsa]::Grant($sid, $BatchRight)
        }
        return
    }
    $why = "$User does not hold 'Log on as a batch job'"
    if ($allow.State -eq 'unknown') {
        $names = ($allow.Unread | ForEach-Object { Get-HarborSidName $_ }) -join ', '
        $why = "Could not confirm that $User holds 'Log on as a batch job' (the members of $names could not be read)"
    }
    Write-HarborProblem ("$why. Without it the task never starts: Task Scheduler shows the last result " +
        '0x41303 (267011) and the Security log has event 4625 with status 0xC000015B. Run this ' +
        'again with -GrantBatchLogonRight, or grant it in secpol.msc (Local Policies, User Rights ' +
        'Assignment, Log on as a batch job); for a domain account, by group policy.')
}

# The account and its password: asked for only when acting, never taken as a parameter.
function Get-HarborCredential {
    $prompt = "Service account for the '$TaskName' task"
    if ($Account) {
        $c = Get-Credential -UserName $Account -Message $prompt
    } else {
        $c = Get-Credential -Message $prompt
    }
    if ($null -eq $c) { throw 'No credential given.' }
    return $c
}

# cmd.exe arguments that run the agent with the task's environment and send its output to a
# file. cmd /d skips AutoRun; `set "NAME=value"` keeps trailing spaces out. The last command
# is the agent's, so cmd's exit code (the task's last result) is the agent's.
function Get-HarborActionArgument {
    param([string]$AgentArgs, [string]$Output, [switch]$Append)
    $redirect = '>'
    if ($Append) { $redirect = '>>' }
    $cmdLine = 'set "MODELHARBOR_AGENT_TOKEN_FILE=' + $EnvFile + '"' +
               ' && set "MODELHARBOR_AGENT_CONFIG=' + $ConfigFile + '"' +
               ' && "' + $AgentExe + '" ' + $AgentArgs + ' ' + $redirect + ' "' + $Output + '" 2>&1'
    return '/d /c "' + $cmdLine + '"'
}

# ---------------------------------------------------------------------- arguments
if ($AgentCommand -and $Uninstall) { throw '-AgentCommand and -Uninstall cannot be used together.' }
if ($AgentCommand -eq 'init-tier' -and -not $Tier) { throw '-AgentCommand init-tier needs -Tier <name>.' }
if ($AgentCommand -ne 'init-tier' -and ($Tier -or $WriteMarker -or $ReplaceMarker)) {
    throw '-Tier, -WriteMarker and -ReplaceMarker go with -AgentCommand init-tier.'
}
# The tier name goes inside double quotes on a cmd.exe line: refuse what cmd would expand.
if ($Tier -and $Tier -match '["%\r\n]') { throw "-Tier: a tier name with '`"', '%' or a line break cannot be passed through cmd.exe." }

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
    Write-Host "Left in place: the account's 'Log on as a batch job' right. Remove it in secpol.msc if no other task needs it."
    return
}

if (-not (Test-Path -LiteralPath $AgentExe -PathType Leaf)) {
    Write-HarborProblem "modelharbor-agent not found at $AgentExe (see README.md, or pass -AgentExe)."
}

$cred = $null
$user = $Account
if ($Execute) {
    $cred = Get-HarborCredential
    $user = $cred.UserName
}
if ($user) {
    Confirm-HarborBatchRight -User $user -Grant:$GrantBatchLogonRight
} else {
    $user = '<the account Get-Credential asks for>'
    Write-Host "[dry-run] would check that $user holds 'Log on as a batch job' (pass -Account to check it now)"
}

# ---------------------------------------------------------------------- one-off command
if ($AgentCommand) {
    $agentArgs = 'check'
    if ($AgentCommand -eq 'init-tier') {
        $agentArgs = 'init-tier "' + $Tier + '"'
        if ($WriteMarker) { $agentArgs += ' --execute' }
        if ($ReplaceMarker) { $agentArgs += ' --replace' }
    }
    $oneOff = "$TaskName (one-off $AgentCommand)"
    $actionArgs = Get-HarborActionArgument -AgentArgs $agentArgs -Output $CommandLog
    if (-not (Test-Path -LiteralPath $LogDir -PathType Container)) {
        Write-HarborProblem "$LogDir does not exist: run the install first (this script without -AgentCommand)."
    }

    Write-Host ''
    Write-Host "One-off scheduled task '$oneOff':"
    Write-Host "  runs as    $user, logon type Password (a batch logon, as the agent's task)"
    Write-Host "  action     cmd.exe $actionArgs"
    Write-Host "  output     $CommandLog (replaced each time)"
    Write-Host "  time limit $OneOffMinutes minutes; the task is removed when the command ends"
    if (-not $Execute) { return }

    Write-Host "* register, start and wait for the one-off task '$oneOff'"
    $action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\cmd.exe" `
        -Argument $actionArgs -WorkingDirectory $DataDir
    $settings = New-ScheduledTaskSettingsSet `
        -ExecutionTimeLimit (New-TimeSpan -Minutes $OneOffMinutes) `
        -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $plain = $cred.GetNetworkCredential().Password
    try {
        Register-ScheduledTask -TaskName $oneOff -Force `
            -Description "ModelHarbor: modelharbor-agent $agentArgs, once, as the service account" `
            -Action $action -Settings $settings `
            -User $cred.UserName -Password $plain -RunLevel Limited | Out-Null
    } finally {
        $plain = $null
    }
    try {
        Start-ScheduledTask -TaskName $oneOff
        $deadline = (Get-Date).AddMinutes($OneOffMinutes + 1)
        do {
            Start-Sleep -Seconds 2
            $state = (Get-ScheduledTask -TaskName $oneOff).State
        } while (($state -eq 'Running' -or $state -eq 'Queued') -and (Get-Date) -lt $deadline)
        if ($state -eq 'Running' -or $state -eq 'Queued') {
            Stop-ScheduledTask -TaskName $oneOff -ErrorAction SilentlyContinue
            throw "The one-off task was still running after $OneOffMinutes minutes and was ended. Partial output: $CommandLog"
        }
        $result = (Get-ScheduledTaskInfo -TaskName $oneOff).LastTaskResult
        if ($result -eq $TaskNotRun) {
            throw ("The one-off task did not run (last result 0x41303). Look in the Security log for " +
                "event 4625 for $user, the sign of a missing 'Log on as a batch job' right.")
        }
        Write-Host ''
        if (Test-Path -LiteralPath $CommandLog) { Get-Content -LiteralPath $CommandLog | Write-Host }
        Write-Host ''
        Write-Host "modelharbor-agent $agentArgs, as ${user}: exit code $result (output kept in $CommandLog)"
    } finally {
        Unregister-ScheduledTask -TaskName $oneOff -Confirm:$false -ErrorAction SilentlyContinue
    }
    return
}

# ---------------------------------------------------------------------- install
$actionArgs = Get-HarborActionArgument -AgentArgs 'run --execute' -Output $LogFile -Append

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

$self = '.\install-agent.ps1 -Account ''' + $user + ''''
Write-Host ''
Write-Host 'Next:'
Write-Host "  1. Write the tokens into $EnvFile (MODELHARBOR_AGENT_TOKEN=..., HF_TOKEN=...)."
Write-Host "  2. Write ${ConfigFile}: each tier's root, not its model folder (README.md)."
Write-Host "  3. $self -AgentCommand check -Execute      (must exit 0 once the markers are written)"
Write-Host "  4. $self -AgentCommand init-tier -Tier <name> -WriteMarker -Execute   (per tier)"
Write-Host "  5. Start-ScheduledTask -TaskName '$TaskName'   (or reboot)."

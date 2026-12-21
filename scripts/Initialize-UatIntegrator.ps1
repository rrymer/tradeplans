#requires -Version 5.1
#requires -RunAsAdministrator
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$Uat = "$env:USERPROFILE\tradeplans\UAT",
    [string]$Private = "$env:ProgramData\TradePlans-UAT-Deployment",
    [switch]$RemoveScheduledTask
)
$ErrorActionPreference = 'Stop'
$owner = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$activation = Get-LocalUser -Name TradePlansActivation
$runner = Get-LocalUser -Name TradePlansRunner
if (-not $activation.Enabled -or $activation.SID.Value -in @($owner,$runner.SID.Value)) {
    throw 'Use a dedicated, enabled TradePlansActivation account'
}
$admins = Get-LocalGroupMember -SID S-1-5-32-544
if ($activation.SID -in $admins.SID -or $runner.SID -in $admins.SID) { throw 'Runtime accounts must not be administrators' }
if ((Split-Path $Uat -Leaf) -ne 'UAT' -or !(Test-Path -LiteralPath "$Uat\releases\current" -PathType Leaf)) {
    throw 'Expected existing UAT selector'
}
if ($Private -notmatch '^[A-Za-z]:\\' -or (Test-Path -LiteralPath $Private)) {
    throw 'Specify a new absolute local directory under an operator-controlled parent'
}
$parent = Get-Item -LiteralPath (Split-Path -Parent $Private) -Force
if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Unsafe parent' }
$task = Get-ScheduledTask -TaskPath '\' | Where-Object TaskName -eq 'TradePlans-UAT-Activation'
if ($task) {
    if (!$RemoveScheduledTask -or $task.Actions.Count -ne 1 -or
        $task.Actions[0].Execute -ne "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -or
        !$task.Actions[0].Arguments.EndsWith('-File "' + $Uat + '\activation-control\activate-uat.ps1"') -or
        $task.Principal.UserId -notin @($activation.SID.Value, $activation.Name, "$env:COMPUTERNAME\TradePlansActivation")) {
        throw 'Inspect the old task manually or specify -RemoveScheduledTask for the known bootstrap task'
    }
    if ($PSCmdlet.ShouldProcess($task.TaskName,'Disable and unregister old activation task')) {
        $task | Disable-ScheduledTask | Out-Null
        if ((Get-ScheduledTask -TaskPath '\' -TaskName $task.TaskName).State -ne 'Disabled') {
            throw 'Wait for the old task to exit before removing it'
        }
        $task | Unregister-ScheduledTask -Confirm:$false
    }
}
if ($PSCmdlet.ShouldProcess($Private,'Create private deployment directory and restrict inheritance')) {
    New-Item -ItemType Directory -Path $Private -ErrorAction Stop | Out-Null
    $acl = Get-Acl -LiteralPath $Private
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($sid in @($owner,'S-1-5-18','S-1-5-32-544',$activation.SID.Value)) {
        $rights = if ($sid -eq $activation.SID.Value) { 'Modify' } else { 'FullControl' }
        $rule = [Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new($sid), $rights, 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $acl.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $Private -AclObject $acl
    $env:TRADEPLANS_DEPLOYMENT_DIR = $Private
    $env:TRADEPLANS_ENV_DIR = $Uat
    $env:TRADEPLANS_STRATEGY_CURRENT = Join-Path $Uat 'releases\current'
    Get-Acl -LiteralPath $Private | Format-List Path,AccessToString
}

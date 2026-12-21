#requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Source,
    [Parameter(Mandatory)][string]$CaFingerprint
)
$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\TradePlans-MCP-TLS'
$owner = (Get-LocalUser -Name Owner).SID.Value
$tunnel = (Get-LocalUser -Name TradePlansTunnel).SID.Value
if ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value -ne $owner) {
    throw 'Run elevated as the local Owner account used by the MCP service.'
}
if (Test-Path -LiteralPath $root) { throw "Refusing to replace $root" }
$Source = (Resolve-Path -LiteralPath $Source).ProviderPath
$files = 'ca.crt','server.crt','server.key','client.crt','client.key'
foreach ($name in $files) {
    $item = Get-Item -LiteralPath (Join-Path $Source $name)
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Expected ordinary file: $name"
    }
}
# Verify the public CA before creating the destination or copying any keys.
# Write the same CA bytes that were checked, not a second read of the source.
$expected = $CaFingerprint.Trim() -replace '[:-]', ''
if ($expected -notmatch '^[0-9a-fA-F]{64}$') { throw 'Expected a SHA-256 CA fingerprint (64 hex digits).' }
$caBytes = [IO.File]::ReadAllBytes((Join-Path $Source 'ca.crt'))
$cert = [Security.Cryptography.X509Certificates.X509Certificate2]::new($caBytes)
try {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $hash = [BitConverter]::ToString($sha.ComputeHash($cert.RawData)) -replace '-', ''
    } finally { $sha.Dispose() }
    if ($hash -ne $expected) { throw 'CA fingerprint mismatch. Stop and inspect the transfer.' }
} finally { $cert.Dispose() }

function Set-TradePlansAcl([string]$Path, [string[]]$Readers) {
    $acl = Get-Acl -LiteralPath $Path
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($ace in @($acl.Access)) { $acl.RemoveAccessRuleSpecific($ace) }
    $admins = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
    $acl.SetOwner($admins)
    foreach ($id in @('S-1-5-18','S-1-5-32-544') + $Readers) {
        $rights = if ($id -in $Readers) { 'ReadAndExecute' } else { 'FullControl' }
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new($id), $rights, 'Allow'))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}
New-Item -ItemType Directory -Path $root | Out-Null
Set-TradePlansAcl $root @($owner,$tunnel)
foreach ($name in $files) {
    $destination = Join-Path $root $name
    # Apply ACLs to the empty file before writing any private bytes.
    New-Item -ItemType File -Path $destination | Out-Null
    $readers = switch ($name) {
        'server.key' { $owner }
        'client.key' { $tunnel }
        default { $owner; $tunnel }
    }
    Set-TradePlansAcl $destination @($readers)
    if ($name -eq 'ca.crt') {
        [IO.File]::WriteAllBytes($destination, $caBytes)
    } else {
        [IO.File]::WriteAllBytes($destination, [IO.File]::ReadAllBytes((Join-Path $Source $name)))
    }
    Get-Acl -LiteralPath $destination | Format-List Path, Owner, AccessToString
}

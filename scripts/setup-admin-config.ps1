[CmdletBinding()]
param(
    [string]$LlmHost,
    [string[]]$McpHosts = @(),
    [string[]]$WebHosts = @(),
    [switch]$Force
)

$ErrorActionPreference = "Stop"

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Dieses Skript muss in einer PowerShell mit Administratorrechten ausgefuehrt werden."
}

# Keep this path in sync with cli_agent.admin_config.default_admin_config_file().
# Do not derive it from PROGRAMDATA: process environment variables are
# user-controlled and must not select a machine-wide security-policy file.
$targetDirectory = "C:\ProgramData\cli-agent"
$targetFile = Join-Path $targetDirectory "admin_config.toml"

function Assert-NotReparsePoint([string]$Path, [string]$Description) {
    if (Test-Path -LiteralPath $Path) {
        $item = Get-Item -LiteralPath $Path -Force
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "$Description darf kein Reparse Point/Symlink sein: $Path"
        }
    }
}

Assert-NotReparsePoint -Path $targetDirectory -Description "Der Admin-Policy-Ordner"
Assert-NotReparsePoint -Path $targetFile -Description "Die Admin-Policy-Datei"

if ((Test-Path -LiteralPath $targetFile) -and -not $Force) {
    Write-Host "Es existiert bereits eine Admin-Policy: $targetFile"
    Write-Host "Vorhandener Inhalt:"
    Get-Content -LiteralPath $targetFile | ForEach-Object { Write-Host $_ }
    $answer = Read-Host "Policy vollstaendig ersetzen? [j/N]"
    if ($answer.ToLowerInvariant() -notin @("j", "ja", "y", "yes")) {
        Write-Host "Abgebrochen."
        exit 0
    }
}

function Normalize-Hosts([string[]]$Hosts, [switch]$IncludeLocal) {
    $values = @()
    if ($IncludeLocal) {
        $values += @("localhost", "127.0.0.1", "::1")
    }
    foreach ($hostName in @($Hosts)) {
        if (-not [string]::IsNullOrWhiteSpace($hostName)) {
            $values += $hostName.Trim().TrimEnd(".").ToLowerInvariant()
        }
    }
    return @($values | Select-Object -Unique)
}

function Toml-String([string]$Value) {
    if ($Value -match '[\x00-\x1F\x7F]') {
        throw "Hostnamen duerfen keine Steuerzeichen enthalten."
    }
    return '"' + $Value.Replace('\', '\\').Replace('"', '\"') + '"'
}

function Toml-Array([AllowNull()][string[]]$Values) {
    $items = @($Values | Where-Object { $null -ne $_ -and $_ -ne "" })
    if ($items.Count -eq 0) {
        return "[]"
    }
    return "[" + (($items | ForEach-Object { Toml-String $_ }) -join ", ") + "]"
}

function Invoke-Icacls([string[]]$Arguments, [string]$Description) {
    & icacls.exe @Arguments | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "$Description konnte nicht gesetzt werden (icacls Exit-Code $LASTEXITCODE)."
    }
}

function Invoke-Takeown([string]$Path, [string]$Description) {
    & takeown.exe /F $Path /A | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "$Description konnte nicht uebernommen werden (takeown Exit-Code $LASTEXITCODE)."
    }
}

# MoveFileEx with REPLACE_EXISTING and without COPY_ALLOWED renames the
# protected staged file on the same volume. File.Replace would preserve the
# destination DACL, which is not trusted during initial setup or repair.
function Move-ProtectedPolicy([string]$Source, [string]$Destination) {
    if (-not ("CliAgent.PolicyFileMove" -as [type])) {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
namespace CliAgent {
    public static class PolicyFileMove {
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool MoveFileEx(string existingFile, string newFile, uint flags);
    }
}
"@
    }
    # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
    if (-not [CliAgent.PolicyFileMove]::MoveFileEx($Source, $Destination, 9)) {
        $errorCode = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
        throw (New-Object ComponentModel.Win32Exception($errorCode))
    }
}

# Use the platform ACL APIs rather than PowerShell module autoloading.
# Windows PowerShell 5.1 uses .NET Framework; PowerShell 7 uses the
# FileSystemAclExtensions methods on modern .NET.
function Get-PolicyFileAcl([string]$Path) {
    if ($PSVersionTable.PSEdition -eq "Desktop") {
        return [IO.File]::GetAccessControl($Path)
    }
    return [IO.FileSystemAclExtensions]::GetAccessControl([IO.FileInfo]::new($Path))
}

function Assert-ProtectedPolicyAcl([string]$Path) {
    $acl = Get-PolicyFileAcl -Path $Path
    $sidType = [Security.Principal.SecurityIdentifier]
    $adminSid = 'S-1-5-32-544'
    $systemSid = 'S-1-5-18'
    $usersSid = 'S-1-5-32-545'
    if (-not $acl.AreAccessRulesProtected -or $acl.GetOwner($sidType).Value -ne $adminSid) {
        throw "Die Policy-Datei hat keinen geschuetzten ACL/Administratorbesitzer."
    }
    $rules = @($acl.GetAccessRules($true, $true, $sidType))
    if ($rules.Count -ne 3) {
        throw "Die Policy-Datei hat unerwartete ACL-Eintraege."
    }
    $seen = @{}
    foreach ($rule in $rules) {
        $sid = $rule.IdentityReference.Value
        if ($seen.ContainsKey($sid) -or $rule.IsInherited -or
                $rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) {
            throw "Die Policy-Datei hat unerwartete ACL-Eintraege."
        }
        $seen[$sid] = $true
        if ($sid -in @($adminSid, $systemSid)) {
            if ($rule.FileSystemRights -ne [Security.AccessControl.FileSystemRights]::FullControl) {
                throw "Die Policy-Datei hat unerwartete Administratorrechte."
            }
        } elseif ($sid -eq $usersSid) {
            if ($rule.FileSystemRights -notin @([Security.AccessControl.FileSystemRights]::Read, ([Security.AccessControl.FileSystemRights]::Read -bor [Security.AccessControl.FileSystemRights]::Synchronize))) {
                throw "Normale Benutzer duerfen die Policy nur lesen."
            }
        } else {
            throw "Die Policy-Datei hat einen unerwarteten ACL-Prinzipal."
        }
    }
}

function Write-PolicyContent([IO.FileStream]$Stream, [string]$Content) {
    # BOM-free UTF-8 for both Windows PowerShell 5.1 and modern PowerShell.
    $encoding = New-Object System.Text.UTF8Encoding($false, $true)
    $bytes = $encoding.GetBytes($Content)
    $Stream.Write($bytes, 0, $bytes.Length)
    $Stream.Flush($true)
}

# Requires the already protected target directory. Do not delete, truncate,
# or alter the old file before staging, validation and the atomic rename.
function Publish-AdminPolicy([string]$Directory, [string]$Destination, [string]$Content) {
    Assert-NotReparsePoint -Path $Directory -Description "Der Admin-Policy-Ordner"
    Assert-NotReparsePoint -Path $Destination -Description "Die Admin-Policy-Datei"
    $staged = Join-Path $Directory (".admin_config." + [Guid]::NewGuid().ToString("N") + ".tmp")
    $stream = [IO.File]::Open($staged, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try {
        try {
            Write-PolicyContent -Stream $stream -Content $Content
        } finally {
            $stream.Dispose()
        }
        Invoke-Takeown -Path $staged -Description "Der Besitz der neuen Policy-Datei"
        Invoke-Icacls -Arguments @($staged, "/inheritance:r") -Description "Die ACL-Vererbung der neuen Policy-Datei"
        Invoke-Icacls -Arguments @(
            $staged,
            "/grant:r",
            '*S-1-5-32-544:(F)',
            '*S-1-5-18:(F)',
            '*S-1-5-32-545:(R)'
        ) -Description "Die ACL der neuen Policy-Datei"
        Assert-ProtectedPolicyAcl -Path $staged
        $encoding = New-Object System.Text.UTF8Encoding($false, $true)
        if ([IO.File]::ReadAllText($staged, $encoding) -cne $Content) {
            throw "Der Inhalt der neuen Policy-Datei stimmt nicht ueberein."
        }
        Assert-NotReparsePoint -Path $Destination -Description "Die Admin-Policy-Datei"
        Move-ProtectedPolicy -Source $staged -Destination $Destination
    } finally {
        if (Test-Path -LiteralPath $staged) {
            Remove-Item -LiteralPath $staged -Force
        }
    }
}

if ([string]::IsNullOrWhiteSpace($LlmHost)) {
    $LlmHost = Read-Host "Zusaetzlich erlaubter LLM-Host (leer = nur localhost)"
}

$modelHosts = @(Normalize-Hosts -Hosts @($LlmHost) -IncludeLocal)
$mcpAllowedHosts = @(Normalize-Hosts -Hosts $McpHosts -IncludeLocal)
$webAllowedHosts = @(Normalize-Hosts -Hosts $WebHosts)

$content = @"
# cli-agent machine-wide security policy
# Generated by scripts/setup-admin-config.ps1.
# Changes to this file require administrator privileges and are security-relevant.

[network]
model_allowed_hosts = $(Toml-Array $modelHosts)
mcp_allowed_hosts = $(Toml-Array $mcpAllowedHosts)
web_allowed_hosts = $(Toml-Array $webAllowedHosts)

# Local OpenTelemetry export is administratively disabled by default.
[telemetry]
enabled = false

# Enable local metadata-only security audit output; remote export remains disabled.
[security_audit]
enabled = true
revision = "default"

# Require AI-origin labels for explicit model output files.
[output]
minimum_ai_label = "inline"

# External stdio MCP servers are intentionally not generated by this convenience
# script. Every such server must be defined individually as a concrete
# [[mcp.trusted_servers]] launch profile by an administrator. HTTP MCPs need a
# trusted-server entry only for explicit instruction trust or permanent pinned
# tool auto-approvals. See admin_config.example.toml.
"@

New-Item -ItemType Directory -Path $targetDirectory -Force | Out-Null
Assert-NotReparsePoint -Path $targetDirectory -Description "Der Admin-Policy-Ordner"

# A normal user may have pre-created the directory with explicit ACEs for their
# own SID. Take ownership, reset the DACL to inherited defaults, then remove
# inheritance before granting only the intended principals. This prevents stale
# explicit ACEs from surviving the setup.
Invoke-Takeown -Path $targetDirectory -Description "Der Besitz von $targetDirectory"
Invoke-Icacls -Arguments @($targetDirectory, "/reset") -Description "Die ACL fuer $targetDirectory"
Invoke-Icacls -Arguments @($targetDirectory, "/inheritance:r") -Description "Die ACL-Vererbung fuer $targetDirectory"
Invoke-Icacls -Arguments @(
    $targetDirectory,
    "/grant:r",
    '*S-1-5-32-544:(OI)(CI)(F)',
    '*S-1-5-18:(OI)(CI)(F)',
    '*S-1-5-32-545:(OI)(CI)(RX)'
) -Description "Die ACL fuer $targetDirectory"

# Fully stage and secure the replacement before publishing it. Any staging or
# rename error leaves an existing valid policy in place (and fails setup).
Publish-AdminPolicy -Directory $targetDirectory -Destination $targetFile -Content $content

Write-Host "Admin-Policy geschrieben: $targetFile"
Write-Host "Normale Benutzer koennen die Policy lesen, aber weder die Datei noch ihren Policy-Ordner ohne erhoehte Rechte veraendern."

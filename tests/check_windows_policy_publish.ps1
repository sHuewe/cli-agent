# Execute only the production helper definitions, against a disposable directory.
# Never touch the machine's actual policy path.
param([string]$SetupScript, [string]$TestDirectory)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($SetupScript, [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) { throw "Setup script contains parse errors: $errors" }
$functions = $ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $false)
. ([scriptblock]::Create(($functions | ForEach-Object { $_.Extent.Text }) -join "`n"))

$directory = Join-Path $TestDirectory 'policy'
New-Item -ItemType Directory -Path $directory | Out-Null
Invoke-Takeown -Path $directory -Description 'Test directory ownership'
Invoke-Icacls -Arguments @($directory, '/inheritance:r') -Description 'Test directory inheritance'
Invoke-Icacls -Arguments @($directory, '/grant:r', '*S-1-5-32-544:(OI)(CI)(F)', '*S-1-5-18:(OI)(CI)(F)', '*S-1-5-32-545:(OI)(CI)(RX)') -Description 'Test directory ACL'
$policy = Join-Path $directory 'admin_config.toml'
$original = @"
[network]
model_allowed_hosts = []
mcp_allowed_hosts = []
[security_audit]
enabled = true
[output]
minimum_ai_label = "inline"
"@
$replacement = @"
[network]
model_allowed_hosts = ["localhost"]
mcp_allowed_hosts = []
[security_audit]
enabled = false
"@

Publish-AdminPolicy -Directory $directory -Destination $policy -Content $original
Assert-ProtectedPolicyAcl -Path $policy
# Compare the exact bytes and complete non-audit ACL without depending on
# module autoloading (notably when started by another PowerShell edition).
$originalBytes = [Convert]::ToBase64String([IO.File]::ReadAllBytes($policy))
$sections = (
    [Security.AccessControl.AccessControlSections]::Access -bor
    [Security.AccessControl.AccessControlSections]::Owner -bor
    [Security.AccessControl.AccessControlSections]::Group
)
$sddl = (Get-PolicyFileAcl -Path $policy).GetSecurityDescriptorSddlForm($sections)

function Assert-Unchanged([string]$SnapshotName) {
    if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($policy)) -cne $originalBytes -or
            (Get-PolicyFileAcl -Path $policy).GetSecurityDescriptorSddlForm($sections) -cne $sddl) {
        throw 'Prior policy bytes or ACL changed after a failed update.'
    }
    if (@(Get-ChildItem -LiteralPath $directory -Force).Count -ne 1) {
        throw 'Failed update left a staging file.'
    }
    Copy-Item -LiteralPath $policy -Destination (Join-Path $TestDirectory $SnapshotName)
}

# Inject a realistic partial write followed by failure. Restore the original
# function before testing real replacement behavior.
$write = (Get-Command Write-PolicyContent -CommandType Function).ScriptBlock
function Write-PolicyContent([IO.FileStream]$Stream, [string]$Content) {
    $Stream.WriteByte(0)
    throw 'Simulated staging write failure'
}
$failed = $false
try {
    Publish-AdminPolicy -Directory $directory -Destination $policy -Content $replacement
} catch {
    if ($_.Exception.Message -notmatch 'Simulated staging write failure') { throw }
    $failed = $true
} finally {
    Set-Item Function:Write-PolicyContent -Value $write
}
if (-not $failed) { throw 'Expected a write failure.' }
Assert-Unchanged 'after-write-failure.toml'

# A reader denying FILE_SHARE_DELETE forces the actual Windows rename to fail.
$reader = [IO.File]::Open($policy, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
$failed = $false
try {
    Publish-AdminPolicy -Directory $directory -Destination $policy -Content $replacement
} catch {
    if ($_.Exception -isnot [ComponentModel.Win32Exception]) { throw }
    $failed = $true
} finally {
    $reader.Dispose()
}
if (-not $failed) { throw 'Expected a rename failure.' }
Assert-Unchanged 'after-rename-failure.toml'

# Repair a legacy/unsafe destination ACL without inheriting its explicit ACEs.
Invoke-Icacls -Arguments @($policy, '/grant:r', '*S-1-5-32-545:(M)') -Description 'Simulated unsafe legacy ACL'
Publish-AdminPolicy -Directory $directory -Destination $policy -Content $replacement
Assert-ProtectedPolicyAcl -Path $policy
if ([IO.File]::ReadAllText($policy) -cne $replacement) { throw 'Replacement failed.' }
if (@(Get-ChildItem -LiteralPath $directory -Force).Count -ne 1) { throw 'Unexpected staging residue.' }
Copy-Item -LiteralPath $policy -Destination (Join-Path $TestDirectory 'replacement.toml')

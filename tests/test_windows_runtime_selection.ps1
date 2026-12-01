# Check the real selection function without touching Windows Update or downloading a package.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$bootstrap = Join-Path (Split-Path -Parent $PSScriptRoot) 'customer/bootstrap.ps1'
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($bootstrap, [ref]$null, [ref]$errors)
if ($errors) { throw ($errors | Out-String) }
$selection = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-OpenSshBinaries'
}, $false)
. ([scriptblock]::Create($selection.Extent.Text))

$script:installed = $false
$script:failZip = $false
$script:calls = [Collections.Generic.List[string]]::new()
function Find-InstalledOpenSshBinaries {
    if ($script:installed) { return 'system' }
}
function Get-CompatibilityOpenSshBinaries {
    $script:calls.Add('zip')
    if ($script:failZip) { throw 'Wrong checksum' }
    return 'zip'
}
function Get-NetFirewallRule { param($Name) return $null }
function Disable-NewOpenSshFirewallRule([bool]$Preexisting) { $script:calls.Add('firewall') }
function Install-OpenSshCapability([string]$Name) {
    $script:calls.Add($Name)
    $script:installed = $true
}

$configuration = @{ windows_openssh_url = 'https://edge.example.com/OpenSSH-Win64.zip'
    windows_openssh_version = 'test'; windows_openssh_sha256 = 'abcdef' }
foreach ($requiresCompatibility in @($true, $false)) {
    $script:installed = $true
    $script:calls.Clear()
    if ((Get-OpenSshBinaries $requiresCompatibility) -cne 'system' -or $script:calls.Count) {
        throw 'A complete installed runtime was not preferred.'
    }
    $script:installed = $false
    if ((Get-OpenSshBinaries $requiresCompatibility) -cne 'zip' -or ($script:calls -join ',') -cne 'zip') {
        throw 'A configured ZIP did not take priority over system capabilities.'
    }
    $script:calls.Clear()
    $script:failZip = $true
    try {
        Get-OpenSshBinaries $requiresCompatibility
        throw 'Configured ZIP failure did not propagate.'
    } catch {
        if ($_.Exception.Message -cne 'Wrong checksum' -or ($script:calls -join ',') -cne 'zip') { throw }
    } finally { $script:failZip = $false }
}
$configuration = @{ windows_openssh_url = ''; windows_openssh_version = ''; windows_openssh_sha256 = '' }
$script:calls.Clear()
if ((Get-OpenSshBinaries $false) -cne 'system' -or
    ($script:calls -join ',') -cne 'OpenSSH.Server~~~~0.0.1.0,firewall,OpenSSH.Client~~~~0.0.1.0') {
    throw 'Expected Features on Demand and firewall handling when no ZIP is configured.'
}
$script:installed = $false
$script:calls.Clear()
try {
    Get-OpenSshBinaries $true
    throw 'Expected Server 2016 to require an existing installation or pinned ZIP.'
} catch {
    if ($_.Exception.Message -notlike 'Windows Server 2016 requires*' -or $script:calls.Count) { throw }
}
$versionProbe = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-OpenSshSourcePenaltySupport'
}, $false)
. ([scriptblock]::Create($versionProbe.Extent.Text))
$ssh = Get-Command ssh -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($ssh -and (Get-OpenSshSourcePenaltySupport $ssh.Source) -isnot [bool]) {
    throw 'The selected SSH version did not produce a source-penalty decision.'
}
Write-Output 'Windows runtime selection matrix passed.'

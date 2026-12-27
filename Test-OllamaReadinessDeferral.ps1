#requires -Version 7.0
param([Parameter(Mandatory)][string]$Path)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw $errors[0].Message }
$cycle = $ast.Find({ param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Invoke-InferenceCycle'
}, $true)
if (-not $cycle) { throw 'Readiness cycle function is missing.' }
. ([scriptblock]::Create($cycle.Extent.Text))

function Write-Log {}
function Get-AwacProbeDeferral {
    if ($script:deferrals.Count) { $script:deferrals.Dequeue() }
}
function Wait-RecoveryTick([double]$Deadline) {
    if ($Deadline -lt $script:minimumDeadline -or $Deadline -gt $script:maximumDeadline) { throw "Unexpected deadline: $Deadline" }
    $script:waits++
    return $script:waits -le $script:allowedWaits
}
function Test-Inference {
    $script:checks++
    if ($script:inference.Count) { return $script:inference.Dequeue() }
    [pscustomobject]@{Up=$true; MissingModel=$false; Message='Verified inference'}
}
function Send-Push([bool]$Up) {
    $script:pushes.Add($Up)
    return $true
}
function Get-RecoveryDeadline {275.0}

function Check-Cycle($Signals, $Waits, $Checks, $Pushes, $Inference=@(), $AllowedWaits=1, $MaximumDeadline=55, $ExitCode=0, $MinimumDeadline=0) {
    $script:deferrals = [Collections.Generic.Queue[string]]::new()
    foreach ($signal in $Signals) { $script:deferrals.Enqueue($signal) }
    $script:inference = [Collections.Generic.Queue[object]]::new()
    foreach ($probe in $Inference) { $script:inference.Enqueue($probe) }
    $script:pushes = [Collections.Generic.List[bool]]::new()
    $script:waits = $script:checks = 0
    $script:allowedWaits = $AllowedWaits
    $script:maximumDeadline = $MaximumDeadline
    $script:minimumDeadline = $MinimumDeadline
    $script:clock = [Diagnostics.Stopwatch]::StartNew()
    $result = Invoke-InferenceCycle
    if ($result -ne $ExitCode -or $script:waits -ne $Waits -or $script:checks -ne $Checks -or
        ($script:pushes -join ',') -cne ($Pushes -join ',')) {
        throw "Unexpected readiness cycle result for $($Signals -join ', '): exit=$result waits=$script:waits checks=$script:checks pushes=$script:pushes"
    }
}

Check-Cycle @('AWAC is already serving inference') 1 1 @($true)
Check-Cycle @('AWAC is already serving inference', 'AWAC is already serving inference') 2 0 @()
Check-Cycle @('AWAC is already serving inference', 'AWAC ingress is fenced') 1 0 @()
Check-Cycle @('AWAC maintenance or mode transition is active') 0 0 @()

$missing = [pscustomobject]@{Up=$false; MissingModel=$true; Message='Model is not loaded'}
$failure = [pscustomobject]@{Up=$false; MissingModel=$false; Message='Request failed'}
Check-Cycle @('', 'AWAC is already serving inference', '') 2 2 @($true) @($missing) 2 150 -MinimumDeadline 120
Check-Cycle @('', 'AWAC maintenance or mode transition is active') 0 1 @() @($missing) 1 150
Check-Cycle @('', '', '') 2 1 @($false) @($missing) 0 275 2
Check-Cycle @('', '', 'AWAC is already serving inference', '') 2 2 @($false, $true) @($failure) 2 275
Write-Output 'PASS: bounded startup and busy recovery, honest DOWN for persistent failure, and genuine inference before UP.'

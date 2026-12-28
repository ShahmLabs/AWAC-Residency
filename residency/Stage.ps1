# Assemble the flat runtime expected by the installed scripts.
[CmdletBinding()]
param([string]$Destination = (Join-Path ([IO.Path]::GetTempPath()) ('AWAC-Residency-' + [guid]::NewGuid())))
$ErrorActionPreference = 'Stop'
$target = New-Item -ItemType Directory -Path $Destination
$folders = @(
    'patches'
    'deployment/profiles'
    'benchmarks'
    'validation'
    'configuration'
    'relay'
    'integration'
    'activation'
    'gateway'
    'runtime'
    'scheduling'
    'controller'
)
foreach ($folder in $folders) {
    $source = Join-Path $PSScriptRoot $folder
    foreach ($file in Get-ChildItem -LiteralPath $source -File -Force) {
        if ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Linked input $file" }
        [IO.File]::Copy($file.FullName, (Join-Path $target.FullName $file.Name))
    }
}
foreach ($folder in 'tests','gemma12','host-baseline','mcp','open-webui-compaction') {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $folder) -Destination $target.FullName -Recurse
}
$inputs = Join-Path $PSScriptRoot 'local'
if (Test-Path -LiteralPath $inputs) {
    foreach ($file in Get-ChildItem -LiteralPath $inputs -File) {
        [IO.File]::Copy($file.FullName, (Join-Path $target.FullName $file.Name))
    }
}
$target.FullName

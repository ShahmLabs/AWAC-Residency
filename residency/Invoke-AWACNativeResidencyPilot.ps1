#Requires -Version 7.0
#Requires -RunAsAdministrator
[CmdletBinding(DefaultParameterSetName='Transition')]
param(
    [Parameter(Mandatory,ParameterSetName='Recovery')][switch]$Recovery,
    [Parameter(Mandatory,ParameterSetName='Gateway')][switch]$Gateway,
    [Parameter(Mandatory,ParameterSetName='DirectIO')][switch]$DirectIO,
    [Parameter(Mandatory,ParameterSetName='Watch')][switch]$Watch
)
$ErrorActionPreference = 'Stop'
$python = Join-Path 'C:/Program Files/AWAC' '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'AWAC Python missing' }
$evidence = Join-Path $PSScriptRoot 'evidence'
New-Item -Path $evidence -ItemType Directory -Force | Out-Null
$pilot = Join-Path $PSScriptRoot 'pilot.py'
$mode = if ($Recovery) { 'recovery' } elseif ($Gateway) { 'gateway' } elseif ($Watch) { 'watch-dio' } elseif ($DirectIO) { 'transition-dio' } else { 'transition' }
& $python -I -B -c 'import sys,runpy; from pathlib import Path; p=Path(sys.argv[1]).resolve(); sys.path.insert(0,str(p.parent)); sys.argv=[str(p),*sys.argv[2:]]; runpy.run_path(str(p),run_name="__main__")' $pilot $evidence $mode
exit $LASTEXITCODE

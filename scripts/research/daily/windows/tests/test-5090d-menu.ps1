# Windows PowerShell: check the picker-to-Daily handoff without running WSL or a model.
param([string]$Launcher = (Join-Path (Split-Path $PSScriptRoot -Parent) 'uaea.ps1'))
$ErrorActionPreference = 'Stop'
. $Launcher -Distro fixture -DailyDir '/fixture/scripts/research/daily' -LauncherProfile 5090d

if ($script:goalMode -ne 'baseline' -or $launchModes.Count -ne 1) { throw 'Unexpected 5090D defaults' }
$keys = @(Get-PickerActions @{} @{} $true $false).Key
if ('K' -in $keys -or 'M' -notin $keys) { throw 'Incorrect 5090D settings menu' }
function Capture-Launch {
    $script:received = $args
    $script:LASTEXITCODE = 0
}
$WslExe = 'Capture-Launch'
foreach ($mode in 'baseline','shadow_capture','guarded_projection') {
    $script:goalMode = $mode
    $source = if ($mode -eq 'guarded_projection') { '/data/profile/runs/turn-1' } else { '' }
    $expected = @('-d','fixture','--exec','python3','-B',
        '/fixture/scripts/research/daily/../../h3_harness_interactive_repl.py',
        '--profile','5090d','--rtx-harness','0.177.0','--rtx-daily','menu',
        '--rtx-session','archive_1','--rtx-goal-mode',$mode)
    if ($source) { $expected += @('--branch-from',$source) }
    $expected += @('--expected-profile','identity-1')
    Invoke-Daily 'archive_1' $source 'identity-1'
    if (($script:received -join '|') -cne ($expected -join '|')) { throw "Unexpected launch arguments: $script:received" }
    Write-Host "PASS 5090D $mode picker handoff"
}

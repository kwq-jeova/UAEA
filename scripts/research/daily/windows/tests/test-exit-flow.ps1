# Run in a Windows PowerShell console. No model, WSL process or real session is used.
param([string]$Launcher = (Join-Path (Split-Path $PSScriptRoot -Parent) 'uaea.ps1'))
$ErrorActionPreference = 'Stop'
. $Launcher -Distro fixture -DailyDir '/fixture/daily'

function Next-Key {
    if (!$script:keyQueue.Count) { throw 'Unexpected key request' }
    $script:keyQueue.Dequeue()
}
function Read-MenuKey { Next-Key }
function Read-SessionMenu {
    $script:lists++
    Next-Key
}
function Get-SessionList {
    @{sessions=@(@{name='saved'; hidden=$false; last_activity=1})}
}
function Get-ModelState {
    @{state=$script:state; stop_allowed=($script:state -eq 'ready'); run_id='guard-A'}
}
function Read-Host { $script:answer }
function Read-NewName { 'new-session' }
function Invoke-UaeaJson([string]$Tool, [string[]]$CommandArgs) {
    switch ("$Tool/$($CommandArgs[0])") {
        'session_manager/resume-plan' {
            return @{mode=$script:plan; source='/checkpoint'; profile_identity='old-id'}
        }
        'session_manager/new' { return @{profile_identity='new-id'} }
        'launcher_service/stop' {
            if (($CommandArgs -join ' ') -ne 'stop --run-id guard-A') { throw 'Wrong Guard target' }
            $script:stops++
            if ($script:receipt -eq 'fault') { throw 'Test Guard unavailable' }
            if ($script:receipt -eq 'guard-A') { $script:state='stopped' }
            return @{state='stopped'; run_id=$script:receipt}
        }
        default { $script:unexpected += "$Tool/$($CommandArgs[0])"; throw 'Unexpected backend call' }
    }
}
function Invoke-Daily([string]$Name, [string]$Source, [string]$Identity) {
    $script:launches += "$Name|$Source|$Identity"
}

function Test-MenuCase($Label, $Keys, $ExpectedLaunches, $ExpectedStops, $ExpectedLists,
                       $Plan='resume', $Answer='y', $Receipt='guard-A', $State='ready') {
    $script:keyQueue = [Collections.Generic.Queue[string]]::new()
    foreach ($key in $Keys) { $script:keyQueue.Enqueue($key) }
    $script:lists=0; $script:stops=0; $script:launches=@(); $script:unexpected=@()
    $script:state=$State; $script:plan=$Plan; $script:answer=$Answer; $script:receipt=$Receipt
    Show-Launcher $false
    if (($launches -join ';') -ne ($ExpectedLaunches -join ';') -or $stops -ne $ExpectedStops -or
        $lists -ne $ExpectedLists -or $unexpected.Count -or $keyQueue.Count) {
        throw "$Label failed: launches=$launches, stops=$stops, lists=$lists, unexpected=$unexpected, keys left=$($keyQueue.Count)"
    }
    Write-Output "PASS $Label"
}

$old='saved||old-id'
Test-MenuCase 'Enter after quit exits' @('Enter','Enter') @($old) 0 1
Test-MenuCase 'Esc after quit exits' @('Enter','Escape') @($old) 0 1
Test-MenuCase 'M intentionally returns to the list' @('Enter','M','Enter','Enter') @($old,$old) 0 2
Test-MenuCase 'stop after quit returns to shell' @('Enter','T') @($old) 1 1
Test-MenuCase 'stop from list returns to shell' @('T') @() 1 1
Test-MenuCase 'decline stop, Enter safely exits' @('Enter','T','Enter') @($old) 0 1 -Answer ''
Test-MenuCase 'failed stop, Enter safely exits' @('T','Enter') @() 1 1 -Receipt 'fault'
Test-MenuCase 'mismatched receipt stays in exit options' @('T','M','Escape') @() 1 2 -Receipt 'guard-B'
Test-MenuCase 'unverified service, Enter safely exits' @('T','Enter') @() 0 1 -State 'blocked'
Test-MenuCase 'stopped service is left stopped' @('T') @() 0 1 -State 'stopped'
Test-MenuCase 'new session also uses exit options' @('N','Enter') @('new-session||new-id') 0 1
Test-MenuCase 'checkpoint branch also uses exit options' @('Enter','Enter') @('new-session|/checkpoint|new-id') 0 1 -Plan 'branch'

# The status shortcut must re-read the Guard even if the header already showed ready.
# These two English-only fixtures can run in both WinPS 5.1 and PowerShell 7.
function Read-SessionMenu {
    if (!$args[5].Contains('G')) { throw 'Status shortcut is missing from the legend' }
    $script:displayStates += $args[2].state
    Write-Host $args[8].Notice
    Next-Key
}
function Get-ModelState {
    $script:queries++
    switch ($script:queries) {
        1 { return @{state='ready'; detail='initial-header'} }
        2 { return @{state='stopped'; detail='new-stop-observation'} }
        3 { throw 'missing-guard-status' }
        default { throw 'Unexpected extra status query' }
    }
}
foreach ($removed in @($false,$true)) {
    $script:displayStates=@(); $script:queries=0; $script:unexpected=@(); $script:launches=@(); $script:stops=0
    $script:keyQueue=[Collections.Generic.Queue[string]]::new()
    foreach ($key in @('G','G','Enter','Escape')) { $script:keyQueue.Enqueue($key) }
    if ($removed) { $script:keyQueue.Enqueue('Escape') }
    $shown = (Show-Launcher $removed 6>&1 | Out-String)
    $frames = if ($removed) { 'ready,stopped,blocked,blocked' } else { 'ready,stopped,blocked' }
    if ($queries -ne 3 -or ($displayStates -join ',') -ne $frames -or $keyQueue.Count -or
        $unexpected.Count -or $stops -or $launches.Count -or
        !$shown.Contains('new-stop-observation') -or !$shown.Contains('missing-guard-status')) {
        throw "Status shortcut failed: removed=$removed frames=$displayStates queries=$queries"
    }
    Write-Output "PASS read-only live status (removed=$removed)"
}

# Run in an idle Windows PowerShell console. Only the Guard replies and keys are simulated.
param([string]$Launcher = (Join-Path (Split-Path $PSScriptRoot -Parent) 'uaea.ps1'))
$ErrorActionPreference = 'Stop'
. $Launcher -Distro fixture -DailyDir '/fixture/daily'

function Get-SessionList {
    $script:lists++
    return @{sessions=@()}
}
function Get-ModelState {
    if (!$script:states.Count) { $script:unexpected++; throw 'Unexpected status query' }
    $state = $script:states.Dequeue()
    if ($state -eq 'error') { throw 'Guard status unavailable (fixture)' }
    [pscustomobject]@{state=$state; detail="checked-$state"}
}
function Invoke-UaeaJson([string]$Tool, [string[]]$CommandArgs) {
    if ("$Tool/$($CommandArgs -join ' ')" -ne 'launcher_service/start') {
        $script:unexpected++; throw 'Unexpected backend action'
    }
    $script:starts++
    return [pscustomobject]@{state='starting'; detail='accepted-start'}
}
function Read-MenuKey {
    if (!$script:keys.Count) { throw 'Unexpected input required' }
    return $script:keys.Dequeue()
}

function Test-Startup($Name, $States, $Keys, $ExpectedStarts, $ExpectedText, [bool]$ExpectedReady) {
    $script:states = [Collections.Generic.Queue[string]]::new()
    foreach ($state in $States) { $script:states.Enqueue($state) }
    $script:keys = [Collections.Generic.Queue[string]]::new()
    foreach ($key in $Keys) { $script:keys.Enqueue($key) }
    $script:unexpected=0; $script:lists=0; $script:starts=0
    $output = (Show-Launcher $false 6>&1 | Out-String)
    $ready = $output.Contains('已就绪，可以开始对话')
    if ($unexpected -or $lists -ne 1 -or $starts -ne $ExpectedStarts -or $script:keys.Count -or $script:states.Count -or
        $ready -ne $ExpectedReady -or !$output.Contains($ExpectedText)) {
        throw "$Name failed: unexpected=$unexpected lists=$lists starts=$starts left=$($script:keys.Count)/$($script:states.Count) ready=$ready"
    }
    Write-Output "PASS $Name"
}

Test-Startup 'press S and receive verified ready without another key' @('stopped','stopped','starting','ready') @('S','Escape') 1 'checked-ready' $true
Test-Startup 'open menu while Guard is starting' @('starting','ready') @('Escape') 0 'checked-ready' $true
Test-Startup 'already online does not dispatch another start' @('ready','ready') @('S','Escape') 0 'checked-ready' $true
Test-Startup 'stopped before ready' @('stopped','stopped','stopped') @('S','Escape') 1 'checked-stopped' $false
Test-Startup 'failed observation is not a readiness receipt' @('stopped','stopped','error') @('S','Escape') 1 'Guard status unavailable (fixture)' $false

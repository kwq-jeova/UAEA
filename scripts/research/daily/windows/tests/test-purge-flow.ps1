# Exercise the removed-list menu with temporary in-memory session state.
param([string]$Launcher = (Join-Path (Split-Path $PSScriptRoot -Parent) 'uaea.ps1'))
$ErrorActionPreference = 'Stop'
. $Launcher -Distro fixture -DailyDir '/fixture/daily'

function Get-ModelState { @{state='stopped'} }
function Get-SessionList {
    $script:lists++
    $rows = @(if ($script:exists) { @{name='sample'; hidden=$true; managed=$true; last_activity=1} })
    @{sessions=$rows}
}
function Read-SessionMenu($Items) {
    $script:frames += $Items.Count
    if (!$script:keys.Count) { throw 'Unexpected menu input' }
    $script:keys.Dequeue()
}
function Wait-Menu { $script:notices++ }
function Read-Host { $script:confirmations++; $script:answer }
function Invoke-UaeaJson([string]$Tool, [string[]]$CommandArgs) {
    if ($Tool -ne 'session_manager') { throw 'Unexpected tool' }
    switch ($CommandArgs -join ' ') {
        'purge-plan sample' {
            $script:plans++
            if ($script:blocked) {
                $why = '外部审计依赖未核清或核准已过期'
                return @{allowed=$false; reason=$why; blockers=@($why); fingerprint='sample-fingerprint'}
            }
            return @{allowed=$true; token='sample-token'; reason='审核通过'}
        }
        'purge sample --token sample-token' {
            $script:purges++
            $script:exists=$false
            return @{name='sample'; deleted=$true}
        }
        default { throw 'Unexpected manager action' }
    }
}

function Test-PurgeFlow($Key, $Blocked, $Answer, $Notice, $ExpectedPrompts, $ExpectedPurges) {
    $script:keys=[Collections.Generic.Queue[string]]::new()
    foreach ($k in @($Key,'Escape','Escape')) { $script:keys.Enqueue($k) }
    $script:exists=$true; $script:blocked=$Blocked; $script:answer=$Answer
    $script:plans=0; $script:purges=0; $script:confirmations=0; $script:notices=0; $script:lists=0; $script:frames=@()
    $output = (Show-Launcher $true 6>&1 | Out-String)
    $expectedFrames = if ($ExpectedPurges) { '1,0,0' } else { '1,1,0' }
    if (!$output.Contains($Notice) -or $plans -ne 1 -or $notices -ne 1 -or $lists -ne 2 -or
        $purges -ne $ExpectedPurges -or $confirmations -ne $ExpectedPrompts -or ($frames -join ',') -ne $expectedFrames) {
        throw "Purge flow failed (key=$Key output=$output frames=$frames plans=$plans purges=$purges)"
    }
    Write-Output "PASS $Key / $Notice"
}
Test-PurgeFlow 'Delete' $true '' '按 I 导入本会话的审计记录' 0 0
Test-PurgeFlow 'P' $false '' '已取消' 1 0
Test-PurgeFlow 'Delete' $false 'Sample' '会话名不匹配' 1 0
Test-PurgeFlow 'P' $false 'sample' '已永久删除 sample' 1 1
Test-PurgeFlow 'Delete' $false 'sample' '已永久删除 sample' 1 1

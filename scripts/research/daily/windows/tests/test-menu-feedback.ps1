# Windows PowerShell console, simulated catalog and Guard. No model or live sessions.
param([string]$Launcher = (Join-Path (Split-Path $PSScriptRoot -Parent) 'uaea.ps1'))
$ErrorActionPreference='Stop'
. $Launcher -Distro fixture -DailyDir '/fixture/daily'

function Check($Test,[string]$Label) {
    if (!$Test) { throw $Label }
    "PASS $Label"
}

$view=New-MenuView
$script:requests=@()
function Start-UaeaJson($Tool,$CommandArgs) {
    if ($Tool -ne 'session_manager' -or $CommandArgs[0] -ne 'resume-plan') { throw 'unexpected command' }
    $script:requests+=$CommandArgs[1]
    @{Process=@{HasExited=$false}; Plan=@{mode='resume';detail='继续已有会话'}}
}
function Receive-UaeaJson($Job) { $Job.Plan }
$a=@{name='old'}; $b=@{name='next'}
Update-RecoveryPreview $view $a $false
Update-RecoveryPreview $view $b $false
Check ($requests.Count -eq 0) 'fast navigation starts no backend job'
Start-Sleep -Milliseconds 320
Update-RecoveryPreview $view $b $false
$oldJob=$view.Pending.Job
Update-RecoveryPreview $view $a $false
$oldJob.Process.HasExited=$true
Update-RecoveryPreview $view $a $false
Check (($requests -join ',') -eq 'next' -and !$view.Preview) 'late result for previous selection discarded'
Start-Sleep -Milliseconds 320
Update-RecoveryPreview $view $a $false
$view.Pending.Job.Plan=@{mode='branch';source='/checkpoint/turn-123';detail='old'}
$view.Pending.Job.Process.HasExited=$true
Update-RecoveryPreview $view $a $false
Check ($view.Preview.Contains('仅可开分支') -and $view.Preview.Contains('turn-123') -and $view.Preview.Contains('末轮不会带入')) 'branch preview names verified checkpoint and excluded turn'
Update-RecoveryPreview $view $a $true
Check (!$view.Preview -and !$view.Target -and $requests.Count -eq 2) 'removed list performs no recovery scan'
Check ((Format-RecoveryPreview @{mode='blocked';detail='会话正在使用'}).Contains('无法续接 · 会话正在使用')) 'blocked preview reports cause'
Check ((Format-RecoveryPreview @{mode='resume';detail='开始尚无交付记录的会话'}).Contains('开始尚无交付记录')) 'empty session preview retains backend explanation'

# Actual menu controller and row renderer. Explicit fake keys; nothing reaches WSL.
function Get-ModelState { @{state='stopped';detail='offline'} }
function Get-SessionList {
    $script:lists++
    $order=if ($lists -eq 1) { 1 } else { 3 }
    @{sessions=@(@{name='A';hidden=$false;last_activity=$order},@{name='B';hidden=$script:hidden;last_activity=2})}
}
function Invoke-UaeaJson($Tool,$CommandArgs) {
    if ($Tool -ne 'session_manager' -or $CommandArgs[1] -ne 'B') { throw 'wrong target' }
    $script:actions += $CommandArgs[0]
    $script:hidden=$CommandArgs[0] -eq 'hide'
    @{name='B';hidden=$script:hidden}
}
function Read-SessionMenuEvent { $script:keys.Dequeue() }
$script:keys=[Collections.Generic.Queue[string]]::new()
foreach ($k in @('F5','X','Tab','R','Escape','Escape')) { $keys.Enqueue($k) }
$script:lists=0; $script:hidden=$false; $script:actions=@()
$shown=(Show-Launcher $false 6>&1 | Out-String)
Check (($actions -join ',') -eq 'hide,restore' -and !$hidden -and $shown.Contains('已移出 B') -and $shown.Contains('已恢复 B') -and $shown.Contains('已刷新')) 'refresh preserves selected identity and hide/restore show receipts'

function Get-SessionLaunch { $script:launches++; throw 'unexpected session launch' }
function Read-MenuKey { 'Enter' }
function Invoke-UaeaJson($Tool,$CommandArgs) {
    if ("$Tool/$CommandArgs" -ne 'launcher_service/start') { throw 'unexpected action' }
    $script:starts++
    @{state='starting';detail='Guard fixture'}
}
$script:starts=0; $script:launches=0
foreach ($k in @('S','Enter','Escape')) { $keys.Enqueue($k) }
$shown=(Show-Launcher $false 6>&1 | Out-String)
Check ($starts -eq 1 -and $launches -eq 0 -and $shown.Contains('启动本地模型？') -and $shown.Contains('启动中 · 已等待')) 'repeat Enter confirms once and never opens selected chat'

# Column order, text widths and discoverability must survive narrow CJK terminals.
$row=@{name='旧课题_采购供应商_第十一轮_阶段总结_保留';last_activity=1730000000;turns=12;bytes=9999;status='需核验'}
foreach ($width in @(17,32,49,50,64,80,104)) {
    $line=Format-PickerRow $row $width $true
    $head=Format-PickerRow $null $width $false
    $hint=Get-PickerHint $false $width
    $fits=(Get-MenuWidthBound $line) -le $width -and (Get-MenuWidthBound $head) -le $width
    $hintsFit=$hint.Contains('F1') -and (Get-MenuWidthBound $hint) -le $width
    $hasDate=$line.Contains((Format-Activity $row.last_activity))
    Check ($line.StartsWith('> 旧') -and $fits -and $hintsFit -and $hasDate -eq ($width -ge 50)) "name first, columns and help fit $width cells"
}
function Read-MenuKey { throw 'Unexpected prompt' }
function Read-SessionMenuEvent {
    if (!$script:keys.Count) { throw 'Unexpected menu input' }
    $script:keys.Dequeue()
}
foreach ($k in @('F1','Escape','Escape')) { $keys.Enqueue($k) }
$help=(Show-Launcher $false 6>&1 | Out-String)
Check ($help.Contains('操作菜单') -and $help.Contains('停止模型并退出') -and $help.Contains('移出列表') -and $launches -eq 0) 'action menu exposes choices; Escape returns without dispatch'

# Select B, hide it by label, restore it from the other menu. No action shortcut.
$script:actions=@(); $script:hidden=$false
function Get-SessionList {
    @{sessions=@([pscustomobject]@{name='A';hidden=$false;last_activity=3},[pscustomobject]@{name='B';hidden=$script:hidden;last_activity=2})}
}
foreach ($k in @('DownArrow','Spacebar','DownArrow','DownArrow','Enter','Spacebar','DownArrow','DownArrow','DownArrow','Enter','Spacebar','Enter','Escape','Escape')) { $keys.Enqueue($k) }
function Invoke-UaeaJson($Tool,$CommandArgs) {
    if ($Tool -ne 'session_manager' -or $CommandArgs[1] -ne 'B') { throw 'wrong target' }
    $script:actions += $CommandArgs[0]
    $script:hidden=$CommandArgs[0] -eq 'hide'
    @{name='B';hidden=$script:hidden}
}
$result=(Show-Launcher $false 6>&1 | Out-String)
Check (($actions -join ',') -eq 'hide,restore' -and !$hidden -and $result.Contains('已恢复 B')) 'Space and arrow selection use the original hide and restore handlers for B'
function Get-SessionList { @{sessions=@()} }
foreach ($k in @('Spacebar','Escape','Escape','Escape')) { $keys.Enqueue($k) }
$result=(Show-Launcher $true 6>&1 | Out-String)
Check ($result.Contains('查看模型状态') -and !$result.Contains('预览永久删除') -and !$result.Contains('恢复会话')) 'empty removed list offers only applicable operations'

# The action menu dispatches M without launching a session or touching the service.
function Read-MenuKey { 'D2' }
foreach ($k in @('Spacebar','M','Escape')) { $keys.Enqueue($k) }
$result=(Show-Launcher $false 6>&1 | Out-String)
Check ($result.Contains('Goal 研究模式') -and $result.Contains('Goal Step 2 OFF') -and $script:goalMode -eq 'shadow_capture' -and $launches -eq 0) 'Space > M updates the Goal status in place'

# Walk across section headings using only arrows. Empty daily list has five
# session operations, three service operations, then the two settings.
$script:LaunchMode='standard'
function Get-ModelState { @{state='other_mode'; running_mode='b1-a'; detail='verified'} }
function Get-SessionList { @{sessions=@()} }
function Read-MenuKey { $script:choiceKeys.Dequeue() }
$script:choiceKeys=[Collections.Generic.Queue[string]]::new()
foreach ($k in @('DownArrow','Enter')) { $choiceKeys.Enqueue($k) }
$keys.Enqueue('Spacebar')
foreach ($n in 1..9) { $keys.Enqueue('DownArrow') }
foreach ($k in @('Enter','Escape')) { $keys.Enqueue($k) }
$result=(Show-Launcher $false 6>&1 | Out-String -Width 256)
Check ($result.Contains('会话操作') -and $result.Contains('模型服务') -and $result.Contains('运行设置') -and $result.Contains('模型缓存档位    1 GiB 标准') -and $result.Contains('Goal 研究模式   Step 2 OFF')) 'three action groups show both setting values'
Check ($result.Contains('下次启动 1 GiB 标准') -and $result.Contains('运行档位 B1 A') -and $script:goalMode -eq 'guarded_projection' -and $choiceKeys.Count -eq 0 -and $launches -eq 0) 'arrow-only navigation selects Goal ON while the verified running service differs from the next start'
# K uses the same keyboard interaction. Stub only the user preference write.
function Save-LaunchMode($Name) { $script:savedChoice=$Name }
foreach ($k in @('DownArrow','Enter','DownArrow','Escape')) { $choiceKeys.Enqueue($k) }
Select-LaunchMode
Select-LaunchMode
Check ($script:savedChoice -eq 'b1-a' -and $script:LaunchMode -eq 'b1-a' -and $script:goalMode -eq 'guarded_projection') 'arrows confirm cache mode, Escape cancels, Goal choice stays independent'

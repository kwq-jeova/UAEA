param(
    [ValidateSet("menu", "sessions", "removed", "list", "status", "storage", "help")]
    [string]$Action = "menu",
    [string]$Distro = $env:UAEA_LAUNCHER_DISTRO,
    [string]$DailyDir = $env:UAEA_DAILY_DIR,
    [ValidateSet('standard','b1-a','b1-b')]
    [string]$LaunchMode
)

$ErrorActionPreference = "Stop"
# A UNC checkout supplies both defaults. An installed command can supply them explicitly.
if ($PSScriptRoot -match '^\\\\(?:wsl\.localhost|wsl\$)\\([^\\]+)\\(.+)\\windows$') {
    if (!$Distro) { $Distro = $Matches[1] }
    if (!$DailyDir) { $DailyDir = '/' + $Matches[2].Replace('\', '/') }
}
if (!$Distro -or !$DailyDir -or !$DailyDir.StartsWith('/')) {
    throw '请指定 WSL 发行版和 Daily 的绝对 Linux 路径。'
}
$DailyDir = $DailyDir.TrimEnd('/')
$WslExe = Join-Path $env:SystemRoot 'System32\wsl.exe'

$launchModes = [ordered]@{
    'standard' = @{Label='1 GiB 标准'; Bundle='bolt-64k-launch'; Dtype=$null; Retention=2112}
    'b1-a' = @{Label='B1 A · 8 GiB（推荐）'; Bundle='bolt-64k-b1-launch'; Dtype='bfloat16'; Retention=2112}
    'b1-b' = @{Label='B1 B · 8 GiB'; Bundle='bolt-64k-b1-launch'; Dtype='float32'; Retention=4160}
}
# This research choice lasts only until the launcher exits.
$script:goalMode = 'baseline'
$goalModes = [ordered]@{
    baseline           = @{Label='关闭'; Detail='传统基线，旁路关闭'}
    shadow_capture     = @{Label='Step 2 OFF'; Detail='对照：后台记录，不向模型投影'}
    guarded_projection = @{Label='Step 2 ON'; Detail='实验：后台记录，启用受控 Goal 尾部投影'}
}
$goalHint = 'Step 1A 登记会话锁定 shadow_capture。要运行 Step 2，请新建独立会话（如 step2_s01）。'
$modeHint = '如提示档位不匹配，请选回服务或旧会话原档位；改用新档位时，请先在原档位停止服务，再以新档位启动并新建会话。'

$modeFile = Join-Path $env:LOCALAPPDATA 'UAEA\launcher\launch-mode.txt'
if (!$PSBoundParameters.ContainsKey('LaunchMode')) {
    try {
        $saved = [IO.File]::ReadAllText($modeFile).Trim()
        if (!$launchModes.Contains($saved)) {
            throw "档位记录无效。请用 uaea -LaunchMode standard 打开，再在菜单选档以重新保存。"
        }
        $LaunchMode = $saved
    } catch [IO.FileNotFoundException] { $LaunchMode='standard' }
      catch [IO.DirectoryNotFoundException] { $LaunchMode='standard' }
}

function Save-LaunchMode([string]$Name) {
    $folder = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($modeFile))
    $temp = Join-Path $folder.FullName ([guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($temp,$Name)
        # Publish one complete selection even when two launcher windows are open.
        try { [IO.File]::Move($temp,$modeFile) }
        catch [IO.IOException] {
            if (!([IO.File]::Exists($modeFile))) { throw }
            [IO.File]::Replace($temp,$modeFile,[System.Management.Automation.Language.NullString]::Value)
        }
    } finally { [IO.File]::Delete($temp) }
}

function Get-LaunchEnvironmentLabel {
    $mode = $launchModes[$script:LaunchMode]
    $dtype = if ($mode.Dtype) { $mode.Dtype } else { '未设置（默认 bfloat16）' }
    "UAEA_LAUNCH_BUNDLE=$($mode.Bundle)  UAEA_B1_MAMBA_SSM_DTYPE=$dtype"
}

function Get-WslPrefix([string]$RunMode=$script:LaunchMode) {
    $mode = $launchModes[$RunMode]
    if (!$mode) { throw "未知运行档位：$RunMode" }
    # Apply after WSLENV import, for this child only. Retention follows the selected dtype.
    @('-d',$Distro,'--exec','/usr/bin/env','-u','UAEA_B1_RETENTION_INTERVAL','-u','UAEA_B1_MAMBA_SSM_DTYPE',
      "UAEA_LAUNCH_BUNDLE=$($mode.Bundle)")
    if ($mode.Dtype) { "UAEA_B1_MAMBA_SSM_DTYPE=$($mode.Dtype)" }
}

function Read-SettingChoice($Title, [string[]]$Labels, [int]$Current, $Hint) {
    Clear-Host
    Write-Host $Title
    Write-Host $Hint
    Write-Host '↑↓ 选择，Enter 确认，Esc 返回。也可以直接按数字。'
    $width=[Math]::Max(1,[Math]::Min([Console]::WindowWidth,[Console]::BufferWidth)-1)
    $frame=@{Top=[Console]::CursorTop; Width=$width; Rows=@{}}
    $cursor=$Current
    while ($true) {
        for ($i=0; $i -lt $Labels.Count; $i++) {
            $marker = if ($i -eq $cursor) { '> ' } else { '  ' }
            $currentMark = if ($i -eq $Current) { '  ← 当前' } else { '' }
            Write-MenuRow $frame $i ("{0}[{1}] {2}{3}" -f $marker,($i+1),$Labels[$i],$currentMark) $null
        }
        $key=Read-MenuKey
        switch ($key) {
            'UpArrow'   { $cursor=[Math]::Max(0,$cursor-1) }
            'DownArrow' { $cursor=[Math]::Min($Labels.Count-1,$cursor+1) }
            'Enter'     { return $cursor }
            'Escape'    { return }
            { $_ -match '^(?:D|NumPad)[123]$' } { return ([int]$key.Substring($key.Length-1)-1) }
        }
    }
}

function Select-LaunchMode {
    $names=@($launchModes.Keys)
    $labels=foreach ($name in $names) {
        $mode=$launchModes[$name]
        $dtype=if ($mode.Dtype) { $mode.Dtype } else { 'bfloat16' }
        "$($mode.Label)   $dtype / $($mode.Retention)"
    }
    $index=Read-SettingChoice '模型缓存档位' $labels ($names.IndexOf($script:LaunchMode.ToLowerInvariant())) '下次启动服务使用；记住选择，当前服务继续运行。'
    if ($null -ne $index) {
        Save-LaunchMode $names[$index]
        $script:LaunchMode=$names[$index]
    }
}

function Select-GoalMode {
    $names=@($goalModes.Keys)
    $labels=foreach ($name in $names) { $goalModes[$name].Label + '   ' + $goalModes[$name].Detail }
    $index=Read-SettingChoice 'Goal 研究模式' $labels ($names.IndexOf($script:goalMode)) ("下次进入 Daily 时使用；重新打开启动器后恢复关闭。" + [Environment]::NewLine + $goalHint)
    if ($null -ne $index) { $script:goalMode=$names[$index] }
}

function ConvertTo-ProcessArgument([string]$Value) {
    # WSL parses its switches before decoding the Linux argv. Leave simple tokens bare.
    if ($Value -and $Value -notmatch '[\s"]') { return $Value }
    '"' + (($Value -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
}

function Get-Printable([string]$Value) {
    ($Value -replace '[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]', ' ').Trim()
}

function Start-UaeaJson([string]$Tool, [string[]]$CommandArgs, [string]$RunMode=$script:LaunchMode) {
    $argv = @(Get-WslPrefix $RunMode) + @('python3', '-B', "$DailyDir/$Tool.py") + $CommandArgs
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $WslExe
    $info.Arguments = ($argv | ForEach-Object { ConvertTo-ProcessArgument $_ }) -join ' '
    $info.UseShellExecute = $false
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.RedirectStandardInput = $true
    $info.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    $info.StandardErrorEncoding = $info.StandardOutputEncoding
    $proc = [Diagnostics.Process]::Start($info)
    try {
        $proc.StandardInput.Close()
        $stdout = $proc.StandardOutput.ReadToEndAsync()
        $stderr = $proc.StandardError.ReadToEndAsync()
        return @{Process=$proc; Stdout=$stdout; Stderr=$stderr; Tool=$Tool}
    } catch { $proc.Dispose(); throw }
}

function Receive-UaeaJson($Job) {
    $proc = $Job.Process
    try {
        $proc.WaitForExit()
        $raw = $Job.Stdout.GetAwaiter().GetResult()
        $err = $Job.Stderr.GetAwaiter().GetResult()
        $value = $null
        if ($raw.Trim()) { $value = ConvertFrom-Json -InputObject $raw }
        if ($proc.ExitCode -ne 0 -or $null -eq $value) {
            $why = @($value.detail, $value.reason, $value.error) | Where-Object { $_ } | Select-Object -First 1
            if (!$why) { $why = $err }
            throw ("{0}（退出码 {1}） {2}" -f $Job.Tool,$proc.ExitCode,(Get-Printable $why))
        }
        return $value
    } finally { $proc.Dispose() }
}

function Invoke-UaeaJson([string]$Tool, [string[]]$CommandArgs, [string]$RunMode=$script:LaunchMode) {
    Receive-UaeaJson (Start-UaeaJson $Tool $CommandArgs $RunMode)
}

function Get-SessionList { Invoke-UaeaJson 'session_manager' @('list') }
function Resolve-ServiceStatus($SelectedStatus) {
    if ($SelectedStatus.state -ne 'blocked' -or $SelectedStatus.query_failed) { return $SelectedStatus }
    $found=$null
    foreach ($name in $launchModes.Keys) {
        if ($name -eq $script:LaunchMode) { continue }
        try { $candidate=Invoke-UaeaJson 'launcher_service' @('status') $name }
        catch { return $SelectedStatus }
        if ($candidate.state -ne 'ready' -or !$candidate.run_id) { continue }
        if ($found) { return $SelectedStatus }
        $found=@{
            state='other_mode'; running_mode=$name; run_id=$candidate.run_id
            stop_allowed=($candidate.stop_allowed -is [bool] -and $candidate.stop_allowed)
            detail=$candidate.detail; selected_detail=$SelectedStatus.detail
            metrics_summary=$candidate.metrics_summary
        }
    }
    if ($found) { return $found }
    return $SelectedStatus
}
function Get-ModelState { Resolve-ServiceStatus (Invoke-UaeaJson 'launcher_service' @('status')) }
function Format-Size($Value) {
    if ($null -eq $Value) { return '?' }
    if ($Value -ge 1GB) { return ('{0:N2} GiB' -f ($Value/1GB)) }
    if ($Value -ge 1MB) { return ('{0:N1} MiB' -f ($Value/1MB)) }
    return ('{0:N0} KiB' -f ($Value/1KB))
}
function Format-Activity($Value) {
    if ($null -eq $Value) { return '----' }
    [DateTimeOffset]::FromUnixTimeSeconds([long]$Value).LocalDateTime.ToString('MM-dd HH:mm')
}
function Get-ModelLabel($Service) {
    switch ($Service.state) {
        'ready'    { '已就绪 · 运行档位 ' + $launchModes[$script:LaunchMode].Label }
        'starting' { '启动中' }
        'other_mode' { '在线 · 运行档位 ' + $launchModes[$Service.running_mode].Label }
        'stopped'  { '离线，已停止' }
        default    { '无法确认是否在线' }
    }
}
function Write-ModelState($Service) {
    Write-Host ('下次启动 · ' + $launchModes[$script:LaunchMode].Label + ' · ' + (Get-LaunchEnvironmentLabel))
    $label = Get-ModelLabel $Service
    Write-Host ("模型服务  {0}  {1}" -f $label,(Get-Printable $Service.detail))
    if ($Service.state -eq 'other_mode') {
        Write-Host ('所选档位的核验结果 · ' + (Get-Printable $Service.selected_detail))
        Write-Host '进入对话请切到运行档位。'
    }
    if ($Service.state -eq 'blocked') { Write-Host $modeHint -ForegroundColor Yellow }
    if ($Service.metrics_summary) { Write-Host (Get-Printable $Service.metrics_summary) }
}
function Get-MenuModelState {
    try { Get-ModelState }
    catch { @{state='blocked'; detail=$_.Exception.Message; stop_allowed=$false; query_failed=$true} }
}

function Read-MenuKey { return [Console]::ReadKey($true).Key.ToString() }
function Wait-Menu { Write-Host '按任意键返回'; [void](Read-MenuKey) }

function Show-Storage($Data) {
    Write-Host '会话存储（已分配的磁盘空间）'
    foreach ($s in @($Data.sessions | Sort-Object bytes -Descending)) {
        $visibility = if ($s.hidden) { '已移除' } else { '日常' }
        Write-Host ('  {0,-12} {1,-5} {2}' -f (Format-Size $s.bytes),$visibility,(Get-Printable $s.name))
    }
    if ($null -ne $Data.total_allocated_bytes) { Write-Host ('已核实的会话总占用  ' + (Format-Size $Data.total_allocated_bytes)) }
    foreach ($warn in $Data.warnings) { Write-Host (Get-Printable $warn) -ForegroundColor Yellow }
    Write-Host '共享硬链接只在最后一个引用被删除时释放空间。永久清理前会重新核算。'
}

function Get-OrStartModelService {
    $s = Get-ModelState
    if ($s.state -eq 'stopped') { return (Invoke-UaeaJson 'launcher_service' @('start')) }
    return $s
}

function Confirm-ServiceReady {
    Write-Host (Get-LaunchEnvironmentLabel)
    Write-Host '正在检查会话所需的模型服务…'
    $s = Get-OrStartModelService
    $loading = $s.state -eq 'starting'
    $wait = [Diagnostics.Stopwatch]::StartNew()
    if ($loading) { Write-Host 'Guard 正在准备模型，Esc 返回菜单，启动进程继续运行。' }
    while ($s.state -eq 'starting' -and $wait.Elapsed.TotalMinutes -lt 15) {
        if ([Console]::KeyAvailable -and (Read-MenuKey) -eq 'Escape') { return $false }
        Start-Sleep -Seconds 2
        $s = Get-ModelState
    }
    if ($s.state -eq 'ready') {
        if ($loading) { Write-Host '模型已就绪，正在打开会话。' }
        return $true
    }
    if ($s.state -eq 'starting') { Write-Host '等待就绪已满 15 分钟。返回会话列表可继续查看启动状态。' }
    Write-ModelState $s
    Wait-Menu
    return $false
}

function Confirm-Step2GoalMode([string]$Name) {
    if ($Name -inotmatch '^step2' -or $script:goalMode -ne 'baseline') { return $true }
    Write-Host "会话 $Name 当前使用 baseline，未启用 --goal-sidecar，无法取得旁路记录。" -ForegroundColor Yellow
    Write-Host '[2] Step 2 OFF（shadow_capture）   [3] Step 2 ON（guarded_projection）'
    Write-Host '[B] 确认本次仍用 baseline          [Esc / Enter] 取消并返回列表'
    while ($true) {
        switch (Read-MenuKey) {
            { $_ -in @('D2','NumPad2') } { $script:goalMode='shadow_capture'; return $true }
            { $_ -in @('D3','NumPad3') } { $script:goalMode='guarded_projection'; return $true }
            'B' { return $true }
            { $_ -in @('Escape','Enter') } { return $false }
        }
    }
}

function Invoke-Daily([string]$Name, [string]$Source, [string]$Identity) {
    if (!$Identity) { throw '缺少本次选中目录的身份，无法启动。请刷新会话列表。' }
    $argv = @(Get-WslPrefix) + @('bash', "$DailyDir/start_runtime.sh", $Name)
    if ($Source) { $argv += @('--from', $Source) }
    $argv += @('--expected-profile', $Identity)
    if ($script:goalMode -ne 'baseline') {
        if (!$goalModes.Contains($script:goalMode)) { throw "未知 Goal 模式：$script:goalMode" }
        $argv += @('--goal-sidecar', '--goal-projection-mode', $script:goalMode)
        Write-Host ("请求的 Goal 模式 · " + $goalModes[$script:goalMode].Label)
        Write-Host $goalHint
    }
    # Native invocation inherits the console, including IME input, EOF and Ctrl+C.
    & $WslExe @argv
    if ($LASTEXITCODE -ne 0) {
        Write-Host ("Daily 结束，退出码 {0}。" -f $LASTEXITCODE) -ForegroundColor Yellow
        Write-Host $modeHint
        if ($script:goalMode -ne 'baseline') { Write-Host $goalHint }
    }
}

function Read-NewName {
    $value = Read-Host '新会话名称（回车取消）'
    if (!$value) { return }
    if ($value -notmatch '^[\p{L}\p{Nd}][\p{L}\p{Nd}_-]{0,63}$') {
        throw '名称需以字母或数字开头，可含中文、数字、短横线和下划线，最多 64 个字符。'
    }
    return $value
}

function Get-SessionLaunch($Selected) {
    Write-Host ('正在核验恢复入口 · ' + (Get-Printable $Selected.name))
    $plan = Invoke-UaeaJson 'session_manager' @('resume-plan', $Selected.name)
    switch ($plan.mode) {
        'blocked' { Write-Host (Get-Printable $plan.detail); Wait-Menu }
        'branch' {
            Write-Host (Get-Printable $plan.detail)
            Write-Host '从显示的完整检查点开分支会保留原记录。'
            $name = Read-NewName
            if ($name -and (Confirm-ServiceReady)) {
                $new = Invoke-UaeaJson 'session_manager' @('new', $name)
                return @{Name=$name; Source=$plan.source; Identity=$new.profile_identity}
            }
        }
        'resume' {
            if ($plan.detail) { Write-Host (Get-Printable $plan.detail) }
            if (Confirm-ServiceReady) {
                return @{Name=$Selected.name; Source=''; Identity=$plan.profile_identity}
            }
        }
        default { throw '无法识别恢复计划。' }
    }
}

function Request-ModelStop {
    $now = Get-ModelState
    Write-ModelState $now
    if ($now.state -eq 'stopped') { return $true }
    if (!$now.stop_allowed -or !$now.run_id) { return $false }
    $targetMode=if ($now.state -eq 'other_mode') { $now.running_mode } else { $script:LaunchMode }
    if ((Read-Host "停止 $($launchModes[$targetMode].Label) 并退出？运行编号 $($now.run_id)，正在执行的请求可能中断 [y/N]") -ine 'y') {
        return $false
    }
    Write-Host '停机请求处理中，正在等待 Guard 回执…'
    $result = Invoke-UaeaJson 'launcher_service' @('stop','--run-id',$now.run_id) $targetMode
    Write-ModelState $result
    if ($result.state -ne 'stopped' -or $result.run_id -cne $now.run_id) {
        throw '尚未取得本次服务的停机回执，可用 uaea status 查看状态。'
    }
    return $true
}

function Show-ExitOptions([switch]$StopFirst) {
    $stop = [bool]$StopFirst
    while ($true) {
        if ($stop) {
            try { if (Request-ModelStop) { return 'Exit' } }
            catch { Write-Host (Get-Printable $_.Exception.Message) -ForegroundColor Yellow }
            $stop = $false
        }
        Write-Host 'Enter / Esc  回到 PowerShell（保持模型现状）'
        Write-Host 'T            停止模型并退出'
        Write-Host 'M            返回会话列表'
        do { $key = Read-MenuKey } until ($key -in @('Enter','Escape','T','M'))
        if ($key -eq 'M') { return 'List' }
        if ($key -ne 'T') { return 'Exit' }
        $stop = $true
    }
}

function Import-AuditReview($Selected) {
    $plan = Invoke-UaeaJson 'session_manager' @('purge-plan', $Selected.name)
    Write-Host (Get-Printable $plan.reason)
    if (!$Selected.managed -or !$plan.fingerprint) { Wait-Menu; return }
    Write-Host ('当前目录指纹  ' + $plan.fingerprint)
    $record = Read-Host '已有审计记录的 WSL 绝对路径（回车取消）'
    if (!$record) { return }
    if (!$record.StartsWith('/')) { throw '需要 WSL 绝对路径，例如 /mnt/c/.../release.json。' }
    $result = Invoke-UaeaJson 'session_manager' @('review', $Selected.name, '--record', $record)
    if ($result.reviewed -ne $true) { throw '未获得审计记录已登记的回执。' }
    Write-Host '审计记录已登记。需要清理时按 P 查看最新计划。'
    Wait-Menu
}

function Request-Purge($Selected) {
    $plan = Invoke-UaeaJson 'session_manager' @('purge-plan', $Selected.name)
    Write-Host ('永久删除预览  ' + (Get-Printable $Selected.name))
    Write-Host ('预计释放  ' + (Format-Size $plan.reclaimable_bytes))
    if (@($plan.dependants | Where-Object { $_ }).Count) {
        Write-Host ('依赖分支  ' + (Get-Printable ($plan.dependants -join ', ')))
    }
    Write-Host (Get-Printable $plan.reason)
    if ($plan.allowed -ne $true -or !$plan.token) {
        if ($plan.pending) { Write-Host '清理尚未完成，会话仍在已移除列表。' -ForegroundColor Yellow }
        else { Write-Host '未执行删除，会话仍在已移除列表。' -ForegroundColor Yellow }
        if ($Selected.managed -and $plan.fingerprint -and
            $plan.blockers -contains '外部审计依赖未核清或核准已过期') {
            Write-Host '核清外部引用后，按 I 导入本会话的审计记录，再按 P 重试。'
        }
        Wait-Menu
        return
    }
    $confirm = Read-Host '输入上方完整会话名以永久删除，回车取消'
    if (!$confirm) { Write-Host '已取消，会话仍在已移除列表。' }
    elseif ($confirm -cne $Selected.name) {
        Write-Host '会话名不匹配，未执行删除。' -ForegroundColor Yellow
    } else {
        $result = Invoke-UaeaJson 'session_manager' @('purge', $Selected.name, '--token', $plan.token)
        if ($result.deleted -ne $true -or $result.name -cne $Selected.name) { throw '清理尚未收到该会话的完成回执，请刷新查看。' }
        Write-Host ('已永久删除 ' + (Get-Printable $Selected.name))
    }
    Wait-Menu
}

function Format-SessionLine($s, [bool]$Selected) {
    $marker = if ($Selected) { '>' } else { ' ' }
    $state = if ($s.active) { '使用中' } else { Get-Printable $s.status }
    return ('{0} {1}   {2,3}轮   {3,10}   {4}   {5}' -f $marker,(Format-Activity $s.last_activity),$s.turns,(Format-Size $s.bytes),$state,(Get-Printable $s.name))
}

function Get-MenuWidthBound([string]$Text) {
    # WinPS 5.1 RawUI can count a two-cell Chinese character as one.
    return $Text.Length + [regex]::Matches($Text,'[^\x00-\x7f]').Count
}

function Fit-MenuLine([string]$Text, [int]$Width) {
    if ((Get-MenuWidthBound $Text) -le $Width) { return $Text }
    if ($Width -le 3) { return '.' * $Width }
    # Keep both ends of long paths and names without splitting text elements.
    $elements = [Globalization.StringInfo]::ParseCombiningCharacters($Text)
    $left = 0
    $right = $elements.Count
    $half = [int][Math]::Floor(($Width - 3) / 2)
    while ($left+1 -lt $right -and (Get-MenuWidthBound $Text.Substring(0,$elements[$left+1])) -le $half) { $left++ }
    while ($right -gt $left+1 -and (Get-MenuWidthBound $Text.Substring($elements[$right-1])) -le $half) { $right-- }
    $tail = if ($right -lt $elements.Count) { $Text.Substring($elements[$right]) } else { '' }
    return $Text.Substring(0,$elements[$left]) + '...' + $tail
}

# Compact screens keep the full name visible; the selected detail line takes its statistics.
function Format-PickerRow($Item, [int]$Width, [bool]$Selected) {
    $heading = $null -eq $Item
    $name = if ($heading) { '会话名称' } else { Get-Printable $Item.name }
    $marker = if ($Selected) { '> ' } else { '  ' }
    if ($Width -lt 50) { return $marker + (Fit-MenuLine $name ($Width-2)) }
    $nameWidth = [Math]::Min(48,$Width-22)
    $name = Fit-MenuLine $name $nameWidth
    $gap = ' ' * ($nameWidth-(Get-MenuWidthBound $name)+2)
    $time = if ($heading) { '最近活动' } else { Format-Activity $Item.last_activity }
    $turns = if ($heading) { '轮数' } elseif ($null -eq $Item.turns) { '?' } else { [string]$Item.turns }
    return $marker + $name + $gap + $time + (' ' * [Math]::Max(1,14-(Get-MenuWidthBound $time))) + $turns
}

function Get-PickerHint([bool]$Removed, [int]$Width) {
    $action = if ($Removed) { 'R 恢复' } else { 'Enter 继续' }
    foreach ($hint in @("↑↓ 选会话    $action    空格 / F1 打开操作菜单", "空格 / F1 操作菜单    $action", '空格 / F1 操作', '空格 操作')) {
        if ((Get-MenuWidthBound $hint) -le $Width) { return $hint }
    }
}

function Get-PickerActions($ListKeys, $ServiceKeys, [bool]$HasSession, [bool]$Removed) {
    $settings=[ordered]@{K="模型缓存档位    $($launchModes[$script:LaunchMode].Label)"; M="Goal 研究模式   $($goalModes[$script:goalMode].Label)"}
    $groups=[ordered]@{'会话操作'=$ListKeys; '模型服务'=$ServiceKeys; '运行设置'=$settings}
    foreach ($group in $groups.GetEnumerator()) {
        [pscustomobject]@{Key=$null; Value=$group.Key}
        foreach ($entry in $group.Value.GetEnumerator()) {
            if (!$HasSession -and $entry.Key -in @('Enter','X','P','I')) { continue }
            if (!$HasSession -and $Removed -and $entry.Key -eq 'R') { continue }
            $entry
        }
    }
}

function New-MenuView {
    @{
        Frame=$null; Notice=''; Color=$null; Preview=''; Target=''; Pending=$null
        PollJob=$null; PollStale=$false; Observation=$null; ShowMetrics=$false; PreviewWarning=$false
        Dwell=[Diagnostics.Stopwatch]::StartNew(); Poll=[Diagnostics.Stopwatch]::StartNew()
        Loading=[Diagnostics.Stopwatch]::new(); EnterQuiet=[Diagnostics.Stopwatch]::new()
    }
}

function Write-MenuRow($Frame, [int]$Row, [string]$Text, $Color) {
    if ($Frame.Top+$Row -ge [Console]::BufferHeight -or $Frame.Width -ge [Console]::BufferWidth) { return }
    $line = Fit-MenuLine $Text $Frame.Width
    $old = $Frame.Rows[$Row]
    if ($old -and $old.Text -ceq $line -and $old.Color -eq $Color) { return }
    [Console]::SetCursorPosition(0,$Frame.Top+$Row)
    if ($null -eq $Color) { Write-Host $line -NoNewline }
    else { Write-Host $line -NoNewline -ForegroundColor $Color }
    $end = [Console]::CursorLeft
    if ($old -and $old.End -gt $end) { [Console]::Write(' ' * ($old.End-$end)) }
    $Frame.Rows[$Row] = @{Text=$line; Color=$Color; End=$end}
}

function Set-MenuNotice($View, [string]$Message, $Color=$null) {
    $View.Notice = $Message
    $View.Color = $Color
    if ($View.Frame) { Write-MenuRow $View.Frame $View.Frame.Feedback $Message $Color }
}

function Set-StartupFeedback($View, $State) {
    if ($State.state -eq 'starting') {
        $View.Loading.Start()
        $time = $View.Loading.Elapsed.ToString('mm\:ss')
        Set-MenuNotice $View "启动中 · 已等待 $time · $(Get-Printable $State.detail)"
    } else {
        $View.Loading.Reset()
        switch ($State.state) {
            'other_mode' { Set-MenuNotice $View (Get-ModelLabel $State) $View.WarnColor }
            'ready' { Set-MenuNotice $View '模型已就绪，可以开始对话。' $View.OkColor }
            'stopped' { Set-MenuNotice $View "模型已停止 · $(Get-Printable $State.detail)" }
            default { Set-MenuNotice $View "无法核实模型状态 · $(Get-Printable $State.detail)" $View.WarnColor }
        }
    }
}

function Request-MenuStart($View) {
    Set-MenuNotice $View '正在检查模型服务…'
    $state = Get-MenuModelState
    if ($state.state -eq 'stopped') {
        if ($View.Frame) { Write-MenuRow $View.Frame ($View.Frame.Feedback-1) (Get-LaunchEnvironmentLabel) $View.MutedColor }
        else { Write-Host (Get-LaunchEnvironmentLabel) }
        Set-MenuNotice $View '启动本地模型？   [Enter] 启动   [Esc] 取消' $View.KeyColor
        do { $key = Read-MenuKey } until ($key -in @('Enter','Escape'))
        if ($key -eq 'Escape') {
            Set-MenuNotice $View '已取消启动。'
            return $state
        }
        Set-MenuNotice $View '已确认，正在向 Guard 申请启动…'
        try { $state = Get-OrStartModelService }
        catch { $state = @{state='blocked'; detail=$_.Exception.Message} }
        # Ignore buffered/repeating Enter after confirmation until the keyboard goes quiet.
        $View.EnterQuiet.Restart()
    }
    if ($state.state -eq 'blocked') {
        Write-ModelState $state
        Wait-Menu
        $View.Frame=$null
    }
    $View.Poll.Restart()
    Set-StartupFeedback $View $state
    return $state
}

function Format-RecoveryPreview($Plan) {
    $detail = Get-Printable $Plan.detail
    switch ($Plan.mode) {
        'resume' {
            if ($detail -eq '继续已有会话') { return '可以继续此会话' }
            return $detail
        }
        'branch' { return "仅可开分支 · 末轮不会带入 · 起点 $(Get-Printable (Split-Path -Leaf $Plan.source))" }
        'blocked' { return "无法续接 · $detail" }
        default { return '恢复状态未核实 · Enter 重新核验' }
    }
}

function Update-RecoveryPreview($View, $Selected, [bool]$Removed) {
    $target = if ($Selected -and !$Removed) { [string]$Selected.name } else { '' }
    if ($View.Target -cne $target) {
        $View.Target = $target
        $View.Dwell.Restart()
        $View.Preview = ''
        $View.PreviewWarning=$false
        if ($View.Pending) { $View.Pending.Stale=$true }
    }
    if ($View.Pending -and $View.Pending.Job.Process.HasExited) {
        $pending = $View.Pending
        $View.Pending = $null
        try {
            $plan=Receive-UaeaJson $pending.Job
            $result=Format-RecoveryPreview $plan
            $warning=$plan.mode -notin @('branch','resume')
        } catch { $result='恢复状态未核实 · ' + (Get-Printable $_.Exception.Message); $warning=$true }
        if (!$pending.Stale -and $pending.Name -ceq $target) {
            $View.Preview=$result
            $View.PreviewWarning=$warning
        }
    }
    if (!$target) { return }
    if (!$View.Preview -and !$View.Pending -and $View.Dwell.ElapsedMilliseconds -ge 300) {
        try {
            $job = Start-UaeaJson 'session_manager' @('resume-plan',$target)
            $View.Pending = @{Name=$target; Job=$job; Stale=$false}
        } catch { $View.PreviewWarning=$true; $View.Preview='恢复状态未核实 · ' + (Get-Printable $_.Exception.Message) }
    }
}

function Read-SessionMenuEvent($View, $Service) {
    if ($Service.state -ne 'starting' -and !$View.Pending -and !$View.PollJob -and (!$View.Target -or $View.Preview)) {
        return (Read-MenuKey)
    }
    if ([Console]::KeyAvailable) { return (Read-MenuKey) }
    Start-Sleep -Milliseconds 100
    return 'Tick'
}

function Read-SessionMenu($Items, [ref]$Selection, $Service, $Title, $ListKeys, $ServiceKeys, $SelectedColor, $KeyColor, $View) {
    $removed = $Title -eq '已移除会话'
    $width = [Math]::Max(1,[Math]::Min([Console]::WindowWidth,[Console]::BufferWidth)-1)
    $height = [Console]::WindowHeight
    if ($height -lt 10 -or $width -lt 16) {
        $View.Frame=$null
        Clear-Host
        Write-Host '请放大窗口，Esc 返回' -NoNewline
        while ([Console]::WindowHeight -lt 10 -or [Console]::WindowWidth -lt 17) {
            if ([Console]::KeyAvailable -and (Read-MenuKey) -eq 'Escape') { return 'Escape' }
            Start-Sleep -Milliseconds 120
        }
        return 'Resize'
    }
    $actions = @(Get-PickerActions $ListKeys $ServiceKeys ($Items.Count -gt 0) $removed)
    $inActions = $View.ActionsOpen
    $rowCount = if ($inActions) { $actions.Count } else { $Items.Count }
    $gap = [int]($height -ge 16)
    $firstRow = 3+$gap-[int][bool]$inActions
    $slots = [Math]::Max(1,[Math]::Min([Math]::Min(15,$rowCount),$height-8-2*$gap+[int][bool]$inActions))
    $detailRow = $firstRow+$slots+$gap
    $layout = "$width/$height/$slots/$Title/$inActions"
    $visible = [Console]::CursorVisible
    try {
        [Console]::CursorVisible=$false
        if (!$View.Frame -or $View.Frame.Layout -cne $layout) {
            Clear-Host
            $top = [Console]::CursorTop
            $View.Frame = @{Layout=$layout; Width=$width; Top=$top; Rows=@{}; Feedback=$detailRow+2}
            $hint = if (!$inActions) { Get-PickerHint $removed $width }
                    elseif ($width -ge 40) { '↑↓ 选择    Enter 执行    Esc 返回' } else { '↑↓选 Enter执行 Esc返回' }
            if (!$inActions) { Write-MenuRow $View.Frame ($firstRow-1) (Format-PickerRow $null $width $false) $View.MutedColor }
            Write-MenuRow $View.Frame ($detailRow+3) $hint $KeyColor
        }
        $frame = $View.Frame
        while ($true) {
            if ([Console]::WindowHeight -ne $height -or [Math]::Min([Console]::WindowWidth,[Console]::BufferWidth)-1 -ne $width) { return 'Resize' }
            $index = $Selection.Value
            $cursor = if ($inActions) { $View.ActionIndex } else { $index }
            $offset = [Math]::Min($cursor - ($cursor % $slots), [Math]::Max(0,$rowCount-$slots))
            $position=if ($rowCount) { "$($cursor+1)/$rowCount" } else { '0' }
            $heading = if ($inActions) { "操作菜单 · $Title" } else { $Title }
            Write-MenuRow $frame 0 "Goal $($goalModes[$script:goalMode].Label)   ·   UAEA   $heading    $position   ·   下次启动 $($launchModes[$script:LaunchMode].Label)" $null
            $model = switch ($Service.state) {
                'stopped' { '模型  离线' }
                'ready' { '模型  已就绪 · 运行档位 ' + $launchModes[$script:LaunchMode].Label }
                'other_mode' { '模型  ' + (Get-ModelLabel $Service) }
                'starting' { '模型  启动中' }
                default { '模型  状态未核实 · ' + (Get-Printable $Service.detail) }
            }
            $modelColor=if ($Service.state -eq 'ready') { $View.OkColor }
                        elseif ($Service.state -notin @('starting','stopped')) { $View.WarnColor }
                        else { $View.MutedColor }
            if ($View.ShowMetrics -and $Service.state -in @('ready','stopped','starting')) {
                $model+=' · '+(Get-Printable $Service.detail)
            }
            Write-MenuRow $frame 1 $model $modelColor
            if ($View.ShowMetrics -and $gap) { Write-MenuRow $frame 2 (Get-Printable $Service.metrics_summary) $View.MutedColor }
            elseif ($gap) { Write-MenuRow $frame 2 '' $null }
            for ($slot=0; $slot -lt $slots; $slot++) {
                $i=$offset+$slot
                $line = if ($inActions) {
                    $marker = if ($i -eq $cursor) { '> ' } else { '  ' }
                    $action=$actions[$i]
                    $label=if ($action.Key) { $marker+$action.Value } else { $action.Value }
                    if ($action.Key -and $action.Key -notin @('Enter','Escape')) { $label+="  [$($action.Key)]" }
                    $label
                } elseif ($i -lt $Items.Count) { Format-PickerRow $Items[$i] $width ($i -eq $index) } else { '（没有会话）' }
                $color = if ($inActions -and !$actions[$i].Key) { $View.MutedColor } elseif ($rowCount -and $i -eq $cursor) { $SelectedColor }
                Write-MenuRow $frame ($firstRow+$slot) $line $color
            }
            $selected = if ($Items.Count) { $Items[$index] }
            Update-RecoveryPreview $View $selected $removed
            $meta=''; $preview=''
            if ($selected) {
                $fields=@(
                    if ($selected.active) { '使用中' } elseif ($selected.status) { Get-Printable $selected.status }
                    if ($null -ne $selected.bytes) { Format-Size $selected.bytes }
                    if ($width -lt 50) {
                        if ($null -ne $selected.turns) { "$($selected.turns) 轮" }
                        if ($selected.last_activity) { Format-Activity $selected.last_activity }
                    }
                    if ($selected.dependants) { '依赖分支 '+(Get-Printable ($selected.dependants -join ', ')) }
                    if ($selected.source) { '分支起点 '+(Get-Printable $selected.source) }
                )
                $meta=$fields -join '   ·   '
                $preview=if ($removed) { 'Del 查看删除预览' }
                         elseif ($View.Preview) { $View.Preview } else { '正在核验恢复入口…' }
            }
            if ($inActions) {
                $preview = if ($selected) { '所选会话 · ' + (Get-Printable $selected.name) } else { '当前列表没有会话' }
                $meta = ''
            }
            if ($View.ShowMetrics -and !$gap -and $Service.metrics_summary) { $meta=Get-Printable $Service.metrics_summary }
            $previewColor=if ($View.PreviewWarning -and !$removed) { $View.WarnColor }
            Write-MenuRow $frame $detailRow $preview $previewColor
            Write-MenuRow $frame ($detailRow+1) $meta $View.MutedColor
            Write-MenuRow $frame $frame.Feedback $View.Notice $View.Color
            # Poll independently of keyboard input; never let an older observation undo a manual refresh.
            if ($View.PollJob -and $View.PollJob.Process.HasExited) {
                try { $update=Receive-UaeaJson $View.PollJob }
                catch { $update=@{state='blocked';detail=$_.Exception.Message;query_failed=$true} }
                $View.PollJob=$null
                $View.Poll.Restart()
                if (!$View.PollStale) {
                    $Service=Resolve-ServiceStatus $update
                    $View.Observation=$Service
                    Set-StartupFeedback $View $Service
                    continue
                }
            }
            if ($Service.state -eq 'starting' -and !$View.PollJob -and $View.Poll.Elapsed.TotalSeconds -ge 2) {
                try {
                    $View.PollStale=$false
                    $View.PollJob=Start-UaeaJson 'launcher_service' @('status')
                } catch {
                    $Service=@{state='blocked';detail=$_.Exception.Message}
                    $View.Observation=$Service
                    Set-StartupFeedback $View $Service
                }
                continue
            }
            if ($View.ChosenAction) {
                $key=$View.ChosenAction
                $View.ChosenAction=$null
                [Console]::SetCursorPosition(0,[Math]::Min($frame.Top+$detailRow+4,[Console]::BufferHeight-1))
                return $key
            }
            $key=Read-SessionMenuEvent $View $Service
            if ($View.EnterQuiet.IsRunning -and $key -ne 'Tick') {
                if ($key -eq 'Enter' -and $View.EnterQuiet.ElapsedMilliseconds -lt 700) { $View.EnterQuiet.Restart(); continue }
                $View.EnterQuiet.Reset()
            }
            if ($inActions -and $key -ne 'Tick') {
                switch ($key) {
                    { $_ -in @('UpArrow','DownArrow') } {
                        $step=if ($key -eq 'UpArrow') { -1 } else { 1 }
                        $next=$cursor+$step
                        while ($next -ge 0 -and $next -lt $actions.Count -and !$actions[$next].Key) { $next+=$step }
                        if ($next -ge 0 -and $next -lt $actions.Count) { $View.ActionIndex=$next }
                    }
                    'Enter' { $View.ChosenAction=$actions[$cursor].Key; $View.ActionsOpen=$false }
                    { $_ -in @('Escape','F1','Spacebar') } { $View.ActionsOpen=$false }
                    default {
                        if ($key -in $actions.Key) { $View.ChosenAction=$key; $View.ActionsOpen=$false }
                    }
                }
                if (!$View.ActionsOpen) { return 'Redraw' }
                continue
            }
            switch ($key) {
                'Tick' { continue }
                'UpArrow' { $Selection.Value=[Math]::Max(0,$index-1) }
                'DownArrow' { $Selection.Value=[Math]::Max(0,[Math]::Min($Items.Count-1,$index+1)) }
                { $_ -in @('F1','Spacebar') } {
                    $View.ActionsOpen=$true
                    $View.ActionIndex=1  # First action follows the section heading.
                    return 'Redraw'
                }
                default {
                    [Console]::SetCursorPosition(0,[Math]::Min($frame.Top+$detailRow+4,[Console]::BufferHeight-1))
                    return $key
                }
            }
        }
    } finally { [Console]::CursorVisible=$visible }
}

function Show-Launcher([bool]$Removed) {
    if ([Console]::IsInputRedirected) { throw '交互菜单需要终端。只读查看可用 uaea list、uaea status 或 uaea storage。' }
    $lightBackground = @('White','Gray','Yellow','Cyan','Green','Magenta') -contains $Host.UI.RawUI.BackgroundColor.ToString()
    $selectedColor = if ($lightBackground) { 'DarkCyan' } else { 'Cyan' }
    $keyColor = if ($lightBackground) { 'DarkBlue' } else { 'Gray' }
    $dailyKeys = [ordered]@{Enter='继续会话'; N='新建会话'; X='移出列表'; R='查看已移除会话'; V='查看存储'; F5='刷新状态'; Escape='退出菜单'}
    $removedKeys = [ordered]@{R='恢复会话'; P='预览永久删除'; I='导入审计记录'; V='查看存储'; F5='刷新状态'; Escape='返回日常列表'}
    $serviceKeys = [ordered]@{G='查看模型状态'; S='启动模型'; T='停止模型并退出'}
    $view=New-MenuView
    $view.KeyColor=$keyColor
    $view.MutedColor=if ($lightBackground) { 'DarkGray' } else { 'Gray' }
    $view.OkColor=if ($lightBackground) { 'DarkGreen' } else { 'Green' }
    $view.WarnColor=if ($lightBackground) { 'DarkRed' } else { 'Yellow' }
    $keepName=$null
    $index = 0
    $refresh = $true
    try {
        while ($true) {
            if ($refresh) {
                if (!$data) { Write-Host '正在读取会话列表和模型状态…' }
                try { $data = Get-SessionList }
                catch {
                    $data = @{sessions=@();warnings=@($_.Exception.Message)}
                    Set-MenuNotice $view ('无法读取会话列表 · F5 重试 · ' + (Get-Printable $_.Exception.Message)) $view.WarnColor
                }
                $service = Get-MenuModelState
                $view.PollStale=$true
                if ($service.state -ne 'starting') { $view.Loading.Reset() }
                $view.Target=''; $view.Preview=''
                if ($view.Pending) { $view.Pending.Stale=$true }
                $view.Poll.Restart()
                if ($view.Notice -eq '正在刷新会话和模型状态…') { Set-MenuNotice $view ("已刷新 · " + (Get-Date -Format HH:mm:ss)) }
                $refresh = $false
            }
            $items = @($data.sessions | Where-Object { [bool]$_.hidden -eq $Removed } | Sort-Object @{Expression='last_activity';Descending=$true},name)
            if ($keepName) {
                for ($i=0; $i -lt $items.Count; $i++) { if ($items[$i].name -ceq $keepName) { $index=$i; break } }
                $keepName=$null
            }
            $index = [Math]::Max(0,[Math]::Min($index, $items.Count-1))
            $title = if ($Removed) { '已移除会话' } else { '日常会话' }
            $listKeys = if ($Removed) { $removedKeys } else { $dailyKeys }
            $key = Read-SessionMenu $items ([ref]$index) $service $title $listKeys $serviceKeys $selectedColor $keyColor $view
            $view.ShowMetrics=($key -eq 'G')
            if ($view.Observation) { $service=$view.Observation; $view.Observation=$null }
            if ($key -in @('S','G','F5','T','Enter','N')) { $view.PollStale=$true }
            $selected = if ($items.Count) { $items[$index] } else { $null }
            $launch = $null
            try {
                if ($key -in @('Enter','N','I','P','Delete','T','V')) { $view.Frame=$null }
                switch ($key) {
                    'Escape' { if ($Removed) { $Removed=$false; $index=0 } else { return } }
                    'Tab' { $Removed = !$Removed; $index=0 }
                    'M' {
                        Select-GoalMode
                        $view.Frame=$null
                        Set-MenuNotice $view ('所选 Goal 模式 · ' + $goalModes[$script:goalMode].Detail)
                    }
                    'K' {
                        Select-LaunchMode
                        $view.PollStale=$true
                        $view.Loading.Reset()
                        $view.Frame=$null
                        Set-MenuNotice $view (Get-LaunchEnvironmentLabel)
                        $keepName=$selected.name
                        $refresh=$true
                    }
                    'F5' {
                        Set-MenuNotice $view '正在刷新会话和模型状态…'
                        $keepName=$selected.name
                        $refresh=$true
                    }
                    'G' {
                        Set-MenuNotice $view '正在核实模型状态…'
                        $service = Get-MenuModelState
                        Set-StartupFeedback $view $service
                        if ($service.state -in @('blocked','other_mode')) {
                            Write-ModelState $service
                            Wait-Menu
                            $view.Frame=$null
                        }
                    }
                    'Enter' {
                        if ($selected -and !$Removed) {
                            $launch = Get-SessionLaunch $selected
                            $refresh=$true
                        }
                    }
                    'N' {
                        if (!$Removed) {
                            $name = Read-NewName
                            if ($name) {
                                $new = Invoke-UaeaJson 'session_manager' @('new', $name)
                                if (Confirm-ServiceReady) {
                                    $launch = @{Name=$name; Source=''; Identity=$new.profile_identity}
                                }
                                $refresh=$true
                            }
                        }
                    }
                    'X' {
                        if ($selected -and !$Removed) {
                            Set-MenuNotice $view ("正在移出 " + (Get-Printable $selected.name) + '…')
                            $receipt=Invoke-UaeaJson 'session_manager' @('hide', $selected.name)
                            if ($receipt.hidden -ne $true -or $receipt.name -cne $selected.name) { throw '移出回执未核实，请刷新。' }
                            Set-MenuNotice $view ("已移出 " + (Get-Printable $selected.name) + ' · 可按 R 查看')
                            $refresh=$true
                        }
                    }
                    'R' {
                        if (!$Removed) { $Removed=$true; $index=0 }
                        elseif ($selected) {
                            Set-MenuNotice $view ("正在恢复 " + (Get-Printable $selected.name) + '…')
                            $receipt=Invoke-UaeaJson 'session_manager' @('restore', $selected.name)
                            if ($receipt.hidden -ne $false -or $receipt.name -cne $selected.name) { throw '恢复回执未核实，请刷新。' }
                            Set-MenuNotice $view ("已恢复 " + (Get-Printable $selected.name) + ' · 可在日常列表继续')
                            $refresh=$true
                        }
                    }
                    'I' { if ($Removed -and $selected) { Import-AuditReview $selected; $refresh=$true } }
                    { $_ -in @('P','Delete') } { if ($Removed -and $selected) { Request-Purge $selected; $refresh=$true } }
                    'S' { $service = Request-MenuStart $view }
                    'T' {
                        if ((Show-ExitOptions -StopFirst) -eq 'Exit') { return }
                        $refresh=$true
                    }
                    'V' { Show-Storage $data; Wait-Menu }
                }
                if ($launch) {
                    if (!(Confirm-Step2GoalMode $launch.Name)) {
                        Set-MenuNotice $view '已取消进入 Daily。'
                        continue
                    }
                    Invoke-Daily $launch.Name $launch.Source $launch.Identity
                    Write-Host '已离开 Daily 对话。'
                    if ((Show-ExitOptions) -eq 'Exit') { return }
                }
            } catch { Set-MenuNotice $view (Get-Printable $_.Exception.Message) $view.WarnColor; $refresh=$true }
        }
    } finally {
        if ($view.Pending) { $view.Pending.Job.Process.Dispose() }
        if ($view.PollJob) { $view.PollJob.Process.Dispose() }
    }
}

function Start-UaeaInterface([string]$Mode) {
    switch ($Mode) {
        'list' {
            $data = Get-SessionList
            foreach ($s in @($data.sessions | Sort-Object @{Expression='last_activity';Descending=$true},name)) {
                if (!$s.hidden) { Write-Host (Format-SessionLine $s $false) }
            }
        }
        'status' { Write-ModelState (Get-ModelState) }
        'storage' { Show-Storage (Get-SessionList) }
        'help' { Write-Host 'uaea 打开交互菜单。uaea list / status / storage 只读查看。uaea removed 打开已移除列表。用 K 选择运行档位，或指定 -LaunchMode standard / b1-a / b1-b。按空格，在「运行设置」查看模型缓存档位（K）和 Goal 研究模式（M）。' }
        'removed' { Show-Launcher $true }
        default { Show-Launcher $false }
    }
}

if ($MyInvocation.InvocationName -ne '.') { Start-UaeaInterface $Action }

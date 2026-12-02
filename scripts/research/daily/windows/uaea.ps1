param(
    [ValidateSet("menu", "sessions", "removed", "list", "status", "storage", "help")]
    [string]$Action = "menu",
    [string]$Distro = $env:UAEA_LAUNCHER_DISTRO,
    [string]$DailyDir = $env:UAEA_DAILY_DIR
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

function ConvertTo-ProcessArgument([string]$Value) {
    # WSL parses its switches before decoding the Linux argv. Leave simple tokens bare.
    if ($Value -and $Value -notmatch '[\s"]') { return $Value }
    '"' + (($Value -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
}

function Get-Printable([string]$Value) {
    ($Value -replace '[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]', ' ').Trim()
}

function Invoke-UaeaJson([string]$Tool, [string[]]$CommandArgs) {
    $argv = @('-d', $Distro, '--exec', 'python3', '-B', "$DailyDir/$Tool.py") + $CommandArgs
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
        $proc.WaitForExit()
        $raw = $stdout.GetAwaiter().GetResult()
        $err = $stderr.GetAwaiter().GetResult()
        $value = $null
        if ($raw.Trim()) { $value = ConvertFrom-Json -InputObject $raw }
        if ($proc.ExitCode -ne 0 -or $null -eq $value) {
            $why = @($value.detail, $value.reason, $value.error) | Where-Object { $_ } | Select-Object -First 1
            if (!$why) { $why = $err }
            throw ("{0}（退出码 {1}） {2}" -f $Tool,$proc.ExitCode,(Get-Printable $why))
        }
        return $value
    } finally { $proc.Dispose() }
}

function Get-SessionList { Invoke-UaeaJson 'session_manager' @('list') }
function Get-ModelState { Invoke-UaeaJson 'launcher_service' @('status') }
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
function Write-ModelState($Service) {
    $label = switch ($Service.state) {
        'ready'    { '已就绪，可以开始对话。' }
        'starting' { '启动中' }
        'stopped'  { '离线，已停止' }
        default    { '无法确认是否在线' }
    }
    Write-Host ("模型服务  {0}  {1}" -f $label,(Get-Printable $Service.detail))
    if ($Service.metrics_summary) { Write-Host (Get-Printable $Service.metrics_summary) }
}
function Get-MenuModelState {
    try { Get-ModelState }
    catch { @{state='blocked'; detail=$_.Exception.Message; stop_allowed=$false} }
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

function Invoke-Daily([string]$Name, [string]$Source, [string]$Identity) {
    if (!$Identity) { throw '缺少本次选中目录的身份，无法启动。请刷新会话列表。' }
    $argv = @('-d', $Distro, '--exec', 'bash', "$DailyDir/start_runtime.sh", $Name)
    if ($Source) { $argv += @('--from', $Source) }
    $argv += @('--expected-profile', $Identity)
    # Native invocation inherits the console, including IME input, EOF and Ctrl+C.
    & $WslExe @argv
    if ($LASTEXITCODE -ne 0) { Write-Host ("Daily 结束，退出码 {0}。" -f $LASTEXITCODE) }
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
    if ((Read-Host '停止模型并退出启动器？正在执行的请求可能中断 [y/N]') -ine 'y') {
        return $false
    }
    $result = Invoke-UaeaJson 'launcher_service' @('stop','--run-id',$now.run_id)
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

function Write-ShortcutCell($Entry, [int]$Column, [int]$Width, [ConsoleColor]$KeyColor) {
    if (!$Entry) { return }
    $gap = [Math]::Max(0,$Column-[Console]::CursorLeft)
    if ($gap) { Write-Host (' ' * $gap) -NoNewline }
    if ($Entry.Key) {
        Write-Host $Entry.Key -ForegroundColor $KeyColor -NoNewline
        # Anchor labels to screen cells; ↑↓ can occupy different widths by terminal.
        $gap = [Math]::Max(1,$Column+8-[Console]::CursorLeft)
        Write-Host (' ' * $gap) -NoNewline
    }
    $remaining = $Width-[Console]::CursorLeft
    if ($remaining -gt 0) { Write-Host (Fit-MenuLine $Entry.Value $remaining) -NoNewline }
}

function Write-ShortcutTable($Left, $Right, [int]$Width, [ConsoleColor]$KeyColor, [int]$Start, [int]$Count) {
    $secondColumn = [Math]::Min(32,[Math]::Floor($Width/2))
    for ($i=$Start; $i -lt $Start+$Count; $i++) {
        Write-ShortcutCell $Left[$i] 0 $Width $KeyColor
        if ($i -lt $Right.Count) { Write-ShortcutCell $Right[$i] $secondColumn $Width $KeyColor }
        Write-Host ''
    }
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

# During startup either a key or a verified change of service state wakes the menu.
function Read-SessionMenuEvent($Service, [Diagnostics.Stopwatch]$PollClock) {
    if ($Service.state -eq 'starting') {
        while ($true) {
            if ($PollClock.Elapsed.TotalSeconds -ge 2) {
                $updated = Get-MenuModelState
                $PollClock.Restart()
                if ($updated.state -ne 'starting') { return $updated }
            }
            if ([Console]::KeyAvailable) { break }
            Start-Sleep -Milliseconds 120
        }
    }
    return (Read-MenuKey)
}

function Read-SessionMenu($Items, [ref]$Selection, $Service, $Title, $ListKeys, $ServiceKeys, $SelectedColor, $KeyColor) {
    $width = [Math]::Max(1, [Math]::Min([Console]::WindowWidth, [Console]::BufferWidth) - 1)
    $height = [Console]::WindowHeight
    $left = @(@{Value='会话操作'}) + @($ListKeys.GetEnumerator())
    $right = @(@{Value='模型与工具'}) + @($ServiceKeys.GetEnumerator())
    if ($width -lt 46) {
        $left += @($null) + $right
        $right = @()
    }
    $legendRows = [Math]::Max($left.Count,$right.Count)
    $previousText = @{}
    $previousEnd = @{}
    $firstFrame = $true
    $visible = [Console]::CursorVisible
    try {
        Clear-Host
        [Console]::CursorVisible = $false
        Write-Host "UAEA  |  $Title"
        Write-ModelState $Service
        if ($Service.state -eq 'starting') { Write-Host '就绪后会在这里自动提示，可继续浏览会话。' }
        else { Write-Host '' }
        $pollClock = [Diagnostics.Stopwatch]::StartNew()
        $panelTop = [Console]::CursorTop
        # Reserve two detail rows, a blank line, and the final prompt line.
        $available = $height - ($panelTop-[Console]::WindowTop) - 4
        $folded = $available-$legendRows -lt [Math]::Min(3,[Math]::Max(1,$Items.Count))
        $footerHeight = if ($folded) { 1 } else { $legendRows }
        $pageSize = [Math]::Max(1,[Math]::Min(15,$available-$footerHeight))
        $slots = [Math]::Max(1,[Math]::Min($pageSize,$Items.Count))
        while ($true) {
            $index = $Selection.Value
            $offset = $index - ($index % $pageSize)
            $rows = @(for ($slot=0; $slot -lt $slots; $slot++) {
                $i = $offset + $slot
                if ($i -lt $Items.Count) { Format-SessionLine $Items[$i] ($i -eq $index) }
                elseif (!$Items.Count) { '（没有会话）' } else { '' }
            })
            # Reserve two rows so hints stand still when the branch details change.
            $source = ''
            $position = ''
            if ($Items.Count) {
                $selected = $Items[$index]
                if ($selected.source) { $source = '分支起点  ' + (Get-Printable $selected.source) }
                $deps = if ($selected.dependants) { Get-Printable ($selected.dependants -join ', ') } else { '无已知分支' }
                $position = "选中 $($index+1)/$($Items.Count)  依赖此会话的分支：$deps"
            }
            $rows += @($source,$position)
            for ($row=0; $row -lt $rows.Count; $row++) {
                if (!$firstFrame -and $previousText[$row] -ceq $rows[$row]) { continue }
                $previousText[$row] = $rows[$row]
                $line = Fit-MenuLine $rows[$row] $width
                if (!$firstFrame) { [Console]::SetCursorPosition(0,$panelTop+$row) }
                if ($Items.Count -and $row -eq $index-$offset) { Write-Host $line -ForegroundColor $SelectedColor -NoNewline }
                else { Write-Host $line -NoNewline }
                $end = [Console]::CursorLeft
                if ($firstFrame) { Write-Host '' }
                elseif ($previousEnd[$row] -gt $end) { [Console]::Write(' ' * ($previousEnd[$row]-$end)) }
                $previousEnd[$row] = $end
            }
            if ($firstFrame) {
                Write-Host ''
                if ($folded) {
                    Write-ShortcutCell @{Key='G / F1';Value='模型状态 / 快捷键列表'} 0 $width $KeyColor
                    Write-Host ''
                } else { Write-ShortcutTable $left $right $width $KeyColor 0 $legendRows }
                $promptRow = [Console]::CursorTop
                $firstFrame = $false
            }
            $key = Read-SessionMenuEvent $Service $pollClock
            if ($key -isnot [string]) { return $key }
            switch ($key) {
                'UpArrow'   { $Selection.Value = [Math]::Max(0,$index-1) }
                'DownArrow' { $Selection.Value = [Math]::Max(0,[Math]::Min($Items.Count-1,$index+1)) }
                'F1' {
                    if ($folded) {
                        $perPage = [Math]::Max(1,$height-2)
                        for ($start=0; $start -lt $legendRows; $start+=$perPage) {
                            Clear-Host
                            $count = [Math]::Min($perPage,$legendRows-$start)
                            Write-ShortcutTable $left $right $width $KeyColor $start $count
                            $hint = if ($start+$count -lt $legendRows) { '任意键下一页，Esc 返回' } else { '按任意键返回' }
                            Write-Host (Fit-MenuLine $hint $width) -NoNewline
                            if ((Read-MenuKey) -eq 'Escape') { break }
                        }
                        return 'Redraw'
                    }
                }
                default {
                    [Console]::SetCursorPosition(0,[Math]::Min($promptRow,[Console]::BufferHeight-1))
                    return $key
                }
            }
            if ([Console]::WindowHeight -ne $height -or [Console]::WindowWidth-1 -ne $width) { return 'Resize' }
        }
    } finally { [Console]::CursorVisible = $visible }
}

function Show-Launcher([bool]$Removed) {
    if ([Console]::IsInputRedirected) { throw '交互菜单需要终端。只读查看可用 uaea list、uaea status 或 uaea storage。' }
    $lightBackground = @('White','Gray','Yellow','Cyan','Green','Magenta') -contains $Host.UI.RawUI.BackgroundColor.ToString()
    $selectedColor = if ($lightBackground) { 'DarkCyan' } else { 'Cyan' }
    $keyColor = if ($lightBackground) { 'DarkBlue' } else { 'DarkYellow' }
    $dailyKeys = [ordered]@{'↑↓'='选择会话'; Enter='继续会话'; N='新建会话'; X='移出列表'; 'R/Tab'='已移除会话'; Esc='退出菜单'}
    $removedKeys = [ordered]@{'↑↓'='选择会话'; R='恢复会话'; 'P/Del'='预览永久删除'; I='导入审计记录'; 'Esc/Tab'='返回列表'}
    $serviceKeys = [ordered]@{G='查看模型状态'; S='启动模型'; T='停止模型并退出'; V='查看存储'; F5='刷新状态'}
    $index = 0
    $refresh = $true
    while ($true) {
        if ($refresh) {
            $data = Get-SessionList
            $service = Get-MenuModelState
            $refresh = $false
        }
        $items = @($data.sessions | Where-Object { [bool]$_.hidden -eq $Removed } | Sort-Object @{Expression='last_activity';Descending=$true},name)
        $index = [Math]::Max(0,[Math]::Min($index, $items.Count-1))
        $title = if ($Removed) { '已移除会话' } else { '日常会话' }
        $listKeys = if ($Removed) { $removedKeys } else { $dailyKeys }
        $key = Read-SessionMenu $items ([ref]$index) $service $title $listKeys $serviceKeys $selectedColor $keyColor
        if ($key -isnot [string]) {
            $service = $key
            continue
        }
        $selected = if ($items.Count) { $items[$index] } else { $null }
        $launch = $null
        try {
            switch ($key) {
                'Escape' { if ($Removed) { $Removed=$false; $index=0 } else { return } }
                'Tab' { $Removed = !$Removed; $index=0 }
                'F5' { $refresh=$true }
                'G' {
                    $service = Get-MenuModelState
                    Write-ModelState $service
                    Wait-Menu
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
                        [void](Invoke-UaeaJson 'session_manager' @('hide', $selected.name))
                        $refresh=$true
                    }
                }
                'R' {
                    if (!$Removed) { $Removed=$true; $index=0 }
                    elseif ($selected) {
                        [void](Invoke-UaeaJson 'session_manager' @('restore', $selected.name))
                        $refresh=$true
                    }
                }
                'I' { if ($Removed -and $selected) { Import-AuditReview $selected; $refresh=$true } }
                { $_ -in @('P','Delete') } { if ($Removed -and $selected) { Request-Purge $selected; $refresh=$true } }
                'S' { $service = Get-OrStartModelService }
                'T' {
                    if ((Show-ExitOptions -StopFirst) -eq 'Exit') { return }
                    $refresh=$true
                }
                'V' { Show-Storage $data; Wait-Menu }
            }
            if ($launch) {
                Invoke-Daily $launch.Name $launch.Source $launch.Identity
                Write-Host '已离开 Daily 对话。'
                if ((Show-ExitOptions) -eq 'Exit') { return }
            }
        } catch { Write-Host (Get-Printable $_.Exception.Message) -ForegroundColor Yellow; Wait-Menu; $refresh=$true }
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
        'help' { Write-Host 'uaea 打开交互菜单。uaea list / status / storage 只读查看。uaea removed 打开已移除列表。' }
        'removed' { Show-Launcher $true }
        default { Show-Launcher $false }
    }
}

if ($MyInvocation.InvocationName -ne '.') { Start-UaeaInterface $Action }

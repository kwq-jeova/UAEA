param(
    [ValidateSet("menu", "sessions", "removed", "list", "status", "storage", "help", "h170", "h177", "research", "shadow", "rehearsal", "rehearsal-v3")]
    [string]$Action = "menu",
    [string]$Distro = $env:UAEA_LAUNCHER_DISTRO,
    [string]$DailyDir = $env:UAEA_DAILY_DIR,
    [ValidateSet('daily','5090d')][string]$LauncherProfile = 'daily',
    [ValidateSet('standard','b1-a','b1-b')]
    [string]$LaunchMode,
    [hashtable]$ReloadState = $null,
    [string]$SyncSourceOverride = $null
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
$script:isRtx = $LauncherProfile -eq '5090d'
if ($script:isRtx -and $PSBoundParameters.ContainsKey('LaunchMode')) {
    throw 'LaunchMode is only available for N1X Daily.'
}
if ($Action -in 'h170','h177','research','shadow','rehearsal','rehearsal-v3') {
    if (!$script:isRtx) { throw 'This profile requires the 5090D launcher.' }
    $daily = $Action -in 'research','shadow','rehearsal','rehearsal-v3'
    $version = if ($daily -or $Action -eq 'h177') { '0.177.0' } else { '0.170.0' }
    $extra = @()
    if ($daily) { $extra = @('--rtx-daily', $Action) }
    Write-Host "[UAEA Windows] profile=5090d | gpt-oss-20b | 32768 | Harness $version"
    & $WslExe -d $Distro --exec python3 -B "$DailyDir/../../h3_harness_interactive_repl.py" --profile 5090d --rtx-harness $version @extra
    if ($LASTEXITCODE -ne 0) { throw "5090D REPL exited with code $LASTEXITCODE" }
    return
}
$script:LauncherScriptPath = $PSCommandPath
$script:ExpectedShimVersion = 2
$script:WideCellPattern = '[\u1100-\u115F\u2E80-\u303E\u3041-\u33FF\u3400-\u4DBF\u4E00-\uA4CF\uAC00-\uD7A3\uF900-\uFAFF\uFE10-\uFE6F\uFF01-\uFF60\uFFE0-\uFFE6]'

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
if ($script:isRtx) {
    # This is a fixed managed profile, not one of the persisted N1X cache choices.
    $LaunchMode = 'standard'
    $launchModes = [ordered]@{standard=@{Label='5090D · gpt-oss-20b 32K · 0.177'}}
    $modeHint = '5090D 仅使用本次会话启动的本地服务。端口占用时请先正常退出原会话。'
} elseif (!$PSBoundParameters.ContainsKey('LaunchMode')) {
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

function Get-FileSha256Hex([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [IO.File]::ReadAllBytes($Path)
        return ([BitConverter]::ToString($sha.ComputeHash($bytes)) -replace '-', '').ToLowerInvariant()
    } finally { $sha.Dispose() }
}

function Get-GitShortCommitFromPath([string]$StartDir) {
    $dir = $StartDir
    for ($depth = 0; $depth -lt 10 -and $dir; $depth++) {
        $dotGit = Join-Path $dir '.git'
        $gitDir = $null
        if (Test-Path -LiteralPath $dotGit -PathType Container) {
            $gitDir = $dotGit
        } elseif (Test-Path -LiteralPath $dotGit -PathType Leaf) {
            $pointer = [IO.File]::ReadAllText($dotGit).Trim()
            if ($pointer -match '^gitdir:\s*(.+)$') {
                $rawTarget = $Matches[1].Trim().Replace('/', '\')
                $gitDir = if ([IO.Path]::IsPathRooted($rawTarget)) { $rawTarget } else { Join-Path $dir $rawTarget }
            }
        }
        if ($gitDir) {
            $headPath = Join-Path $gitDir 'HEAD'
            if (!(Test-Path -LiteralPath $headPath -PathType Leaf)) { return $null }
            $head = [IO.File]::ReadAllText($headPath).Trim()
            $hash = $null
            if ($head -match '^ref:\s*(.+)$') {
                $refRel = $Matches[1].Trim()
                $refFile = Join-Path $gitDir ($refRel.Replace('/', '\'))
                if (Test-Path -LiteralPath $refFile -PathType Leaf) {
                    $hash = [IO.File]::ReadAllText($refFile).Trim()
                } else {
                    $packed = Join-Path $gitDir 'packed-refs'
                    if (Test-Path -LiteralPath $packed -PathType Leaf) {
                        foreach ($line in [IO.File]::ReadAllLines($packed)) {
                            if ($line -match '^([0-9a-fA-F]{40})\s+(.+)$' -and $Matches[2].Trim() -ceq $refRel) {
                                $hash = $Matches[1]
                                break
                            }
                        }
                    }
                }
            } elseif ($head -match '^[0-9a-fA-F]{40}$') {
                $hash = $head
            }
            if ($hash -and $hash -match '^[0-9a-fA-F]{7,40}$') {
                return $hash.Substring(0, 7).ToLowerInvariant()
            }
            return $null
        }
        $parent = Split-Path -Path $dir -Parent
        if (!$parent -or $parent -eq $dir) { break }
        $dir = $parent
    }
    return $null
}

function Test-PowerShellSyntax([string]$Path) {
    $tokens = $null
    $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors)
    $list = @()
    if ($errors) {
        $list = @($errors | ForEach-Object { "第 $($_.Extent.StartLineNumber) 行：$($_.Message)" })
    }
    return @{Valid=($list.Count -eq 0); Errors=$list}
}

function Invoke-RepoSyncProbe([string]$SourceDir, [int]$TimeoutMs = 1500, [int]$TestDelayMs = 0) {
    $ps = [PowerShell]::Create()
    [void]$ps.AddScript({
        param([string]$Dir, [int]$DelayMs)
        if ($DelayMs -gt 0) { Start-Sleep -Milliseconds $DelayMs }
        $repoEntry = Join-Path $Dir 'uaea.ps1'
        if (!(Test-Path -LiteralPath $repoEntry -PathType Leaf)) {
            return @{Found=$false; RepoEntry=$repoEntry; Error=$null}
        }
        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            $repoSha = ([BitConverter]::ToString($sha.ComputeHash([IO.File]::ReadAllBytes($repoEntry))) -replace '-', '').ToLowerInvariant()
            $repoInstaller = Join-Path $Dir 'install-uaea.ps1'
            $instSha = $null
            if (Test-Path -LiteralPath $repoInstaller -PathType Leaf) {
                $instSha = ([BitConverter]::ToString($sha.ComputeHash([IO.File]::ReadAllBytes($repoInstaller))) -replace '-', '').ToLowerInvariant()
            }
        } finally { $sha.Dispose() }
        # Resolve short git commit in pure .NET (no subprocess)
        $commit = $null
        $cur = $Dir
        for ($depth = 0; $depth -lt 10 -and $cur; $depth++) {
            $dotGit = Join-Path $cur '.git'
            $gitDir = $null
            if (Test-Path -LiteralPath $dotGit -PathType Container) { $gitDir = $dotGit }
            elseif (Test-Path -LiteralPath $dotGit -PathType Leaf) {
                $ptr = [IO.File]::ReadAllText($dotGit).Trim()
                if ($ptr -match '^gitdir:\s*(.+)$') {
                    $rawT = $Matches[1].Trim().Replace('/', '\')
                    $gitDir = if ([IO.Path]::IsPathRooted($rawT)) { $rawT } else { Join-Path $cur $rawT }
                }
            }
            if ($gitDir) {
                $headPath = Join-Path $gitDir 'HEAD'
                if (Test-Path -LiteralPath $headPath -PathType Leaf) {
                    $head = [IO.File]::ReadAllText($headPath).Trim()
                    $hash = $null
                    if ($head -match '^ref:\s*(.+)$') {
                        $refRel = $Matches[1].Trim()
                        $refFile = Join-Path $gitDir ($refRel.Replace('/', '\'))
                        if (Test-Path -LiteralPath $refFile -PathType Leaf) {
                            $hash = [IO.File]::ReadAllText($refFile).Trim()
                        } else {
                            $packed = Join-Path $gitDir 'packed-refs'
                            if (Test-Path -LiteralPath $packed -PathType Leaf) {
                                foreach ($line in [IO.File]::ReadAllLines($packed)) {
                                    if ($line -match '^([0-9a-fA-F]{40})\s+(.+)$' -and $Matches[2].Trim() -ceq $refRel) {
                                        $hash = $Matches[1]; break
                                    }
                                }
                            }
                        }
                    } elseif ($head -match '^[0-9a-fA-F]{40}$') {
                        $hash = $head
                    }
                    if ($hash -and $hash -match '^[0-9a-fA-F]{7,40}$') { $commit = $hash.Substring(0, 7).ToLowerInvariant() }
                }
                break
            }
            $parent = Split-Path -Path $cur -Parent
            if (!$parent -or $parent -eq $cur) { break }
            $cur = $parent
        }
        return @{Found=$true; RepoEntry=$repoEntry; RepoSha=$repoSha; InstallerSha=$instSha; RepoCommit=$commit; Error=$null}
    }).AddArgument($SourceDir).AddArgument($TestDelayMs)
    $async = $ps.BeginInvoke()
    if (!$async.AsyncWaitHandle.WaitOne($TimeoutMs)) {
        try { [void]$ps.BeginStop($null, $null) } catch {}
        return @{TimedOut=$true}
    }
    try {
        $out = $ps.EndInvoke($async)
        if ($ps.HadErrors -and $ps.Streams.Error.Count -gt 0) {
            return @{TimedOut=$false; Found=$false; Error=$ps.Streams.Error[0].Exception.Message}
        }
        if ($out -and $out.Count -gt 0) { return $out[0] }
        return @{TimedOut=$false; Found=$false; Error='仓库探针未返回结果'}
    } catch {
        return @{TimedOut=$false; Found=$false; Error=$_.Exception.Message}
    } finally {
        try { $ps.Dispose() } catch {}
    }
}

function Get-LauncherSyncState([string]$ScriptPath = $script:LauncherScriptPath, [string]$OverrideSourceDir = $SyncSourceOverride, [int]$ProbeTimeoutMs = 1500, [int]$TestProbeDelayMs = 0) {
    if (!$ScriptPath -or !(Test-Path -LiteralPath $ScriptPath -PathType Leaf)) {
        return @{
            State='unverified'; InstalledVersion='unknown'; RepoVersion=$null
            LocalSha=$null; RepoSha=$null; SourceDir=$OverrideSourceDir
            Reason='无法定位当前启动器脚本路径'; ShimOutdated=$false; MetaPresent=$false
        }
    }
    $scriptDir = Split-Path -Path $ScriptPath -Parent
    $localSha = Get-FileSha256Hex $ScriptPath
    $metaPath = Join-Path $scriptDir 'install-meta.json'
    $shimPath = Join-Path $scriptDir 'UAEA.psm1'
    $isInstalled = [bool]$OverrideSourceDir -or (Test-Path -LiteralPath $metaPath -PathType Leaf) -or (Test-Path -LiteralPath $shimPath -PathType Leaf)
    if (!$isInstalled) {
        $commit = Get-GitShortCommitFromPath $scriptDir
        $ver = if ($commit) { $commit } else { 'sha-' + $localSha.Substring(0, 7) }
        return @{
            State='repo_direct'; InstalledVersion=$ver; RepoVersion=$ver
            LocalSha=$localSha; RepoSha=$localSha; SourceDir=$scriptDir
            Reason=''; ShimOutdated=$false; MetaPresent=$false
        }
    }
    $meta = $null
    $metaPresent = Test-Path -LiteralPath $metaPath -PathType Leaf
    if ($metaPresent) {
        try {
            $meta = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($metaPath))
        } catch {
            return @{
                State='unverified'; InstalledVersion=('sha-' + $localSha.Substring(0, 7)); RepoVersion=$null
                LocalSha=$localSha; RepoSha=$null; SourceDir=$OverrideSourceDir
                Reason=('install-meta.json 解析失败：' + (Get-Printable $_.Exception.Message))
                ShimOutdated=$true; MetaPresent=$true
            }
        }
    }
    $sourceDir = if ($OverrideSourceDir) { $OverrideSourceDir.TrimEnd('\') }
                 elseif ($meta -and $meta.source_dir) { ([string]$meta.source_dir).TrimEnd('\') }
                 else { "\\wsl.localhost\$Distro\" + ($DailyDir.TrimStart('/').Replace('/', '\')) + '\windows' }
    $installedVer = if ($meta -and $meta.display_version) { [string]$meta.display_version }
                    elseif ($meta -and $meta.git_commit) { [string]$meta.git_commit }
                    else { 'sha-' + $localSha.Substring(0, 7) }
    $shimOutdatedBase = !$meta -or !$meta.shim_version -or ([int]$meta.shim_version -lt $script:ExpectedShimVersion)
    $repoEntry = Join-Path $sourceDir 'uaea.ps1'
    try {
        $probe = $null
        if ($sourceDir.StartsWith('\\') -or $TestProbeDelayMs -gt 0) {
            $probe = Invoke-RepoSyncProbe $sourceDir $ProbeTimeoutMs $TestProbeDelayMs
            if ($probe.TimedOut) {
                return @{
                    State='unverified'; InstalledVersion=$installedVer; RepoVersion=$null
                    LocalSha=$localSha; RepoSha=$null; SourceDir=$sourceDir
                    Reason="仓库校验超时（超过 ${ProbeTimeoutMs} ms）：$sourceDir"
                    ShimOutdated=$shimOutdatedBase; MetaPresent=$metaPresent
                }
            }
            if ($probe.Error) {
                return @{
                    State='unverified'; InstalledVersion=$installedVer; RepoVersion=$null
                    LocalSha=$localSha; RepoSha=$null; SourceDir=$sourceDir
                    Reason=('校验仓库同步失败：' + (Get-Printable $probe.Error))
                    ShimOutdated=$shimOutdatedBase; MetaPresent=$metaPresent
                }
            }
            if (!$probe.Found) {
                return @{
                    State='unverified'; InstalledVersion=$installedVer; RepoVersion=$null
                    LocalSha=$localSha; RepoSha=$null; SourceDir=$sourceDir
                    Reason="无法访问仓库文件：$repoEntry"
                    ShimOutdated=$shimOutdatedBase; MetaPresent=$metaPresent
                }
            }
            $repoSha = $probe.RepoSha
            $repoCommit = $probe.RepoCommit
            $repoInstSha = $probe.InstallerSha
        } else {
            if (!(Test-Path -LiteralPath $repoEntry -PathType Leaf)) {
                return @{
                    State='unverified'; InstalledVersion=$installedVer; RepoVersion=$null
                    LocalSha=$localSha; RepoSha=$null; SourceDir=$sourceDir
                    Reason="无法访问仓库文件：$repoEntry"
                    ShimOutdated=$shimOutdatedBase; MetaPresent=$metaPresent
                }
            }
            $repoSha = Get-FileSha256Hex $repoEntry
            $repoCommit = Get-GitShortCommitFromPath $sourceDir
            $repoInstaller = Join-Path $sourceDir 'install-uaea.ps1'
            $repoInstSha = if (Test-Path -LiteralPath $repoInstaller -PathType Leaf) { Get-FileSha256Hex $repoInstaller } else { $null }
        }
        $repoVer = if ($repoCommit) { $repoCommit } else { 'sha-' + $repoSha.Substring(0, 7) }
        $installerChanged = $false
        if ($meta -and $meta.installer_sha256 -and $repoInstSha) {
            $installerChanged = $repoInstSha -cne [string]$meta.installer_sha256
        }
        if ($localSha -cne $repoSha -or $shimOutdatedBase -or $installerChanged) {
            if ($repoVer -ceq $installedVer) {
                $repoVer = if ($localSha -cne $repoSha) { "$repoVer*" } else { "$repoVer·shim" }
            }
            $reason = if ($localSha -cne $repoSha) { '本机已安装版本与仓库源码不一致' }
                      elseif ($shimOutdatedBase) { '命令模块版本需升级至 shim v2' }
                      else { '安装器元数据已更新' }
            return @{
                State='stale'; InstalledVersion=$installedVer; RepoVersion=$repoVer
                LocalSha=$localSha; RepoSha=$repoSha; SourceDir=$sourceDir
                Reason=$reason; ShimOutdated=$shimOutdatedBase; MetaPresent=$metaPresent
            }
        }
        return @{
            State='synced'; InstalledVersion=$installedVer; RepoVersion=$repoVer
            LocalSha=$localSha; RepoSha=$repoSha; SourceDir=$sourceDir
            Reason=''; ShimOutdated=$false; MetaPresent=$metaPresent
        }
    } catch {
        return @{
            State='unverified'; InstalledVersion=$installedVer; RepoVersion=$null
            LocalSha=$localSha; RepoSha=$null; SourceDir=$sourceDir
            Reason=('校验仓库同步失败：' + (Get-Printable $_.Exception.Message))
            ShimOutdated=$shimOutdatedBase; MetaPresent=$metaPresent
        }
    }
}

function Invoke-LauncherSelfUpdate($SyncState, [string]$InstallRoot = $null, [switch]$SkipCommandCheck) {
    if (!$SyncState -or !$SyncState.SourceDir) { throw '缺少仓库来源路径，无法执行自动更新。' }
    $sourceDir = [string]$SyncState.SourceDir
    $repoEntry = Join-Path $sourceDir 'uaea.ps1'
    $repoInstaller = Join-Path $sourceDir 'install-uaea.ps1'
    if (!(Test-Path -LiteralPath $repoEntry -PathType Leaf)) { throw "找不到仓库启动器：$repoEntry" }
    if (!(Test-Path -LiteralPath $repoInstaller -PathType Leaf)) { throw "找不到仓库安装器：$repoInstaller" }
    $entryCheck = Test-PowerShellSyntax $repoEntry
    if (!$entryCheck.Valid) { throw ("仓库 uaea.ps1 语法校验失败，已保留旧版本：" + $entryCheck.Errors[0]) }
    $instCheck = Test-PowerShellSyntax $repoInstaller
    if (!$instCheck.Valid) { throw ("仓库 install-uaea.ps1 语法校验失败，已保留旧版本：" + $instCheck.Errors[0]) }
    $expectedSha = Get-FileSha256Hex $repoEntry
    $tempInstaller = Join-Path ([IO.Path]::GetTempPath()) ('uaea-install-' + [guid]::NewGuid().ToString('N') + '.ps1')
    try {
        Copy-Item -LiteralPath $repoInstaller -Destination $tempInstaller -Force
        $installArgs = @{SourceDirectory=$sourceDir}
        if ($script:isRtx) {
            $installArgs.LauncherProfile = $LauncherProfile
            $installArgs.Distro = $Distro
        }
        if ($InstallRoot) {
            $installArgs.InstallRoot = $InstallRoot
            $installArgs.Distro = $Distro
            $installArgs.DailyDir = $DailyDir
        }
        if ($SkipCommandCheck) { $installArgs.SkipCommandCheck = $true }
        & $tempInstaller @installArgs | Out-Null
    } finally {
        if (Test-Path -LiteralPath $tempInstaller -PathType Leaf) { Remove-Item -LiteralPath $tempInstaller -Force }
    }
    $targetRoot = if ($InstallRoot) { $InstallRoot } else { Split-Path -Path $script:LauncherScriptPath -Parent }
    $installedFile = Join-Path $targetRoot 'launcher.ps1'
    if (!(Test-Path -LiteralPath $installedFile -PathType Leaf)) { throw "更新后未找到 $installedFile" }
    $actualSha = Get-FileSha256Hex $installedFile
    if ($actualSha -cne $expectedSha) { throw '更新后 SHA-256 校验不一致，请重新运行安装器。' }
    if (!$InstallRoot) {
        $moduleFile = Join-Path $targetRoot 'UAEA.psm1'
        if (Test-Path -LiteralPath $moduleFile -PathType Leaf) {
            Import-Module $moduleFile -Force -Global -ErrorAction SilentlyContinue
        }
    }
    $newState = Get-LauncherSyncState $installedFile $sourceDir
    return @{Updated=$true; NewSha=$actualSha; NewVersion=$newState.InstalledVersion; SyncState=$newState}
}

function Confirm-StartupUpdate($SyncState) {
    if (!$SyncState -or $SyncState.State -ne 'stale') { return 'Continue' }
    $bar = '-' * 62
    $localShort = if ($SyncState.LocalSha) { $SyncState.LocalSha.Substring(0, 10) } else { '?' }
    $repoShort = if ($SyncState.RepoSha) { $SyncState.RepoSha.Substring(0, 10) } else { '?' }
    Write-Host $bar -ForegroundColor Yellow
    Write-Host "[!] 已安装的 uaea 启动器已过期" -ForegroundColor Yellow
    Write-Host ("    本机版本：{0}  ({1})" -f $SyncState.InstalledVersion, $localShort) -ForegroundColor Gray
    Write-Host ("    仓库版本：{0}  ({1})" -f $SyncState.RepoVersion, $repoShort) -ForegroundColor Cyan
    Write-Host ("    原因：{0}" -f $SyncState.Reason) -ForegroundColor Gray
    Write-Host '    [U / Enter] 立即更新并重启   [S] 跳过本次   [Esc] 取消退出' -ForegroundColor Yellow
    Write-Host $bar -ForegroundColor Yellow
    while ($true) {
        switch (Read-MenuKey) {
            { $_ -in @('U','Enter') } {
                Write-Host '正在校验语法并更新本地启动器…' -ForegroundColor Cyan
                $res = Invoke-LauncherSelfUpdate $SyncState
                Write-Host ("已更新至版本 {0}（{1}），正在重新启动…" -f $res.NewVersion, $res.NewSha.Substring(0, 10)) -ForegroundColor Green
                if ($null -ne $ReloadState) {
                    $ReloadState.Reload = $true
                    return 'Reload'
                }
                return 'DirectReload'
            }
            'S' { return 'Continue' }
            'Escape' { return 'Cancel' }
        }
    }
}

function Write-CliSyncNotice($SyncState) {
    if (!$SyncState) { return }
    if ($SyncState.State -eq 'stale') {
        Write-Host ("[!] 已安装的 uaea 启动器已过期（{0} -> {1}），运行 uaea 可一键更新。" -f $SyncState.InstalledVersion, $SyncState.RepoVersion) -ForegroundColor Yellow
    } elseif ($SyncState.State -eq 'unverified' -and $SyncState.Reason) {
        Write-Host ("[?] 无法校验 uaea 仓库同步状态：{0}" -f $SyncState.Reason) -ForegroundColor Yellow
    }
}

function Get-MenuPalette {
    $bg = $Host.UI.RawUI.BackgroundColor.ToString()
    $light = @('White','Gray','Yellow','Cyan','Green','Magenta') -contains $bg
    $darkBlue = $bg -eq 'DarkBlue'
    if ($light) {
        return @{
            Text='Black'; Selected='DarkCyan'; Key='DarkBlue'; Muted='DarkGray'
            Divider='DarkGray'; Ok='DarkGreen'; Warn='DarkYellow'; Error='DarkRed'
            GoalOff='DarkCyan'; GoalOn='DarkMagenta'; GoalBase='DarkGray'
        }
    }
    return @{
        Text='White'; Selected='Cyan'; Key='Yellow'
        Muted=$(if ($darkBlue) { 'Gray' } else { 'DarkGray' })
        Divider=$(if ($darkBlue) { 'Gray' } else { 'DarkGray' })
        Ok='Green'; Warn='Yellow'; Error='Red'
        GoalOff='Cyan'; GoalOn='Magenta'
        GoalBase=$(if ($darkBlue) { 'Gray' } else { 'DarkGray' })
    }
}

function Get-GoalBadgeColor($Palette, [string]$Mode = $script:goalMode) {
    switch ($Mode) {
        'guarded_projection' { return $Palette.GoalOn }
        'shadow_capture'     { return $Palette.GoalOff }
        default              { return $Palette.GoalBase }
    }
}

function Get-LaunchEnvironmentLabel {
    if ($script:isRtx) { return '127.0.0.1:8000 · 随会话启停' }
    $mode = $launchModes[$script:LaunchMode]
    $dtype = if ($mode.Dtype) { $mode.Dtype } else { '未设置（默认 bfloat16）' }
    "UAEA_LAUNCH_BUNDLE=$($mode.Bundle)  UAEA_B1_MAMBA_SSM_DTYPE=$dtype"
}

function Get-WslPrefix([string]$RunMode=$script:LaunchMode) {
    if ($script:isRtx) { return @('-d',$Distro,'--exec') }
    $mode = $launchModes[$RunMode]
    if (!$mode) { throw "未知运行档位：$RunMode" }
    # Apply after WSLENV import, for this child only. Retention follows the selected dtype.
    @('-d',$Distro,'--exec','/usr/bin/env','-u','UAEA_B1_RETENTION_INTERVAL','-u','UAEA_B1_MAMBA_SSM_DTYPE',
      "UAEA_LAUNCH_BUNDLE=$($mode.Bundle)")
    if ($mode.Dtype) { "UAEA_B1_MAMBA_SSM_DTYPE=$($mode.Dtype)" }
}

function Read-SettingChoice($Title, [string[]]$Labels, [int]$Current, $Hint) {
    $palette = Get-MenuPalette
    Clear-Host
    $width=[Math]::Max(1,[Math]::Min([Console]::WindowWidth,[Console]::BufferWidth)-1)
    Write-Host $Title -ForegroundColor $palette.Selected
    Write-Host $Hint -ForegroundColor $palette.Muted
    Write-Host '↑↓ 选择，Enter 确认，Esc 返回。也可以直接按数字。' -ForegroundColor $palette.Key
    Write-Host ('-' * [Math]::Min($width, 64)) -ForegroundColor $palette.Divider
    $frame=@{Top=[Console]::CursorTop; Width=$width; Rows=@{}}
    $cursor=$Current
    $visible = [Console]::CursorVisible
    try {
        [Console]::CursorVisible = $false
        while ($true) {
            for ($i=0; $i -lt $Labels.Count; $i++) {
                $marker = if ($i -eq $cursor) { '> ' } else { '  ' }
                $rowColor = if ($i -eq $cursor) { $palette.Selected } else { $palette.Text }
                $segs = @(@{Text=("{0}[{1}] {2}" -f $marker,($i+1),$Labels[$i]); Color=$rowColor})
                if ($i -eq $Current) { $segs += @{Text='  ← 当前'; Color=$palette.Ok} }
                Write-MenuSegments $frame $i $segs
            }
            $key=Read-MenuKey
            switch ($key) {
                'UpArrow'   { $cursor=[Math]::Max(0,$cursor-1) }
                'DownArrow' { $cursor=[Math]::Min($Labels.Count-1,$cursor+1) }
                'Enter'     { return $cursor }
                'Escape'    { return }
                { $_ -match '^(?:D|NumPad)[1-9]$' } {
                    $pick = [int]$key.Substring($key.Length - 1) - 1
                    if ($pick -lt $Labels.Count) { return $pick }
                }
            }
        }
    } finally { [Console]::CursorVisible = $visible }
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

function Get-DefaultUaeaTimeoutMs([string]$Tool, [string]$SubAction) {
    if ($SubAction -in @('stop','purge','purge-plan','start')) { return 30000 }
    return 15000
}

function Stop-UaeaJob($Job) {
    if (!$Job -or !$Job.Process) { return }
    try { if (!$Job.Process.HasExited) { $Job.Process.Kill() } } catch {}
    try { $Job.Process.Dispose() } catch {}
}

function Start-UaeaJson([string]$Tool, [string[]]$CommandArgs, [string]$RunMode=$script:LaunchMode) {
    $argv = @(Get-WslPrefix $RunMode) + @('python3', '-B')
    if ($script:isRtx) { $argv += @("$DailyDir/../../rtx5090d_repl.py", $Tool) }
    else { $argv += "$DailyDir/$Tool.py" }
    $argv += $CommandArgs
    $subAction = if ($CommandArgs -and $CommandArgs.Count -gt 0) { [string]$CommandArgs[0] } else { '' }
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $WslExe
    $info.Arguments = ($argv | ForEach-Object { ConvertTo-ProcessArgument $_ }) -join ' '
    $info.UseShellExecute = $false
    # Parallel WSL catalog/status queries must not race to restore the menu's console input mode.
    if ($script:isRtx) { $info.CreateNoWindow = $true }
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
        return @{Process=$proc; Stdout=$stdout; Stderr=$stderr; Tool=$Tool; Action=$subAction}
    } catch { $proc.Dispose(); throw }
}

function Receive-UaeaJson($Job, [int]$TimeoutMs = 0, [switch]$AllowCancel) {
    $proc = $Job.Process
    if ($TimeoutMs -le 0) { $TimeoutMs = Get-DefaultUaeaTimeoutMs $Job.Tool $Job.Action }
    $sw = [Diagnostics.Stopwatch]::StartNew()
    try {
        $exited = $false
        while ($sw.ElapsedMilliseconds -lt $TimeoutMs) {
            $slice = [Math]::Min(150, [Math]::Max(1, $TimeoutMs - [int]$sw.ElapsedMilliseconds))
            if ($proc.WaitForExit($slice)) { $exited = $true; break }
            if ($AllowCancel -and ![Console]::IsInputRedirected -and [Console]::KeyAvailable) {
                if ((Read-MenuKey) -eq 'Escape') {
                    try { if (!$proc.HasExited) { $proc.Kill() } } catch {}
                    throw ("{0} 已由用户按 Esc 取消（F5 重试）" -f $Job.Tool)
                }
            }
        }
        if (!$exited -and !$proc.HasExited) {
            try { $proc.Kill() } catch {}
            throw ("{0} 响应超时（超过 {1} 秒，F5 重试）" -f $Job.Tool, [Math]::Round($TimeoutMs / 1000.0, 1))
        }
        $raw = if ($Job.Stdout.Wait(2000)) { $Job.Stdout.GetAwaiter().GetResult() } else { '' }
        $err = if ($Job.Stderr.Wait(1000)) { $Job.Stderr.GetAwaiter().GetResult() } else { '' }
        $value = $null
        if ($raw.Trim()) { $value = ConvertFrom-Json -InputObject $raw }
        if ($proc.ExitCode -ne 0 -or $null -eq $value) {
            $why = @($value.detail, $value.reason, $value.error) | Where-Object { $_ } | Select-Object -First 1
            if (!$why) { $why = $err }
            throw ("{0}（退出码 {1}） {2}" -f $Job.Tool,$proc.ExitCode,(Get-Printable $why))
        }
        return $value
    } finally {
        try { if ($proc -and !$proc.HasExited) { $proc.Kill() } } catch {}
        try { if ($proc) { $proc.Dispose() } } catch {}
    }
}

function Invoke-UaeaJson([string]$Tool, [string[]]$CommandArgs, [string]$RunMode=$script:LaunchMode) {
    Receive-UaeaJson (Start-UaeaJson $Tool $CommandArgs $RunMode)
}

function Get-SessionList { Invoke-UaeaJson 'session_manager' @('list') }
function Resolve-ServiceStatus($SelectedStatus) {
    if ($SelectedStatus.state -ne 'blocked' -or $SelectedStatus.query_failed) { return $SelectedStatus }
    $others = @($launchModes.Keys | Where-Object { $_ -ne $script:LaunchMode })
    $invokeIsDefault = (Get-Command Invoke-UaeaJson).ScriptBlock.Equals($script:defaultInvokeJsonFn)
    $found = $null
    if ($invokeIsDefault -and $others.Count -gt 1) {
        $jobs = @()
        try {
            foreach ($name in $others) {
                $jobs += @{Mode=$name; Job=(Start-UaeaJson 'launcher_service' @('status') $name)}
            }
            foreach ($entry in $jobs) {
                try { $candidate = Receive-UaeaJson $entry.Job; $entry.Job = $null }
                catch { return $SelectedStatus }
                if ($candidate.state -ne 'ready' -or !$candidate.run_id) { continue }
                if ($found) { return $SelectedStatus }
                $found = @{
                    state='other_mode'; running_mode=$entry.Mode; run_id=$candidate.run_id
                    stop_allowed=($candidate.stop_allowed -is [bool] -and $candidate.stop_allowed)
                    detail=$candidate.detail; selected_detail=$SelectedStatus.detail
                    metrics_summary=$candidate.metrics_summary
                }
            }
        } catch {
            return $SelectedStatus
        } finally {
            foreach ($entry in $jobs) {
                if ($entry.Job) { Stop-UaeaJob $entry.Job }
            }
        }
    } else {
        foreach ($name in $others) {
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
        'managed_busy' { '已有会话占用' }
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

$script:defaultSessionListFn = (Get-Command Get-SessionList).ScriptBlock
$script:defaultModelStateFn = (Get-Command Get-ModelState).ScriptBlock
$script:defaultMenuModelStateFn = (Get-Command Get-MenuModelState).ScriptBlock
$script:defaultInvokeJsonFn = (Get-Command Invoke-UaeaJson).ScriptBlock
$script:defaultReceiveJsonFn = (Get-Command Receive-UaeaJson).ScriptBlock

function Get-LauncherSnapshot([switch]$ShowProgress, [int]$TimeoutMs = 15000) {
    $canParallel = (Get-Command Get-SessionList).ScriptBlock.Equals($script:defaultSessionListFn) -and
                   (Get-Command Get-ModelState).ScriptBlock.Equals($script:defaultModelStateFn) -and
                   (Get-Command Get-MenuModelState).ScriptBlock.Equals($script:defaultMenuModelStateFn) -and
                   (Get-Command Invoke-UaeaJson).ScriptBlock.Equals($script:defaultInvokeJsonFn)
    if (!$canParallel) {
        $listError = $null
        try { $data = Get-SessionList }
        catch { $listError = $_.Exception.Message; $data = @{sessions=@(); warnings=@($listError)} }
        $service = Get-MenuModelState
        return @{Data=$data; Service=$service; ListError=$listError; Cancelled=$false}
    }
    $listJob = $null; $svcJob = $null
    $listError = $null; $svcError = $null
    $data = $null; $service = $null
    $cancelled = $false
    try {
        try { $listJob = Start-UaeaJson 'session_manager' @('list') } catch { $listError = $_.Exception.Message }
        try { $svcJob = Start-UaeaJson 'launcher_service' @('status') } catch { $svcError = $_.Exception.Message }
        $sw = [Diagnostics.Stopwatch]::StartNew()
        $hasRealProcs = ($listJob -and $listJob.Process) -or ($svcJob -and $svcJob.Process)
        if ($ShowProgress -and $hasRealProcs) {
            while ($sw.ElapsedMilliseconds -lt $TimeoutMs) {
                $listDone = !$listJob -or !$listJob.Process -or $listJob.Process.HasExited
                $svcDone = !$svcJob -or !$svcJob.Process -or $svcJob.Process.HasExited
                if ($listDone -and $svcDone) { break }
                if (![Console]::IsInputRedirected -and [Console]::KeyAvailable) {
                    if ((Read-MenuKey) -eq 'Escape') {
                        $cancelled = $true
                        break
                    }
                }
                Write-Host ("`r正在读取会话列表和模型状态… ({0} · Esc 取消)   " -f $sw.Elapsed.ToString('mm\:ss')) -NoNewline
                Start-Sleep -Milliseconds 150
            }
            Write-Host ''
        }
        if ($cancelled) {
            return @{Data=@{sessions=@(); warnings=@()}; Service=@{state='stopped'; detail='已取消'}; ListError=$null; Cancelled=$true}
        }
        $rem1 = [Math]::Max(200, $TimeoutMs - [int]$sw.ElapsedMilliseconds)
        if ($listJob) {
            try {
                if ((Get-Command Receive-UaeaJson).ScriptBlock.Equals($script:defaultReceiveJsonFn)) {
                    $data = Receive-UaeaJson $listJob $rem1 -AllowCancel:$ShowProgress
                } else {
                    $data = Receive-UaeaJson $listJob
                }
            } catch { $listError = $_.Exception.Message }
            finally { $listJob = $null }
        }
        if ($null -eq $data) { $data = @{sessions=@(); warnings=@($listError)} }
        $rem2 = [Math]::Max(200, $TimeoutMs - [int]$sw.ElapsedMilliseconds)
        if ($svcJob) {
            try {
                $rawSvc = if ((Get-Command Receive-UaeaJson).ScriptBlock.Equals($script:defaultReceiveJsonFn)) {
                    Receive-UaeaJson $svcJob $rem2 -AllowCancel:$ShowProgress
                } else {
                    Receive-UaeaJson $svcJob
                }
                $service = Resolve-ServiceStatus $rawSvc
            } catch { $svcError = $_.Exception.Message }
            finally { $svcJob = $null }
        }
        if ($null -eq $service) {
            $service = @{state='blocked'; detail=$svcError; stop_allowed=$false; query_failed=$true}
        }
        return @{Data=$data; Service=$service; ListError=$listError; Cancelled=$false}
    } finally {
        Stop-UaeaJob $listJob
        Stop-UaeaJob $svcJob
    }
}

function Read-MenuKey { return [Console]::ReadKey($true).Key.ToString() }
function Wait-Menu { Write-Host '按任意键返回'; [void](Read-MenuKey) }

function Show-Storage($Data) {
    Write-Host '会话存储（已分配的磁盘空间）'
    foreach ($s in @($Data.sessions | Sort-Object bytes -Descending)) {
        $visibility = if ($s.hidden) { '已移除' } else { '日常' }
        Write-Host ('  {0,-12} {1} {2}' -f (Format-Size $s.bytes),(Pad-MenuCell $visibility 8),(Get-Printable $s.name))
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
    if ($script:isRtx) {
        $s = Get-ModelState
        if ($s.state -eq 'stopped') { return $true }
        Write-ModelState $s
        Wait-Menu
        return $false
    }
    Write-Host '正在检查会话所需的模型服务…'
    $s = Get-OrStartModelService
    $loading = $s.state -eq 'starting'
    $wait = [Diagnostics.Stopwatch]::StartNew()
    if ($loading) { Write-Host 'Guard 正在准备模型，Esc 返回菜单，启动进程继续运行。' }
    while ($s.state -eq 'starting' -and $wait.Elapsed.TotalMinutes -lt 15) {
        $pollGap = [Diagnostics.Stopwatch]::StartNew()
        while ($pollGap.ElapsedMilliseconds -lt 2000) {
            if ([Console]::KeyAvailable -and (Read-MenuKey) -eq 'Escape') {
                Write-Host ''
                return $false
            }
            $elapsed = $wait.Elapsed.ToString('mm\:ss')
            Write-Host ("`r正在等待 Guard 就绪 · 已等待 {0} · Esc 返回菜单   " -f $elapsed) -NoNewline -ForegroundColor Gray
            Start-Sleep -Milliseconds 150
        }
        $s = Get-ModelState
    }
    if ($loading) { Write-Host '' }
    if ($s.state -eq 'ready') {
        if ($loading) { Write-Host '模型已就绪，正在打开会话。' -ForegroundColor Green }
        return $true
    }
    if ($s.state -eq 'starting') { Write-Host '等待就绪已满 15 分钟。返回会话列表可继续查看启动状态。' }
    Write-ModelState $s
    Wait-Menu
    return $false
}

function Confirm-Step2GoalMode([string]$Name) {
    if ($Name -inotmatch '^step2' -or $script:goalMode -ne 'baseline') { return $true }
    $bar = '-' * 62
    Write-Host $bar -ForegroundColor Yellow
    Write-Host "[!] Step 2 安全核验：$Name" -ForegroundColor Yellow
    Write-Host "    会话 $Name 当前使用 baseline，未启用 --goal-sidecar，无法取得旁路记录。" -ForegroundColor Yellow
    Write-Host '    [2] Step 2 OFF（shadow_capture）     [3] Step 2 ON（guarded_projection）' -ForegroundColor Cyan
    Write-Host '    [B] 确认本次仍用 baseline            [Esc / Enter] 取消并返回列表' -ForegroundColor Gray
    Write-Host $bar -ForegroundColor Yellow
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
    if ($script:isRtx) {
        $argv = @(Get-WslPrefix) + @('python3','-B',"$DailyDir/../../h3_harness_interactive_repl.py",
            '--profile','5090d','--rtx-harness','0.177.0','--rtx-daily','menu',
            '--rtx-session',$Name,'--rtx-goal-mode',$script:goalMode)
        if ($Source) { $argv += @('--branch-from', $Source) }
    } else {
        $argv = @(Get-WslPrefix) + @('bash', "$DailyDir/start_runtime.sh", $Name)
        if ($Source) { $argv += @('--from', $Source) }
    }
    $argv += @('--expected-profile', $Identity)
    $palette = Get-MenuPalette
    $bannerColor = Get-GoalBadgeColor $palette $script:goalMode
    $profileLabel = if ($script:isRtx) { '硬件配置' } else { '缓存档位' }
    Write-Host ("启动 Daily | 目标会话: {0} | Goal: {1} | {2}: {3}" -f $Name, $goalModes[$script:goalMode].Label, $profileLabel, $launchModes[$script:LaunchMode].Label) -ForegroundColor $bannerColor
    if ($script:goalMode -ne 'baseline') {
        if (!$goalModes.Contains($script:goalMode)) { throw "未知 Goal 模式：$script:goalMode" }
        if (!$script:isRtx) { $argv += @('--goal-sidecar', '--goal-projection-mode', $script:goalMode) }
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

function Test-SessionName([string]$Value) {
    return [bool]($Value -and $Value -match '^[\p{L}\p{Nd}][\p{L}\p{Nd}_-]{0,63}$')
}

function Read-NewName {
    while ($true) {
        $value = Read-Host '新会话名称（回车取消）'
        if (!$value) { return }
        if (Test-SessionName $value) { return $value }
        Write-Host '名称需以字母或数字开头，可含中文、数字、短横线和下划线，最多 64 个字符。请重新输入或回车取消。' -ForegroundColor Yellow
    }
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
            if (!$name) { return }
            if (!(Confirm-Step2GoalMode $name)) { return @{Cancelled=$true} }
            if (Confirm-ServiceReady) {
                $new = Invoke-UaeaJson 'session_manager' @('new', $name)
                return @{Name=$name; Source=$plan.source; Identity=$new.profile_identity; GoalConfirmed=$true}
            }
        }
        'resume' {
            if ($plan.detail) { Write-Host (Get-Printable $plan.detail) }
            if (!(Confirm-Step2GoalMode $Selected.name)) { return @{Cancelled=$true} }
            if (Confirm-ServiceReady) {
                return @{Name=$Selected.name; Source=''; Identity=$plan.profile_identity; GoalConfirmed=$true}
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
    if ($script:isRtx) {
        Write-Host 'Enter / Esc  回到 PowerShell    M  返回会话列表'
        do { $key = Read-MenuKey } until ($key -in @('Enter','Escape','M'))
        if ($key -eq 'M') { return 'List' }
        return 'Exit'
    }
    $stop = [bool]$StopFirst
    while ($true) {
        if ($stop) {
            try { if (Request-ModelStop) { return 'Exit' } }
            catch { Write-Host (Get-Printable $_.Exception.Message) -ForegroundColor Yellow }
            $stop = $false
        }
        Write-Host 'Enter / Esc  回到 PowerShell（保持模型现状）'
        Write-Host 'T            停止模型并退出'
        Write-Host 'M            返回会话列表（Menu）'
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

function Get-MenuWidthBound([string]$Text) {
    # Conservative wrap-safety ceiling: WinPS 5.1 ConHost (CP936) can render
    # ambiguous non-ASCII characters as two cells.
    return $Text.Length + [regex]::Matches($Text,'[^\x00-\x7f]').Count
}

function Get-DisplayCellWidth([string]$Text) {
    # Accurate column-alignment width: separates true wide CJK/fullwidth ranges
    # from 1-cell punctuation (e.g. middle dot, ellipsis, arrows).
    if (!$Text) { return 0 }
    return $Text.Length + [regex]::Matches($Text, $script:WideCellPattern).Count
}

function Pad-MenuCell([string]$Text, [int]$TargetCells) {
    $pad = [Math]::Max(0, $TargetCells - (Get-DisplayCellWidth $Text))
    return $Text + (' ' * $pad)
}

function Format-SessionLine($s, [bool]$Selected) {
    $marker = if ($Selected) { '>' } else { ' ' }
    $state = if ($s.active) { '使用中' } else { Get-Printable $s.status }
    return ('{0} {1}   {2,3}轮   {3,10}   {4}   {5}' -f $marker,(Format-Activity $s.last_activity),$s.turns,(Format-Size $s.bytes),(Pad-MenuCell $state 8),(Get-Printable $s.name))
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
    $nameCell = [Math]::Max((Get-DisplayCellWidth $name), (Get-MenuWidthBound $name))
    $gap = ' ' * [Math]::Max(2, ($nameWidth - $nameCell + 2))
    $time = if ($heading) { '最近活动' } else { Format-Activity $Item.last_activity }
    $turns = if ($heading) { '轮数' } elseif ($null -eq $Item.turns) { '?' } else { [string]$Item.turns }
    $timeCell = [Math]::Max((Get-DisplayCellWidth $time), (Get-MenuWidthBound $time))
    return $marker + $name + $gap + $time + (' ' * [Math]::Max(1, 14 - $timeCell)) + $turns
}

function Get-PickerHint([bool]$Removed, [int]$Width, [bool]$HasUpdate=$false) {
    $candidates = if ($Removed) {
        @(
            '↑↓ 选会话  R 恢复  P/Del 删预览  I 审计  Tab 日常  空格 / F1 菜单',
            '↑↓ 选会话    R 恢复    空格 / F1 打开操作菜单',
            '空格 / F1 操作菜单    R 恢复',
            '空格 / F1 操作',
            '空格/F1'
        )
    } elseif ($script:isRtx) {
        @(
            'Enter 继续  N 新建  M Goal  G 状态  Tab 切换  空格 / F1 菜单',
            'Enter 继续  N 新建  M Goal  空格 / F1 菜单',
            'N 新建  M Goal  F1 菜单',
            'F1'
        )
    } elseif ($HasUpdate) {
        @(
            'Enter 继续  N 新建  M Goal  K 档位  S 启动  U 更新  空格 / F1 菜单',
            'Enter 继续  N 新建  M Goal  U 更新  空格 / F1 菜单',
            '空格 / F1 操作菜单    Enter 继续',
            '空格 / F1 操作',
            '空格/F1'
        )
    } else {
        @(
            'Enter 继续  N 新建  M Goal  K 档位  S 启动  Tab 切换  空格 / F1 菜单',
            '↑↓ 选会话    Enter 继续    空格 / F1 打开操作菜单',
            '空格 / F1 操作菜单    Enter 继续',
            '空格 / F1 操作',
            '空格/F1'
        )
    }
    foreach ($hint in $candidates) {
        if ((Get-MenuWidthBound $hint) -le $Width) { return $hint }
    }
    return 'F1'
}

function Get-PickerActions($ListKeys, $ServiceKeys, [bool]$HasSession, [bool]$Removed, $SyncState=$null) {
    $updateLabel = if ($SyncState -and $SyncState.State -eq 'stale') {
        "更新启动器      $($SyncState.InstalledVersion) -> $($SyncState.RepoVersion)"
    } else {
        '检查启动器更新'
    }
    $settings=[ordered]@{
        K="模型缓存档位    $($launchModes[$script:LaunchMode].Label)"
        M="Goal 研究模式   $($goalModes[$script:goalMode].Label)"
        U=$updateLabel
    }
    if ($script:isRtx) { $settings.Remove('K') }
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
        Frame=$null; Notice=''; FullNotice=''; Color=$null; Preview=''; Target=''; Pending=$null
        PollJob=$null; PollStale=$false; Observation=$null; ShowMetrics=$false; PreviewWarning=$false
        SyncState=$null; Palette=(Get-MenuPalette)
        Dwell=[Diagnostics.Stopwatch]::StartNew(); Poll=[Diagnostics.Stopwatch]::StartNew()
        Loading=[Diagnostics.Stopwatch]::new(); EnterQuiet=[Diagnostics.Stopwatch]::new()
    }
}

function Write-MenuSegments($Frame, [int]$Row, [object[]]$Segments) {
    if ($Frame.Top+$Row -ge [Console]::BufferHeight -or $Frame.Width -ge [Console]::BufferWidth) { return }
    $remaining = $Frame.Width
    $clipped = @()
    $sigParts = @()
    foreach ($seg in $Segments) {
        if ($remaining -le 0) { break }
        $txt = [string]$seg.Text
        if (!$txt) { continue }
        $w = Get-MenuWidthBound $txt
        if ($w -gt $remaining) {
            $txt = Fit-MenuLine $txt $remaining
            $w = Get-MenuWidthBound $txt
        }
        $clipped += @{Text=$txt; Color=$seg.Color}
        $sigParts += ("{0}:{1}" -f $seg.Color, $txt)
        $remaining -= $w
    }
    $sig = $sigParts -join "`0"
    $old = $Frame.Rows[$Row]
    if ($old -and $old.Sig -ceq $sig) { return }
    [Console]::SetCursorPosition(0,$Frame.Top+$Row)
    foreach ($seg in $clipped) {
        if ($null -eq $seg.Color) { Write-Host $seg.Text -NoNewline }
        else { Write-Host $seg.Text -NoNewline -ForegroundColor $seg.Color }
    }
    $end = [Console]::CursorLeft
    if ($old -and $old.End -gt $end) { [Console]::Write(' ' * ($old.End-$end)) }
    $Frame.Rows[$Row] = @{Sig=$sig; End=$end}
}

function Write-MenuRow($Frame, [int]$Row, [string]$Text, $Color) {
    Write-MenuSegments $Frame $Row @(@{Text=$Text; Color=$Color})
}

function Write-FeedbackRow($Frame, $View) {
    $msg = [string]$View.Notice
    if (!$msg) {
        Write-MenuRow $Frame $Frame.Feedback '' $null
        return
    }
    $suffix = ' [E]全文'
    $isTruncated = (Get-MenuWidthBound $msg) -gt $Frame.Width
    if ($isTruncated -and $View.FullNotice -and $Frame.Width -ge 20) {
        $avail = $Frame.Width - (Get-MenuWidthBound $suffix)
        $short = Fit-MenuLine $msg $avail
        Write-MenuSegments $Frame $Frame.Feedback @(
            @{Text=$short; Color=$View.Color},
            @{Text=$suffix; Color=$View.KeyColor}
        )
        return
    }
    Write-MenuRow $Frame $Frame.Feedback $msg $View.Color
}

function Set-MenuNotice($View, [string]$Message, $Color=$null) {
    $View.Notice = $Message
    $View.Color = $Color
    $isErrorLike = $Color -and ($Color -eq $View.WarnColor -or ($View.Palette -and $Color -eq $View.Palette.Error))
    $View.FullNotice = if ($isErrorLike -and $Message) { $Message } else { '' }
    if ($View.Frame) { Write-FeedbackRow $View.Frame $View }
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

function Format-ActionRow($ActionItem, [bool]$IsSelected, [int]$LabelWidth, $Palette, $SelectedColor) {
    if (!$ActionItem.Key) {
        return @(@{Text=$ActionItem.Value; Color=$Palette.Muted})
    }
    $marker = if ($IsSelected) { '> ' } else { '  ' }
    $textColor = if ($IsSelected) { $SelectedColor } else { $Palette.Text }
    if ($ActionItem.Key -in @('Enter','Escape')) {
        return @(@{Text=($marker + $ActionItem.Value); Color=$textColor})
    }
    $badgeKey = if ($ActionItem.Key -eq 'P') { 'P/Del' } else { $ActionItem.Key }
    $padded = Pad-MenuCell ($marker + $ActionItem.Value) $LabelWidth
    $keyColor = if ($IsSelected) { $SelectedColor } else { $Palette.Key }
    return @(
        @{Text=$padded; Color=$textColor},
        @{Text="  [$badgeKey]"; Color=$keyColor}
    )
}

function Read-SessionMenu($Items, [ref]$Selection, $Service, $Title, $ListKeys, $ServiceKeys, $SelectedColor, $KeyColor, $View) {
    $removed = $Title -eq '已移除会话'
    $palette = if ($View.Palette) { $View.Palette } else { Get-MenuPalette }
    $width = [Math]::Max(1,[Math]::Min([Console]::WindowWidth,[Console]::BufferWidth)-1)
    $height = [Console]::WindowHeight
    if ($height -lt 10 -or $width -lt 16) {
        $View.Frame=$null
        Clear-Host
        Write-Host '请放大窗口，Esc 返回' -NoNewline
        while ([Console]::WindowHeight -lt 10 -or [Math]::Min([Console]::WindowWidth,[Console]::BufferWidth) -lt 17) {
            if ([Console]::KeyAvailable -and (Read-MenuKey) -eq 'Escape') { return 'Escape' }
            Start-Sleep -Milliseconds 120
        }
        return 'Resize'
    }
    $actions = @(Get-PickerActions $ListKeys $ServiceKeys ($Items.Count -gt 0) $removed $View.SyncState)
    $actionLabelWidth = 28
    foreach ($act in $actions) {
        if ($act.Key -and $act.Key -notin @('Enter','Escape')) {
            $w = (Get-DisplayCellWidth $act.Value) + 2
            if ($w -gt $actionLabelWidth) { $actionLabelWidth = $w }
        }
    }
    $actionLabelWidth = [Math]::Min($actionLabelWidth, [Math]::Max(16, $width - 10))
    $inActions = $View.ActionsOpen
    $rowCount = if ($inActions) { $actions.Count } else { $Items.Count }
    $gap = [int]($height -ge 16)
    $firstRow = 3+$gap-[int][bool]$inActions
    $slots = [Math]::Max(1,[Math]::Min([Math]::Min(15,$rowCount),$height-8-2*$gap+[int][bool]$inActions))
    $detailRow = $firstRow+$slots+$gap
    $hasUpdate = [bool]($View.SyncState -and $View.SyncState.State -eq 'stale')
    $layout = "$width/$height/$slots/$Title/$inActions/$hasUpdate"
    $visible = [Console]::CursorVisible
    try {
        [Console]::CursorVisible=$false
        if (!$View.Frame -or $View.Frame.Layout -cne $layout) {
            Clear-Host
            $top = [Console]::CursorTop
            $View.Frame = @{Layout=$layout; Width=$width; Top=$top; Rows=@{}; Feedback=$detailRow+2}
            $hint = if (!$inActions) { Get-PickerHint $removed $width $hasUpdate }
                    elseif ($width -ge 40) { '↑↓ 选择    Enter 执行    Esc 返回' } else { '↑↓选 Enter执行 Esc返回' }
            if (!$inActions) { Write-MenuRow $View.Frame ($firstRow-1) (Format-PickerRow $null $width $false) $View.MutedColor }
            if ($gap) { Write-MenuRow $View.Frame ($firstRow+$slots) ('-' * $width) $palette.Divider }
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
            $goalColor = Get-GoalBadgeColor $palette $script:goalMode
            $headerSegs = @(
                @{Text="UAEA $heading $position"; Color=$palette.Text},
                @{Text='  '; Color=$null},
                @{Text="[Goal $($goalModes[$script:goalMode].Label)]"; Color=$goalColor}
            )
            if ($View.SyncState) {
                switch ($View.SyncState.State) {
                    'synced'      { $headerSegs += @{Text="  v:$($View.SyncState.InstalledVersion)"; Color=$palette.Muted} }
                    'repo_direct' { $headerSegs += @{Text="  v:$($View.SyncState.InstalledVersion)·repo"; Color=$palette.Muted} }
                    'stale'       { $headerSegs += @{Text="  [!] 已过期 $($View.SyncState.InstalledVersion)->$($View.SyncState.RepoVersion) [U]更新"; Color=$palette.Warn} }
                    'unverified'  { $headerSegs += @{Text='  [?] 未校验同步'; Color=$palette.Warn} }
                }
            }
            Write-MenuSegments $frame 0 $headerSegs
            $model = switch ($Service.state) {
                'managed_busy' { '模型  已有会话占用' }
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
            $nextColor = if ($Service.state -eq 'other_mode') { $View.WarnColor } else { $View.MutedColor }
            Write-MenuSegments $frame 1 @(
                @{Text=$model; Color=$modelColor},
                @{Text='  |  '; Color=$palette.Divider},
                @{Text="下次启动 $($launchModes[$script:LaunchMode].Label)"; Color=$nextColor}
            )
            if ($View.ShowMetrics -and $gap -and $Service.metrics_summary) {
                Write-MenuRow $frame 2 (Get-Printable $Service.metrics_summary) $View.MutedColor
            } elseif ($gap) {
                Write-MenuRow $frame 2 ('-' * $width) $palette.Divider
            }
            for ($slot=0; $slot -lt $slots; $slot++) {
                $i=$offset+$slot
                if ($inActions) {
                    $segs = Format-ActionRow $actions[$i] ($i -eq $cursor) $actionLabelWidth $palette $SelectedColor
                    Write-MenuSegments $frame ($firstRow+$slot) $segs
                } else {
                    $line = if ($i -lt $Items.Count) { Format-PickerRow $Items[$i] $width ($i -eq $index) } else { '（没有会话）' }
                    $color = if ($rowCount -and $i -eq $cursor) { $SelectedColor } else { $palette.Text }
                    Write-MenuRow $frame ($firstRow+$slot) $line $color
                }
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
                $preview=if ($removed) { 'P / Del 查看永久删除预览' }
                         elseif ($View.Preview) { $View.Preview } else { '正在核验恢复入口…' }
            }
            if ($inActions) {
                $preview = if ($selected) { '所选会话 · ' + (Get-Printable $selected.name) } else { '当前列表没有会话' }
                $meta = ''
            }
            if ($View.ShowMetrics -and !$gap -and $Service.metrics_summary) { $meta=Get-Printable $Service.metrics_summary }
            $previewColor=if ($View.PreviewWarning -and !$removed) { $View.WarnColor } else { $palette.Text }
            Write-MenuRow $frame $detailRow $preview $previewColor
            Write-MenuRow $frame ($detailRow+1) $meta $View.MutedColor
            Write-FeedbackRow $frame $View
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

function Restart-Launcher([bool]$Removed) {
    $reArgs = @{Action=$(if ($Removed) { 'removed' } else { 'menu' }); Distro=$Distro; DailyDir=$DailyDir; LauncherProfile=$LauncherProfile}
    if (!$script:isRtx) { $reArgs.LaunchMode = $script:LaunchMode }
    & $script:LauncherScriptPath @reArgs
}

function Show-Launcher([bool]$Removed) {
    if ([Console]::IsInputRedirected) { throw '交互菜单需要终端。只读查看可用 uaea list、uaea status 或 uaea storage。' }
    $syncState = Get-LauncherSyncState
    $startupDecision = Confirm-StartupUpdate $syncState
    if ($startupDecision -eq 'Cancel' -or $startupDecision -eq 'Reload') { return }
    if ($startupDecision -eq 'DirectReload') {
        Restart-Launcher $Removed
        return
    }
    $palette = Get-MenuPalette
    $selectedColor = $palette.Selected
    $keyColor = $palette.Key
    $dailyKeys = [ordered]@{Enter='继续会话'; N='新建会话'; X='移出列表'; R='查看已移除会话'; V='查看存储'; F5='刷新状态'; Escape='退出菜单'}
    $removedKeys = [ordered]@{R='恢复会话'; P='预览永久删除'; I='导入审计记录'; V='查看存储'; F5='刷新状态'; Escape='返回日常列表'}
    $serviceKeys = [ordered]@{G='查看模型状态'; S='启动模型'; T='停止模型并退出'}
    if ($script:isRtx) { $serviceKeys = [ordered]@{G='查看模型状态'} }
    $view=New-MenuView
    $view.Palette=$palette
    $view.SyncState=$syncState
    $view.KeyColor=$keyColor
    $view.MutedColor=$palette.Muted
    $view.OkColor=$palette.Ok
    $view.WarnColor=$palette.Warn
    if ($syncState.State -eq 'unverified' -and $syncState.Reason) {
        Set-MenuNotice $view ("[?] 无法校验同步 · " + $syncState.Reason) $view.WarnColor
    }
    $keepName=$null
    $index = 0
    $refresh = $true
    try {
        while ($true) {
            if ($refresh) {
                $initialLoad = !$data
                if ($initialLoad) { Write-Host '正在读取会话列表和模型状态…' }
                $snap = Get-LauncherSnapshot -ShowProgress:$initialLoad
                if ($snap.Cancelled) { return }
                $data = $snap.Data
                $service = $snap.Service
                if ($snap.ListError) {
                    Set-MenuNotice $view ('无法读取会话列表 · F5 重试 · ' + (Get-Printable $snap.ListError)) $view.WarnColor
                }
                $view.PollStale=$true
                if ($service.state -ne 'starting') { $view.Loading.Reset() }
                $view.Target=''; $view.Preview=''
                if ($view.Pending) { $view.Pending.Stale=$true }
                $view.Poll.Restart()
                if ($view.Notice -eq '正在刷新会话和模型状态…') {
                    $view.SyncState = Get-LauncherSyncState
                    Set-MenuNotice $view ("已刷新 · " + (Get-Date -Format HH:mm:ss))
                }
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
            if ($script:isRtx -and $key -in @('S','T','K')) {
                Set-MenuNotice $view (Get-LaunchEnvironmentLabel)
                continue
            }
            $view.ShowMetrics=($key -eq 'G')
            if ($view.Observation) { $service=$view.Observation; $view.Observation=$null }
            if ($key -in @('S','G','F5','T','Enter','N','U')) { $view.PollStale=$true }
            $selected = if ($items.Count) { $items[$index] } else { $null }
            $launch = $null
            try {
                if ($key -in @('Enter','N','I','P','Delete','T','V','U')) { $view.Frame=$null }
                switch ($key) {
                    'Escape' { if ($Removed) { $Removed=$false; $index=0 } else { return } }
                    'Tab' { $Removed = !$Removed; $index=0 }
                    'E' {
                        if ($view.FullNotice) {
                            $view.Frame = $null
                            Clear-Host
                            Write-Host '完整状态 / 错误信息' -ForegroundColor $palette.Warn
                            Write-Host ('-' * 62) -ForegroundColor $palette.Divider
                            Write-Host $view.FullNotice
                            Write-Host ('-' * 62) -ForegroundColor $palette.Divider
                            Wait-Menu
                        }
                    }
                    'U' {
                        $latest = Get-LauncherSyncState
                        $view.SyncState = $latest
                        switch ($latest.State) {
                            'repo_direct' { Set-MenuNotice $view ("当前直接运行仓库脚本（v:$($latest.InstalledVersion)），无需安装更新。") $view.OkColor }
                            'synced'      { Set-MenuNotice $view ("已是最新版本（v:$($latest.InstalledVersion)）。") $view.OkColor }
                            'unverified'  { Set-MenuNotice $view ("无法更新：" + $latest.Reason) $view.WarnColor }
                            'stale' {
                                if ($script:goalMode -ne 'baseline') {
                                    Write-Host "注意：更新重启后 Goal 模式（$($goalModes[$script:goalMode].Label)）将恢复为关闭。" -ForegroundColor Yellow
                                }
                                Write-Host ("正在从仓库更新启动器（{0} -> {1}）…" -f $latest.InstalledVersion, $latest.RepoVersion) -ForegroundColor Cyan
                                $res = Invoke-LauncherSelfUpdate $latest
                                Write-Host ("更新完成（v:{0}），正在重启启动器…" -f $res.NewVersion) -ForegroundColor Green
                                if ($null -ne $ReloadState) {
                                    $ReloadState.Reload = $true
                                    return
                                }
                                Restart-Launcher $Removed
                                return
                            }
                        }
                    }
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
                            if ($launch -and $launch.Cancelled) {
                                Set-MenuNotice $view '已取消进入 Daily。'
                                $launch = $null
                            } elseif ($launch) {
                                $refresh=$true
                            }
                        }
                    }
                    'N' {
                        if (!$Removed) {
                            $name = Read-NewName
                            if ($name) {
                                if (!(Confirm-Step2GoalMode $name)) {
                                    Set-MenuNotice $view '已取消进入 Daily。'
                                } elseif (Confirm-ServiceReady) {
                                    $new = Invoke-UaeaJson 'session_manager' @('new', $name)
                                    $launch = @{Name=$name; Source=''; Identity=$new.profile_identity; GoalConfirmed=$true}
                                    $refresh=$true
                                } else {
                                    $refresh=$true
                                }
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
                    if (!$launch.GoalConfirmed -and !(Confirm-Step2GoalMode $launch.Name)) {
                        Set-MenuNotice $view '已取消进入 Daily。'
                        continue
                    }
                    Invoke-Daily $launch.Name $launch.Source $launch.Identity
                    Write-Host '已离开 Daily 对话。'
                    if ((Show-ExitOptions) -eq 'Exit') { return }
                    if ($script:isRtx) { $keepName = $launch.Name }
                }
            } catch { Set-MenuNotice $view (Get-Printable $_.Exception.Message) $view.WarnColor; $refresh=$true }
        }
    } finally {
        if ($view.Pending) { $view.Pending.Job.Process.Dispose() }
        if ($view.PollJob) { $view.PollJob.Process.Dispose() }
    }
}

function Start-UaeaInterface([string]$Mode) {
    if ($script:isRtx -and $Mode -eq 'help') {
        Write-Host 'uaea 打开 5090D Daily 菜单：N 新建、Enter 续接、M 选 Goal、空格 / F1 操作、Esc 退出。'
        Write-Host 'uaea list / status / storage / removed；h170 / h177 普通 REPL；research / shadow / rehearsal 研究快捷入口；rehearsal-v3 独立 Goal v3 演练。'
        Write-Host 'gpt-oss-20b 32K 随会话启动。Daily 内输入 /quit 停止，M 返回列表。'
        return
    }
    switch ($Mode) {
        'list' {
            Write-CliSyncNotice (Get-LauncherSyncState)
            $data = Get-SessionList
            foreach ($s in @($data.sessions | Sort-Object @{Expression='last_activity';Descending=$true},name)) {
                if (!$s.hidden) { Write-Host (Format-SessionLine $s $false) }
            }
        }
        'status' {
            Write-CliSyncNotice (Get-LauncherSyncState)
            Write-ModelState (Get-ModelState)
        }
        'storage' {
            Write-CliSyncNotice (Get-LauncherSyncState)
            Show-Storage (Get-SessionList)
        }
        'help' { Write-Host 'uaea 打开交互菜单。uaea list / status / storage 只读查看。uaea removed 打开已移除列表。用 K 选择运行档位，M 选择 Goal 研究模式，U 检查/一键更新启动器，Tab 切换日常/已移除列表，或指定 -LaunchMode standard / b1-a / b1-b。按空格或 F1 打开完整操作菜单。' }
        'removed' { Show-Launcher $true }
        default { Show-Launcher $false }
    }
}

if ($MyInvocation.InvocationName -ne '.') { Start-UaeaInterface $Action }

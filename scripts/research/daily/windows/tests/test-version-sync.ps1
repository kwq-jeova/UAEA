# Pure-CPU tests for version stamping, SHA-256 drift detection, AST safety guard,
# safe self-update, non-git fallback, unreachable source handling, and CLI warnings.
param([string]$Launcher = (Join-Path (Split-Path $PSScriptRoot -Parent) 'uaea.ps1'))
$ErrorActionPreference = 'Stop'

$winDir = Split-Path $Launcher -Parent
$realInstaller = Join-Path $winDir 'install-uaea.ps1'

function Check($Ok, [string]$Label) {
    if (!$Ok) { throw $Label }
    Write-Output "PASS $Label"
}

$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$fixture = Join-Path $tempRoot ('uaea-sync-fixture-' + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($fixture)

try {
    $utfBom = [Text.UTF8Encoding]::new($true)
    $utfNoBom = [Text.UTF8Encoding]::new($false)

    # 1. Build a fake git repo with windows/{uaea.ps1,install-uaea.ps1}
    $repoRoot = Join-Path $fixture 'repo'
    $repoWin = Join-Path $repoRoot 'scripts\research\daily\windows'
    $gitHeads = Join-Path $repoRoot '.git\refs\heads'
    [void][IO.Directory]::CreateDirectory($repoWin)
    [void][IO.Directory]::CreateDirectory($gitHeads)
    [IO.File]::WriteAllText((Join-Path $repoRoot '.git\HEAD'), "ref: refs/heads/main`n", $utfNoBom)
    [IO.File]::WriteAllText((Join-Path $gitHeads 'main'), "abc1234567890abcdef1234567890abcdef12345`n", $utfNoBom)
    Copy-Item -LiteralPath $Launcher -Destination (Join-Path $repoWin 'uaea.ps1')
    Copy-Item -LiteralPath $realInstaller -Destination (Join-Path $repoWin 'install-uaea.ps1')

    # 2. Install into isolated temp InstallRoot via install-uaea.ps1
    $installRoot = Join-Path $fixture 'installed-module'
    $installOut = (& $realInstaller -SourceDirectory $repoWin -InstallRoot $installRoot -Distro 'fixture' -DailyDir '/fixture/daily' -SkipCommandCheck | Out-String)
    $installedLauncher = Join-Path $installRoot 'launcher.ps1'
    $installedModule = Join-Path $installRoot 'UAEA.psm1'
    $metaFile = Join-Path $installRoot 'install-meta.json'
    Check ((Test-Path -LiteralPath $installedLauncher) -and (Test-Path -LiteralPath $installedModule) -and (Test-Path -LiteralPath $metaFile)) 'install-uaea.ps1 deploys launcher.ps1, UAEA.psm1 and install-meta.json'
    Check ($installOut.Contains('abc1234')) 'installer output reports git short commit'

    $meta = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($metaFile))
    $psmText = [IO.File]::ReadAllText($installedModule)
    Check ($meta.schema -eq 'uaea.launcher-install.v1' -and $meta.git_commit -eq 'abc1234' -and $meta.display_version -eq 'abc1234' -and $meta.shim_version -eq 2 -and $meta.uaea_sha256.Length -eq 64) 'install-meta.json contains valid commit, sha256 and shim_version=2'
    Check ($psmText.StartsWith('# UAEA managed command shim v2') -and $psmText.Contains('-ReloadState')) 'UAEA.psm1 uses shim v2 with safe reload state'

    # Dot-source installed launcher for sync/update contract tests
    . $installedLauncher -Distro 'fixture' -DailyDir '/fixture/daily'

    # 3. Synced state
    $stSynced = Get-LauncherSyncState $installedLauncher
    Check ($stSynced.State -eq 'synced' -and $stSynced.InstalledVersion -eq 'abc1234' -and $stSynced.LocalSha -ceq $stSynced.RepoSha) 'installed copy matches repo -> synced'

    # 4. Repo-direct checkout state
    $stDirect = Get-LauncherSyncState (Join-Path $repoWin 'uaea.ps1')
    Check ($stDirect.State -eq 'repo_direct' -and $stDirect.InstalledVersion -eq 'abc1234') 'running from repo checkout -> repo_direct with git commit'

    # 5. Byte-level drift on SAME commit (uncommitted repo edit) -> stale with *
    $repoEntry = Join-Path $repoWin 'uaea.ps1'
    $origBytes = [IO.File]::ReadAllBytes($repoEntry)
    $editedText = [IO.File]::ReadAllText($repoEntry) + "`n# uncommitted test edit`n"
    [IO.File]::WriteAllBytes($repoEntry, $utfBom.GetPreamble() + $utfBom.GetBytes($editedText))
    $stDirty = Get-LauncherSyncState $installedLauncher
    Check ($stDirty.State -eq 'stale' -and $stDirty.InstalledVersion -eq 'abc1234' -and $stDirty.RepoVersion -eq 'abc1234*' -and $stDirty.LocalSha -cne $stDirty.RepoSha) 'uncommitted byte drift on same commit -> stale (abc1234*)'

    # 6. Non-interactive CLI warning on stale (no prompt/hang)
    $cliWarn = (Write-CliSyncNotice $stDirty 6>&1 | Out-String)
    Check ($cliWarn.Contains('已过期') -and $cliWarn.Contains('abc1234 -> abc1234*')) 'Write-CliSyncNotice emits non-blocking stale warning'

    # 7. Broken-syntax repo script is REFUSED by AST guard without mutating installed launcher
    $beforeSha = Get-FileSha256Hex $installedLauncher
    $brokenText = $editedText + "`nfunction Broken-Syntax { if ( }`n"
    [IO.File]::WriteAllBytes($repoEntry, $utfBom.GetPreamble() + $utfBom.GetBytes($brokenText))
    $syntaxFailed = $false
    try {
        [void](Invoke-LauncherSelfUpdate $stDirty -InstallRoot $installRoot -SkipCommandCheck)
    } catch {
        $syntaxFailed = $_.Exception.Message.Contains('语法校验失败')
    }
    $afterSha = Get-FileSha256Hex $installedLauncher
    Check ($syntaxFailed -and $beforeSha -ceq $afterSha) 'AST safety guard refuses broken repo script and leaves installed launcher intact'

    # 8. Restore valid edited repo script, advance commit -> self-update + Confirm-StartupUpdate reload sentinel
    [IO.File]::WriteAllText((Join-Path $gitHeads 'main'), "def5678901234567890abcdef1234567890abcde`n", $utfNoBom)
    [IO.File]::WriteAllBytes($repoEntry, $utfBom.GetPreamble() + $utfBom.GetBytes($editedText))
    $stNewCommit = Get-LauncherSyncState $installedLauncher
    Check ($stNewCommit.State -eq 'stale' -and $stNewCommit.RepoVersion -eq 'def5678') 'new commit detected as stale -> def5678'

    # Skip and Cancel paths in Confirm-StartupUpdate
    function Read-MenuKey { 'S' }
    Check ((Confirm-StartupUpdate $stNewCommit) -eq 'Continue') 'Confirm-StartupUpdate S skips update'
    function Read-MenuKey { 'Escape' }
    Check ((Confirm-StartupUpdate $stNewCommit) -eq 'Cancel') 'Confirm-StartupUpdate Escape cancels launch'

    # Directly test Invoke-LauncherSelfUpdate + Confirm-StartupUpdate handoff cleanly
    $updRes = Invoke-LauncherSelfUpdate $stNewCommit -InstallRoot $installRoot -SkipCommandCheck
    Check ($updRes.Updated -and $updRes.NewVersion -eq 'def5678' -and (Get-FileSha256Hex $installedLauncher) -ceq (Get-FileSha256Hex $repoEntry)) 'Invoke-LauncherSelfUpdate atomically updates launcher.ps1 and install-meta.json'
    Check ((Get-LauncherSyncState $installedLauncher).State -eq 'synced') 'post-update sync state is synced'

    # Confirm-StartupUpdate sets ReloadState.Reload = $true on U/Enter without calling exit
    $reloadState = @{Reload=$false}
    $decision = & {
        . $installedLauncher -Distro 'fixture' -DailyDir '/fixture/daily' -ReloadState $reloadState
        function Read-MenuKey { 'Enter' }
        function Invoke-LauncherSelfUpdate($s) { @{Updated=$true; NewVersion='def5678'; NewSha='0123456789abcdef'} }
        Confirm-StartupUpdate @{State='stale'; InstalledVersion='abc1234'; RepoVersion='def5678'; LocalSha='111111111111'; RepoSha='222222222222'; Reason='test'}
    }
    Check ($decision -eq 'Reload' -and $reloadState.Reload -eq $true) 'Confirm-StartupUpdate sets ReloadState.Reload without calling exit'

    # 9. Outdated shim_version=1 triggers stale even when launcher.ps1 bytes match
    $metaV1 = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($metaFile))
    $metaV1.shim_version = 1
    [IO.File]::WriteAllText($metaFile, ($metaV1 | ConvertTo-Json -Depth 4), $utfNoBom)
    $stOldShim = Get-LauncherSyncState $installedLauncher
    Check ($stOldShim.State -eq 'stale' -and $stOldShim.ShimOutdated) 'shim_version=1 detected as stale'

    # 10. Non-git source directory degrades honestly to sha-<7hex>
    $noGitSrc = Join-Path $fixture 'nongit\windows'
    $noGitInst = Join-Path $fixture 'nongit-installed'
    [void][IO.Directory]::CreateDirectory($noGitSrc)
    Copy-Item -LiteralPath $Launcher -Destination (Join-Path $noGitSrc 'uaea.ps1')
    Copy-Item -LiteralPath $realInstaller -Destination (Join-Path $noGitSrc 'install-uaea.ps1')
    [void](& $realInstaller -SourceDirectory $noGitSrc -InstallRoot $noGitInst -Distro 'fixture' -DailyDir '/fixture/daily' -SkipCommandCheck)
    $noGitMeta = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText((Join-Path $noGitInst 'install-meta.json')))
    $expectedPrefix = 'sha-' + $noGitMeta.uaea_sha256.Substring(0, 7)
    Check ($null -eq $noGitMeta.git_commit -and $noGitMeta.display_version -ceq $expectedPrefix) 'non-git source falls back cleanly to sha-<7hex>'

    # 11. Unreachable source directory -> unverified (never claims synced, never crashes)
    $missingSource = Join-Path $fixture 'does-not-exist\windows'
    $stUnreach = Get-LauncherSyncState $installedLauncher $missingSource
    Check ($stUnreach.State -eq 'unverified' -and $stUnreach.Reason.Contains('无法访问仓库文件')) 'unreachable source surfaces loud unverified state'
    $unreachWarn = (Write-CliSyncNotice $stUnreach 6>&1 | Out-String)
    Check ($unreachWarn.Contains('无法校验')) 'CLI emits explicit unverified warning when source unreachable'

    # 12. Bounded sync probe timeout -> returns unverified loudly without stalling startup
    $swTimeout = [Diagnostics.Stopwatch]::StartNew()
    $stTimeout = Get-LauncherSyncState $installedLauncher $repoWin 150 2000
    $swTimeout.Stop()
    Check ($stTimeout.State -eq 'unverified' -and $stTimeout.Reason.Contains('仓库校验超时') -and $swTimeout.ElapsedMilliseconds -lt 1200) "bounded UNC sync timeout returns unverified loudly in $($swTimeout.ElapsedMilliseconds)ms"

} finally {
    $target = [IO.Path]::GetFullPath($fixture)
    if ([IO.Path]::GetDirectoryName($target).TrimEnd('\') -eq $tempRoot.TrimEnd('\') -and [IO.Path]::GetFileName($target) -match '^uaea-sync-fixture-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $target -Recurse -Force
    }
}

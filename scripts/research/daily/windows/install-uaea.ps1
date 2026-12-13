[CmdletBinding()]
param(
    [string]$SourceDirectory = $PSScriptRoot,
    [string]$InstallRoot = (Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'WindowsPowerShell\Modules\UAEA'),
    [Alias('WslDistro')][string]$Distro,
    [ValidateSet('daily','5090d')][string]$LauncherProfile = 'daily',
    [string]$DailyDir,
    [switch]$SkipCommandCheck
)

$ErrorActionPreference = 'Stop'
$SourceDirectory = $SourceDirectory.TrimEnd('\')
$entry = Join-Path $SourceDirectory 'uaea.ps1'
if (!(Test-Path -LiteralPath $entry -PathType Leaf)) { throw "找不到 $entry" }
if ($SourceDirectory -match '^\\\\(?:wsl\.localhost|wsl\$)\\([^\\]+)\\(.+)\\windows$') {
    if (!$Distro) { $Distro = $Matches[1] }
    if (!$DailyDir) { $DailyDir = '/' + $Matches[2].Replace('\', '/') }
}
if ($LauncherProfile -eq '5090d' -and $Distro -and !$DailyDir -and $SourceDirectory -match '^[A-Za-z]:\\') {
    $linuxWindows = & wsl.exe -d $Distro --exec wslpath -a ($SourceDirectory.Replace('\','/'))
    if ($LASTEXITCODE -ne 0 -or $linuxWindows -notmatch '^(/.+)/windows$') { throw 'Cannot locate the WSL checkout' }
    $DailyDir = $Matches[1]
    & wsl.exe -d $Distro --exec test -f "$DailyDir/windows/uaea.ps1"
    if ($LASTEXITCODE -ne 0) { throw 'Windows and WSL checkout paths disagree' }
}
if (!$Distro -or !$DailyDir -or !$DailyDir.StartsWith('/')) {
    throw '请将 -SourceDirectory 指向 WSL 仓库中的 daily\windows 目录，或显式指定 -Distro 与 -DailyDir。'
}
$distroName = $Distro
$linuxDaily = $DailyDir.TrimEnd('/')

function Get-FileSha256Hex([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [IO.File]::ReadAllBytes($Path)
        return ([BitConverter]::ToString($sha.ComputeHash($bytes)) -replace '-', '').ToLowerInvariant()
    } finally { $sha.Dispose() }
}

function Test-PowerShellSyntax([string]$Path) {
    $tokens = $null
    $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors)
    if ($errors -and $errors.Count -gt 0) {
        $first = $errors[0]
        throw ("语法校验失败，已中止安装：{0}（第 {1} 行）：{2}" -f $Path, $first.Extent.StartLineNumber, $first.Message)
    }
}

function Get-GitShortCommit([string]$StartDir) {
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

# Validate source script syntax BEFORE mutating any installed files.
Test-PowerShellSyntax $entry
$repoInstaller = Join-Path $SourceDirectory 'install-uaea.ps1'
if (Test-Path -LiteralPath $repoInstaller -PathType Leaf) {
    Test-PowerShellSyntax $repoInstaller
}

$root = $InstallRoot
$module = Join-Path $root 'UAEA.psm1'
$localUI = Join-Path $root 'launcher.ps1'
$metaPath = Join-Path $root 'install-meta.json'
$shimVersion = 2
$markerPrefix = '# UAEA managed command shim v'
$content = @'
# UAEA managed command shim v2
function uaea {
    [CmdletBinding()]
    param([Parameter(Position=0)][string]$Action='menu',
          [ValidateSet('standard','b1-a','b1-b')][string]$LaunchMode)
    $dist = if ($env:UAEA_LAUNCHER_DISTRO) { $env:UAEA_LAUNCHER_DISTRO } else { '__DISTRO__' }
    $daily = if ($env:UAEA_DAILY_DIR) { $env:UAEA_DAILY_DIR } else { '__DAILY__' }
    $maxReloads = 1
    for ($attempt = 0; $attempt -le $maxReloads; $attempt++) {
        $reloadState = @{Reload=$false}
        & (Join-Path $PSScriptRoot 'launcher.ps1') @PSBoundParameters -Distro $dist -DailyDir $daily -ReloadState $reloadState -LauncherProfile '__PROFILE__'
        if (!$reloadState.Reload) { break }
    }
}
Export-ModuleMember -Function uaea
'@
$content = $content.Replace('__PROFILE__', $LauncherProfile).Replace('__DISTRO__', $distroName.Replace("'", "''")).Replace('__DAILY__', $linuxDaily.Replace("'", "''"))

$defaultRoot = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'WindowsPowerShell\Modules\UAEA'
if (!$SkipCommandCheck -and $root.TrimEnd('\') -ieq $defaultRoot.TrimEnd('\')) {
    $existing = Get-Command uaea -ErrorAction SilentlyContinue
    if ($existing -and (!$existing.Module -or $existing.Module.Path -ine $module)) {
        throw "命令名 uaea 已被 $($existing.Source) 占用。"
    }
}
if ((Test-Path -LiteralPath $root) -and (!(Test-Path -LiteralPath $module) -or !([IO.File]::ReadAllText($module)).StartsWith($markerPrefix))) {
    throw "已存在其他模块，保留原文件：$root"
}

function Publish-File([string]$Path, [byte[]]$Bytes) {
    $temp = Join-Path $root ([Guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllBytes($temp, $Bytes)
        if ([IO.File]::Exists($Path)) {
            if ((Get-FileSha256Hex $Path) -cne (Get-FileSha256Hex $temp)) {
                $backup = $temp + '.prev'
                [IO.File]::Replace($temp, $Path, $backup)
                [IO.File]::Delete($backup)
            }
        } else {
            [IO.File]::Move($temp, $Path)
        }
    } finally {
        if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
    }
}

$uaeaBytes = [IO.File]::ReadAllBytes($entry)
$uaeaSha = Get-FileSha256Hex $entry
$installerSha = if (Test-Path -LiteralPath $repoInstaller -PathType Leaf) { Get-FileSha256Hex $repoInstaller } else { $null }
$gitCommit = Get-GitShortCommit $SourceDirectory
$displayVersion = if ($gitCommit) { $gitCommit } else { 'sha-' + $uaeaSha.Substring(0, 7) }
$metaObj = [ordered]@{
    schema           = 'uaea.launcher-install.v1'
    source_dir       = $SourceDirectory
    launcher_profile = $LauncherProfile
    git_commit       = $gitCommit
    display_version  = $displayVersion
    uaea_sha256      = $uaeaSha
    installer_sha256 = $installerSha
    shim_version     = $shimVersion
    installed_utc    = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
}
$metaJson = ($metaObj | ConvertTo-Json -Depth 4) + [Environment]::NewLine

[void][IO.Directory]::CreateDirectory($root)
Publish-File $localUI $uaeaBytes
$utfBom = [Text.UTF8Encoding]::new($true)
Publish-File $module ($utfBom.GetPreamble() + $utfBom.GetBytes($content))
$utfNoBom = [Text.UTF8Encoding]::new($false)
Publish-File $metaPath ($utfNoBom.GetBytes($metaJson))
Write-Output ("已安装当前用户命令 uaea：{0}（版本 {1}，SHA-256 {2}）" -f $module, $displayVersion, $uaeaSha.Substring(0, 12))

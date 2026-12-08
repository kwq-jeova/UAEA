[CmdletBinding()]
param([string]$SourceDirectory = $PSScriptRoot)

$ErrorActionPreference = 'Stop'
$entry = Join-Path $SourceDirectory 'uaea.ps1'
if (!(Test-Path -LiteralPath $entry -PathType Leaf)) { throw "找不到 $entry" }
if ($SourceDirectory.TrimEnd('\') -notmatch '^\\\\(?:wsl\.localhost|wsl\$)\\([^\\]+)\\(.+)\\windows$') {
    throw '请将 -SourceDirectory 指向 WSL 仓库中的 daily\windows 目录。'
}
$distroName = $Matches[1]
$linuxDaily = '/' + $Matches[2].Replace('\', '/')
$root = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'WindowsPowerShell\Modules\UAEA'
$module = Join-Path $root 'UAEA.psm1'
$localUI = Join-Path $root 'launcher.ps1'
$marker = '# UAEA managed command shim v1'
$content = @'
# UAEA managed command shim v1
function uaea {
    [CmdletBinding()]
    param([Parameter(Position=0)][string]$Action='menu',
          [ValidateSet('standard','b1-a','b1-b')][string]$LaunchMode)
    $dist = if ($env:UAEA_LAUNCHER_DISTRO) { $env:UAEA_LAUNCHER_DISTRO } else { '__DISTRO__' }
    $daily = if ($env:UAEA_DAILY_DIR) { $env:UAEA_DAILY_DIR } else { '__DAILY__' }
    & (Join-Path $PSScriptRoot 'launcher.ps1') @PSBoundParameters -Distro $dist -DailyDir $daily
}
Export-ModuleMember -Function uaea
'@
$content = $content.Replace('__DISTRO__', $distroName.Replace("'", "''")).Replace('__DAILY__', $linuxDaily.Replace("'", "''"))
$existing = Get-Command uaea -ErrorAction SilentlyContinue
if ($existing -and (!$existing.Module -or $existing.Module.Path -ne $module)) { throw "命令名 uaea 已被 $($existing.Source) 占用。" }
if ((Test-Path -LiteralPath $root) -and (!(Test-Path -LiteralPath $module) -or !([IO.File]::ReadAllText($module)).StartsWith($marker))) {
    throw "已存在其他模块，保留原文件：$root"
}
function Publish-File([string]$Path, [byte[]]$Bytes) {
    $temp = Join-Path $root ([Guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllBytes($temp, $Bytes)
        if ([IO.File]::Exists($Path)) {
            if ((Get-FileHash -LiteralPath $Path).Hash -ne (Get-FileHash -LiteralPath $temp).Hash) {
                $backup = $temp + '.prev'
                [IO.File]::Replace($temp, $Path, $backup)
                [IO.File]::Delete($backup)
            }
        } else { [IO.File]::Move($temp, $Path) }
    } finally { if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) } }
}
[void][IO.Directory]::CreateDirectory($root)
Publish-File $localUI ([IO.File]::ReadAllBytes($entry))
$utf = [Text.UTF8Encoding]::new($true)
Publish-File $module ($utf.GetPreamble() + $utf.GetBytes($content))
Write-Output "已安装当前用户命令 uaea：$module"

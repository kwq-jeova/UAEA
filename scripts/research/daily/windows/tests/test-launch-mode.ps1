# CPU only. Both entry points execute in real WSL against temporary probe files.
param([string]$Launcher = (Join-Path (Split-Path $PSScriptRoot -Parent) 'uaea.ps1'),
      [string]$TestDistro = $env:UAEA_LAUNCHER_DISTRO)
$ErrorActionPreference='Stop'
$tempRoot=[IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$dir=Join-Path $tempRoot ('uaea mode fixture '+[guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($dir)
$vars=@('LOCALAPPDATA','WSLENV','UAEA_LAUNCH_BUNDLE','UAEA_B1_MAMBA_SSM_DTYPE','UAEA_B1_RETENTION_INTERVAL')
$prior=@{}
foreach ($v in $vars) { $prior[$v]=[Environment]::GetEnvironmentVariable($v) }
function Check($ok,[string]$name) { if (!$ok) { throw $name }; Write-Host "PASS $name" }
try {
    $env:LOCALAPPDATA=Join-Path $dir 'Windows settings'
    $distArgs=if ($TestDistro) { @('-d',$TestDistro) }
    $linux=(wsl.exe @distArgs --exec wslpath -u $dir).Trim()
    if ($LASTEXITCODE -or !$linux.StartsWith('/')) { throw 'Temporary WSL path unavailable' }
    $enc=[Text.UTF8Encoding]::new($false)
    $probe=@'
import json, os, sys
print(json.dumps(dict(args=sys.argv[1:], bundle=os.getenv("UAEA_LAUNCH_BUNDLE"),
                     dtype=os.getenv("UAEA_B1_MAMBA_SSM_DTYPE"),
                     interval=os.getenv("UAEA_B1_RETENTION_INTERVAL"))))
'@
    [IO.File]::WriteAllText((Join-Path $dir 'launcher_service.py'),$probe,$enc)
    [IO.File]::WriteAllText((Join-Path $dir 'start_runtime.sh'),'exec python3 -B "$(dirname "$0")/launcher_service.py" "$@"',$enc)
    $env:UAEA_B1_MAMBA_SSM_DTYPE='float32'
    $env:UAEA_B1_RETENTION_INTERVAL='8320'
    $env:UAEA_LAUNCH_BUNDLE='bolt-64k-b1-launch'
    $env:WSLENV='UAEA_LAUNCH_BUNDLE/u:UAEA_B1_MAMBA_SSM_DTYPE/u:UAEA_B1_RETENTION_INTERVAL/u'
    $dirty=wsl.exe @distArgs --exec python3 -B "$linux/launcher_service.py" | ConvertFrom-Json
    Check ($dirty.dtype -eq 'float32' -and $dirty.interval -eq '8320') 'stale overrides really reach the Linux fixture before launcher filtering'
    foreach ($choice in @('standard','b1-a','b1-b')) {
        $params=@{DailyDir=$linux}
        if ($TestDistro) { $params.Distro=$TestDistro }
        elseif ($Launcher -notmatch '^\\\\(?:wsl.localhost|wsl\$)\\') { throw 'Supply -TestDistro for a non-WSL checkout' }
        if ($choice -ne 'standard') { $params.LaunchMode=$choice }
        . $Launcher @params
        $bundle=if ($choice -eq 'standard') { 'bolt-64k-launch' } else { 'bolt-64k-b1-launch' }
        $dtype=switch ($choice) { 'b1-a' { 'bfloat16' }; 'b1-b' { 'float32' } }
        foreach ($op in @('status','start','stop')) {
            $reply=Invoke-UaeaJson 'launcher_service' @($op)
            Check ($reply.args[0] -eq $op -and $reply.bundle -ceq $bundle -and $reply.dtype -ceq $dtype -and $null -eq $reply.interval) "$choice service $op environment"
        }
        $reply=(Invoke-Daily 'test profile' '/fixture/source' 'test-id') | ConvertFrom-Json
        Check (($reply.args -join '|') -ceq 'test profile|--from|/fixture/source|--expected-profile|test-id' -and $reply.bundle -ceq $bundle -and $reply.dtype -ceq $dtype -and $null -eq $reply.interval) "$choice Daily environment and argv"
    }
    # Fresh WinPS process, real launcher entry, fixture service. No live Guard calls.
    function Check-Reopen($expected,[string]$override) {
        $extra=if ($override) { @('-LaunchMode',$override) } else { @() }
        $lines=& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $Launcher -Action status -Distro $Distro -DailyDir $linux @extra
        Check ($LASTEXITCODE -eq 0 -and ($lines -join ' ').Contains($expected)) "new process loads $expected (override=$override)"
    }
    Check-Reopen 'UAEA_LAUNCH_BUNDLE=bolt-64k-launch '
    $script:menuKey='D2'
    function Read-MenuKey { $script:menuKey }
    Select-LaunchMode
    Check ($script:LaunchMode -eq 'b1-a') 'menu switches B to A'
    Check-Reopen 'UAEA_B1_MAMBA_SSM_DTYPE=bfloat16'
    Check-Reopen 'UAEA_B1_MAMBA_SSM_DTYPE=float32' 'b1-b'
    Check-Reopen 'UAEA_B1_MAMBA_SSM_DTYPE=bfloat16'
    $script:menuKey='Escape'
    Select-LaunchMode
    Check ($script:LaunchMode -eq 'b1-a') 'Escape keeps selection'
    $script:menuKey='NumPad3'
    Select-LaunchMode
    Check ($script:LaunchMode -eq 'b1-b') 'menu explicitly selects B'
    Check-Reopen 'UAEA_B1_MAMBA_SSM_DTYPE=float32'
    $script:menuKey='D1'
    Select-LaunchMode
    Check-Reopen 'UAEA_LAUNCH_BUNDLE=bolt-64k-launch '
    $message='incompatible service cache regime: expected 1073741824, got 8589934592'
    $blockedProbe=@'
import json, sys
if sys.argv[1:] != ["status"]:
    raise RuntimeError("unexpected operation")
print(json.dumps({"state": "blocked", "detail": "ready.json mamba_ssm_cache_dtype mismatch: got 'bfloat16', expected 'float32'"}))
'@
    [IO.File]::WriteAllText((Join-Path $dir 'launcher_service.py'),$blockedProbe,$enc)
    $state=Get-OrStartModelService
    $shown=(Write-ModelState $state 6>&1 | Out-String -Width 512)
    Check ($state.state -eq 'blocked' -and $shown.Contains($state.detail) -and $shown.Contains('旧会话原档位')) 'blocked status preserves binding reason and does not start another service'
    $otherProbe=@'
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
dtype = os.getenv("UAEA_B1_MAMBA_SSM_DTYPE")
owner = os.getenv("UAEA_LAUNCH_BUNDLE") == "bolt-64k-b1-launch" and dtype == "bfloat16"
if sys.argv[1:] == ["status"]:
    ready = owner or (dtype == "float32" and (root / "ambiguous").exists())
    print(json.dumps(dict(state="ready" if ready else "blocked", detail="verified" if ready else "wrong bundle",
                          run_id="fixture-run" if ready else None, stop_allowed=ready and not (root / "held").exists())))
else:
    assert owner and sys.argv[1:] == ["stop", "--run-id", "fixture-run"], sys.argv
    with (root / "stop-log").open("a") as log:
        print(dtype, file=log)
    print(json.dumps(dict(state="stopped", run_id="fixture-run")))
'@
    [IO.File]::WriteAllText((Join-Path $dir 'launcher_service.py'),$otherProbe,$enc)
    $state=Get-OrStartModelService
    Check ($state.state -eq 'other_mode' -and $state.running_mode -eq 'b1-a' -and $state.selected_detail -eq 'wrong bundle') 'verified B1 online while standard remains unavailable for Daily'
    function Read-Host($Prompt) {
        if (!$Prompt.Contains('B1 A') -or !$Prompt.Contains('fixture-run')) { throw 'confirmation lost target' }
        return $script:answer
    }
    $script:answer='n'
    Check (!(Request-ModelStop) -and !(Test-Path (Join-Path $dir 'stop-log'))) 'declining sends no stop'
    $script:answer='y'
    [IO.File]::WriteAllText((Join-Path $dir 'held'),'1')
    Check (!(Request-ModelStop) -and !(Test-Path (Join-Path $dir 'stop-log'))) 'verified service without stop authority stays online'
    [IO.File]::Delete((Join-Path $dir 'held'))
    [IO.File]::WriteAllText((Join-Path $dir 'ambiguous'),'1')
    Check ((Get-ModelState).state -eq 'blocked' -and !(Request-ModelStop)) 'ambiguous verified modes cannot dispatch stop'
    [IO.File]::Delete((Join-Path $dir 'ambiguous'))
    Check ((Request-ModelStop) -and (Get-Content -Raw (Join-Path $dir 'stop-log')).Trim() -ceq 'bfloat16' -and $script:LaunchMode -ceq 'standard') 'confirmed stop uses verified run and matching mode once, preserving selection'
    $failureScript='echo ''{0}''; echo attempt >> "$(dirname "$0")/attempts"; exit 7' -f $message
    [IO.File]::WriteAllText((Join-Path $dir 'start_runtime.sh'),$failureScript,$enc)
    $shown=(Invoke-Daily 'old' '' 'id' 6>&1 | Out-String -Width 512)
    Check ($shown.Contains($message) -and $shown.Contains('退出码 7') -and $shown.Contains('旧会话原档位') -and @(Get-Content -LiteralPath (Join-Path $dir 'attempts')).Count -eq 1) 'failed Daily preserves original diagnostic, shows recovery advice, and runs once'
} finally {
    foreach ($v in $vars) { [Environment]::SetEnvironmentVariable($v,$prior[$v]) }
    $target=[IO.Path]::GetFullPath($dir)
    if ([IO.Path]::GetDirectoryName($target).TrimEnd('\') -eq $tempRoot.TrimEnd('\') -and [IO.Path]::GetFileName($target) -match '^uaea mode fixture [0-9a-f]{32}$') {
        Remove-Item -LiteralPath $target -Recurse -Force
    }
}

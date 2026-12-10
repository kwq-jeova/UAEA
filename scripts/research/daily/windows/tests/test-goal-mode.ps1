# CPU only: exercise Invoke-Daily and the real shell parser/exec with an argv probe.
param([string]$Launcher = (Join-Path (Split-Path $PSScriptRoot -Parent) 'uaea.ps1'),
      [string]$TestDistro = $env:UAEA_LAUNCHER_DISTRO)
$ErrorActionPreference='Stop'
$tempRoot=[IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$dir=Join-Path $tempRoot ('uaea goal fixture '+[guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($dir)
$enc=[Text.UTF8Encoding]::new($false)
function Write-Fixture($Name,$Text) { [IO.File]::WriteAllText((Join-Path $dir $Name),$Text,$enc) }
function Check($ok,$description) { if (!$ok) { throw $description }; Write-Host "PASS $description" }
try {
    $distArgs=if ($TestDistro) { @('-d',$TestDistro) }
    $linux=(wsl.exe @distArgs --exec wslpath -u $dir).Trim()
    if ($LASTEXITCODE -or !$linux.StartsWith('/')) { throw 'Temporary WSL path unavailable' }
    $src=Join-Path (Split-Path (Split-Path $Launcher -Parent) -Parent) 'start_runtime.sh'
    Copy-Item -LiteralPath $src -Destination $dir
    [void][IO.Directory]::CreateDirectory((Join-Path $dir 'research'))
    Write-Fixture 'research/check_checkpoint.py' 'def inspect(*args): raise AssertionError("unexpected checkpoint access")'
    Write-Fixture 'study.py' ''
    Write-Fixture 'entry_helpers.py' ''
    Write-Fixture 'daily_paths.py' 'from pathlib import Path; DATA=Path(__file__).parent'
    Write-Fixture 'pilot.py' @'
import json, sys
from pathlib import Path
def auto_guard(): return "fixture"
def owned_guard(guard): assert guard == "fixture"
if __name__ == "__main__":
    root = Path(__file__).parent
    with (root/"calls.jsonl").open("a", encoding="utf-8") as out:
        print(json.dumps(sys.argv[1:]), file=out)
    if (root/"reject").exists():
        print("Host fixture: step1a shadow lock rejected guarded_projection", flush=True)
        sys.exit(7)
'@
    $params=@{DailyDir=$linux; LaunchMode='standard'}
    if ($TestDistro) { $params.Distro=$TestDistro }
    . $Launcher @params
    function Read-MenuKey { $script:nextKey }
    function Last-Args { (Get-Content -LiteralPath (Join-Path $dir 'calls.jsonl') -Tail 1) | ConvertFrom-Json }
    $plain='--profile|step2_s01|--expected-profile|test-id'
    foreach ($case in @(
        @{Key=$null; Args=$plain},
        @{Key='D2'; Args="$plain|--goal-sidecar|--goal-projection-mode|shadow_capture"},
        @{Key='NumPad3'; Args="$plain|--goal-sidecar|--goal-projection-mode|guarded_projection"},
        @{Key='Escape'; Args="$plain|--goal-sidecar|--goal-projection-mode|guarded_projection"},
        @{Key='D1'; Args=$plain}
    )) {
        if ($case.Key) { $script:nextKey=$case.Key; Select-GoalMode }
        Invoke-Daily 'step2_s01' '' 'test-id'
        Check ($LASTEXITCODE -eq 0 -and ((Last-Args) -join '|') -ceq $case.Args) ("pilot argv: "+$case.Args)
    }
    $script:nextKey='D3'; Select-GoalMode
    Write-Fixture 'reject' ''
    $shown=(Invoke-Daily 'step1a_example' '' 'test-id' 6>&1 | Out-String -Width 256)
    Check ($shown.Contains('启动 Daily | 目标会话: step1a_example | Goal: Step 2 ON') -and $shown.Contains('Host fixture: step1a shadow lock rejected guarded_projection') -and $shown.Contains('退出码 7') -and $shown.Contains('step2_s01') -and @(Get-Content (Join-Path $dir 'calls.jsonl')).Count -eq 6) 'Host refusal, pre-launch banner and hint survive, one launch only'
    $result=wsl.exe @distArgs --exec bash "$linux/start_runtime.sh" 'example' --dry-run --goal-sidecar-thinking --goal-projection-mode off
    Check ($LASTEXITCODE -eq 0 -and ((($result -replace '^DRY_RUN_CMD: ','') | ConvertFrom-Json) -join '|').EndsWith('|--profile|example|--goal-projection-mode|off|--goal-sidecar-thinking')) 'shell accepts off and explicit thinking independently'
    $result=wsl.exe @distArgs --exec bash "$linux/start_runtime.sh" 'example' --goal-projection-mode typo
    Check ($LASTEXITCODE -eq 2 -and @(Get-Content (Join-Path $dir 'calls.jsonl')).Count -eq 6) 'invalid mode rejected before pilot execution'
    # Exercise the real menu's common launch gate, including the target name
    # returned by the branch flow. The Guard, catalog and final dispatch are fixtures.
    function Get-MenuModelState { @{state='ready'} }
    function Get-SessionList { @{sessions=@(@{name=$script:selectedName;hidden=$false})} }
    function Read-SessionMenu { $script:menuKeys.Dequeue() }
    function Read-MenuKey { $script:choiceKeys.Dequeue() }
    function Read-NewName { $script:targetName }
    function Confirm-ServiceReady { $script:serviceChecks++; $true }
    function Show-ExitOptions { 'Exit' }
    function Invoke-UaeaJson($Tool,$CommandArgs) {
        if ($Tool -ne 'session_manager') { throw 'unexpected service access' }
        switch ($CommandArgs[0]) {
            'new' { $script:newCalls++; @{profile_identity='new-id'} }
            'resume-plan' { @{mode=$script:plan; profile_identity='resume-id'; source='/fixture/sealed'} }
            default { throw 'unexpected command' }
        }
    }
    function Invoke-Daily($Name,$Source,$Identity) {
        $script:sent += "$Name|$Source|$Identity|$script:goalMode"
    }
    function Check-Gate($Action,$Selected,$Target,$Plan,$Initial,$Key,$Expected,$ExpectedNew=0,$ExpectedReady=1) {
        $script:selectedName=$Selected; $script:targetName=$Target; $script:plan=$Plan
        $script:goalMode=$Initial; $script:sent=@(); $script:newCalls=0; $script:serviceChecks=0
        $script:menuKeys=[Collections.Generic.Queue[string]]::new()
        $script:menuKeys.Enqueue($Action)
        $script:menuKeys.Enqueue('Escape')
        $script:choiceKeys=[Collections.Generic.Queue[string]]::new()
        if ($Key) { $script:choiceKeys.Enqueue($Key) }
        $screen=(Show-Launcher $false 6>&1 | Out-String -Width 256)
        Check ($screen.Contains('未启用 --goal-sidecar') -eq [bool]$Key -and $script:choiceKeys.Count -eq 0 -and ($script:sent -join ';') -ceq $Expected -and $script:newCalls -eq $ExpectedNew -and $script:serviceChecks -eq $ExpectedReady) "entry gate $Action $Selected / $Target $Key -> $Expected (new=$script:newCalls ready=$script:serviceChecks)"
    }
    Check-Gate 'N' 'ordinary' 'step2_s04' '' 'baseline' 'D2' 'step2_s04||new-id|shadow_capture' 1 1
    Check-Gate 'N' 'ordinary' 'step2_cancel' '' 'baseline' 'Escape' '' 0 0
    Check-Gate 'Enter' 'STEP2A_s04' '' 'resume' 'baseline' 'NumPad3' 'STEP2A_s04||resume-id|guarded_projection' 0 1
    Check-Gate 'Enter' 'ordinary' 'step2_branch' 'branch' 'baseline' 'B' 'step2_branch|/fixture/sealed|new-id|baseline' 1 1
    Check-Gate 'Enter' 'ordinary' 'step2_branch_cancel' 'branch' 'baseline' 'Escape' '' 0 0
    Check-Gate 'Enter' 'step2_s04' '' 'resume' 'baseline' 'Escape' '' 0 0
    Check-Gate 'Enter' 'step2_s04' '' 'resume' 'baseline' 'Enter' '' 0 0
    Check-Gate 'Enter' 'daily_step2' '' 'resume' 'baseline' '' 'daily_step2||resume-id|baseline' 0 1
    Check-Gate 'Enter' 'step2_s04' '' 'resume' 'shadow_capture' '' 'step2_s04||resume-id|shadow_capture' 0 1

} finally {
    $target=[IO.Path]::GetFullPath($dir)
    if ([IO.Path]::GetDirectoryName($target).TrimEnd('\') -eq $tempRoot.TrimEnd('\') -and [IO.Path]::GetFileName($target) -match '^uaea goal fixture [0-9a-f]{32}$') {
        Remove-Item -LiteralPath $target -Recurse -Force
    }
}

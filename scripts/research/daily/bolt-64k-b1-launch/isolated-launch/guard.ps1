param([Parameter(Mandatory=$true)][string]$LaunchRoot,[string]$RunName='',[switch]$Check,[switch]$Smoke,[switch]$Experiment)
$ErrorActionPreference='Stop'
$cfg=[IO.File]::ReadAllText((Join-Path $LaunchRoot 'config.json'))|ConvertFrom-Json
if ([string]::IsNullOrWhiteSpace($cfg.gpu_adapter) -or $cfg.gpu_adapter -in '*','?' -or
    [long]$cfg.dedicated_bytes -le 0 -or [long]$cfg.gpu_stop_bytes -le 0 -or
    [long]$cfg.gpu_stop_bytes -ge [long]$cfg.dedicated_bytes) {throw 'Invalid configured GPU identity/capacity/stop'}
$gpuStopName = 'GPU_' + ([long]$cfg.gpu_stop_bytes / 1GB) + 'GIB'
$dedicatedStopName = 'WDDM_DEDICATED_' + ([long]$cfg.gpu_stop_bytes / 1GB) + 'GIB'
if($cfg.default_service_lifecycle -ne 'manual'){throw 'Default manual lifecycle required'}
if(($cfg.experiment_timeout_seconds -isnot [long] -and $cfg.experiment_timeout_seconds -isnot [int]) -or $cfg.experiment_timeout_seconds -lt 1 -or $cfg.experiment_timeout_seconds -gt 86400){throw 'Invalid experiment timeout'}
$Mode=if($Experiment){'experiment'}else{'manual'}
$ServiceSeconds=if($Experiment){[int]$cfg.experiment_timeout_seconds}else{$null}
$Policy=@{telemetry_protocol='single_clock_v1';mode=$Mode;service_timeout_seconds=$ServiceSeconds;smoke_timeout_seconds=120;
 sampler_timeout_seconds=$(if($Experiment){$ServiceSeconds+300}else{$null});
 windows_fallback_seconds=$(if($Experiment){$ServiceSeconds+10}else{$null})}

$name=if([string]::IsNullOrWhiteSpace($RunName)){'manual-'+[DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')+'-'+[guid]::NewGuid().ToString('N').Substring(0,8)}else{$RunName}
if($name -notmatch '^[A-Za-z0-9._-]+$'){throw 'Invalid RunName'}
$Root=[string]$cfg.linux_root
$L=$Root+'/records/'+$name
$WindowsRoot='\\wsl.localhost\'+$cfg.distro
$Out=$WindowsRoot+$L.Replace('/','\')
[void][IO.Directory]::CreateDirectory($Out)
$dxgiSource=Join-Path $LaunchRoot 'readonly-dxgi.cs'
Write-Output "Logs: $L"
Add-Type -TypeDefinition ([IO.File]::ReadAllText($dxgiSource))
$adapters=[ReadOnlyDxgi]::Read()
$nvidia=@($adapters|Where-Object {$_.vendor -eq 4318 -and $_.name -like $cfg.gpu_adapter})
if($nvidia.Count -ne 1){throw 'Ambiguous Windows GPU identity'}
$ad=$nvidia[0]
if([Math]::Abs([double]$ad.dedicated_bytes-[long]$cfg.dedicated_bytes) -gt 32MB){throw 'Windows Dedicated capacity differs from configured dedicated capacity'}
$halves=$ad.luid.Split(':')
$AdapterCounterName='luid_0x'+$halves[0]+'_0x'+$halves[1]+'_phys_0'
$nativeSource=$WindowsRoot+($Root+'/monitor/windows-native-metrics.cs').Replace('/','\')
Add-Type -TypeDefinition ([IO.File]::ReadAllText($nativeSource))
$Counters=[UaeaNativeCounters]::new($AdapterCounterName)
Start-Sleep -Milliseconds 1100
$Log=[IO.StreamWriter]::new((Join-Path $Out 'resource-samples.jsonl'),$false)
$HeartStream=[IO.FileStream]::new((Join-Path $Out 'windows-heartbeats.jsonl'),[IO.FileMode]::Append,[IO.FileAccess]::Write,[IO.FileShare]::ReadWrite)
$Heart=[IO.StreamWriter]::new($HeartStream,[Text.UTF8Encoding]::new($false));$Heart.AutoFlush=$true
$Rows=[Collections.Generic.List[object]]::new();$script:Seq=0;$script:ThermalLockContentionCount=0;$RunId=[guid]::NewGuid().ToString()
function Save($name,$data){[IO.File]::WriteAllText((Join-Path $Out $name),($data|ConvertTo-Json -Depth 10))}
Save 'run-policy.json' $Policy
Write-Output ("Lifecycle: "+$Mode+$(if($Experiment){"; experiment deadline "+$ServiceSeconds+" seconds, including loading"}else{"; no fixed experiment deadline; Ctrl+C stops owned service; all safety guards remain active"}))
Save 'windows-dxgi-initial.json' @{adapters=$adapters;counter_identity=$AdapterCounterName;budget_scope='diagnostic process only; no WSL budget guarantee'}
function Linux($Action,$Case=''){
 $p=[Diagnostics.Process]::new();$p.StartInfo.FileName='wsl.exe'
 if($cfg.controller_linux -ne 'guard_ctl.py'){throw 'Unexpected controller'}
 $prefix=$WindowsRoot+'\'
 if(!$LaunchRoot.StartsWith($prefix,[StringComparison]::OrdinalIgnoreCase)){throw 'Unexpected WSL bundle root'}
 $ctl='/'+$LaunchRoot.Substring($prefix.Length).Replace('\','/')+'/'+$cfg.controller_linux
 foreach($arg in @('-d',$cfg.distro,'--exec','/usr/bin/python3','-B',$ctl,$L,$Action,$Case)){
  if($arg -ne ''){[void]$p.StartInfo.ArgumentList.Add([string]$arg)}
 }
 $p.StartInfo.UseShellExecute=$false;$p.StartInfo.CreateNoWindow=$true;$p.StartInfo.RedirectStandardOutput=$true;$p.StartInfo.RedirectStandardError=$true
 [void]$p.Start();$t=$p.StandardOutput.ReadToEndAsync();$e=$p.StandardError.ReadToEndAsync()
 $deadline=if($Action -eq 'metrics'){2500}else{8000}
 if(-not $p.WaitForExit($deadline)){$p.Kill();throw "Control timeout $Action; workload state unconfirmed"}
 $stdout=$t.GetAwaiter().GetResult();$stderr=$e.GetAwaiter().GetResult()
 if($p.ExitCode -ne 0){throw "Control $Action exit $($p.ExitCode): $stderr"}
 $j=@($stdout -split '[\r\n]+'|Where-Object {$_.StartsWith('{')})[-1]
 return ($j|ConvertFrom-Json)
}
$script:LinuxRunId='';$script:LinuxSeq=-1
$script:LastGoodLinux=$null;$script:CurrentWindowsSensor=$null;$script:PrimarySensorFailure=$null
$script:RequestSeq=0;$script:ConsumedRequestSeq=0;$script:Outstanding=$null
function Mono {return [Diagnostics.Stopwatch]::GetTimestamp()}
function Seconds($a,$b){return ([double]($b-$a))/[Diagnostics.Stopwatch]::Frequency}
function RejectLinux($code,$g,$timing,$detail=''){
 $script:PrimarySensorFailure=[ordered]@{
  code=$code;detail=$detail;active=$Active
  windows_utc=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0
  windows_monotonic=(Mono);windows_frequency=[Diagnostics.Stopwatch]::Frequency
  expected_run=$script:LinuxRunId;last_accepted_seq=$script:LinuxSeq
  outstanding=$script:Outstanding;last_consumed_request=$script:ConsumedRequestSeq
  rejected_sample=$g;last_accepted_sample=$script:LastGoodLinux
  current_windows_sample=$script:CurrentWindowsSensor;read_timing=$timing
  action='FAIL_CLOSED';resource_thresholds_changed=$false
 }
 [IO.File]::AppendAllText((Join-Path $Out 'telemetry-rejections.jsonl'),
  ($script:PrimarySensorFailure|ConvertTo-Json -Depth 14 -Compress)+[Environment]::NewLine)
 throw $code
}
function NewChallenge($t0){
 if($null -ne $script:Outstanding -and -not $script:Outstanding.consumed){
  RejectLinux 'UNCONSUMED_CHALLENGE' $null @{}
 }
 $script:RequestSeq++
 $nonce=$RunId+':'+$script:RequestSeq+':'+[guid]::NewGuid().ToString('N')
 $q=[ordered]@{protocol='single_clock_v1';guard_run_id=$RunId;sampler_run_id=$script:LinuxRunId
  request_seq=$script:RequestSeq;nonce=$nonce;windows_t0_ticks=$t0
  windows_frequency=[Diagnostics.Stopwatch]::Frequency
  windows_issue_utc=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0}
 $script:Outstanding=@{request=$q;consumed=$false}
 $path=Join-Path $Out 'sample-request.json';$tmp=$path+'.tmp'
 [IO.File]::WriteAllText($tmp,($q|ConvertTo-Json -Compress))
 [IO.File]::Move($tmp,$path,$true)
 [IO.File]::AppendAllText((Join-Path $Out 'challenge-events.jsonl'),
  (@{event='issued';request=$q}|ConvertTo-Json -Depth 6 -Compress)+[Environment]::NewLine)
 return $q
}
function ReadLinuxMetrics($q){
 $g=$null;$timing=[ordered]@{request_seq=$q.request_seq;nonce=$q.nonce}
 if($null -eq $script:Outstanding -or $script:Outstanding.consumed -or $q.request_seq -le $script:ConsumedRequestSeq){
  RejectLinux 'CHALLENGE_ALREADY_CONSUMED' $g $timing
 }
 if($q.nonce -ne $script:Outstanding.request.nonce -or $q.guard_run_id -ne $RunId){
  RejectLinux 'CHALLENGE_IDENTITY' $g $timing
 }
 $ignored=0
 while($true){
  $now=Mono;$age=Seconds $q.windows_t0_ticks $now
  $timing.causal_upper_bound_seconds=$age
  if($age -lt 0){RejectLinux 'WINDOWS_MONOTONIC_REVERSED' $g $timing}
  if($age -gt 3){RejectLinux 'CAUSAL_SAMPLE_TIMEOUT' $g $timing}
  $path=Join-Path $Out 'linux-metrics.json'
  if(-not [IO.File]::Exists($path)){Start-Sleep -Milliseconds 20;continue}
  $read=[Diagnostics.Stopwatch]::StartNew()
  try{$g=[IO.File]::ReadAllText($path)|ConvertFrom-Json}catch{
   $timing.read_seconds=$read.Elapsed.TotalSeconds
   RejectLinux 'LINUX_SAMPLE_UNREADABLE' $g $timing $_.Exception.Message
  }
  $timing.read_seconds=$read.Elapsed.TotalSeconds
  if($g.run_id -ne $script:LinuxRunId){RejectLinux 'LINUX_RUN_MISMATCH' $g $timing}
  if($g.valid -isnot [bool] -or -not $g.valid){RejectLinux 'LINUX_SAMPLE_INVALID' $g $timing $g.error_detail}
  if($g.protocol -ne 'single_clock_v1' -or $g.guard_run_id -ne $RunId){RejectLinux 'LINUX_GUARD_RUN_MISMATCH' $g $timing}
  if($g.seq -isnot [long] -and $g.seq -isnot [int]){RejectLinux 'LINUX_SEQUENCE_INVALID' $g $timing}
  if($g.seq -lt $script:LinuxSeq){RejectLinux 'LINUX_SEQUENCE_REVERSED' $g $timing}
  if(($g.request_seq -isnot [long] -and $g.request_seq -isnot [int]) -or $g.request_seq -lt 1){RejectLinux 'LINUX_REQUEST_SEQUENCE_INVALID' $g $timing}
  if($g.request_seq -lt $q.request_seq -and $g.seq -le $script:LinuxSeq){
   # An old response may still be present while the ONE new request is pending.
   # It is never accepted or resampled; the original 3s deadline is not refreshed.
   $ignored++;Start-Sleep -Milliseconds 20;continue
  }
  if($g.request_seq -ne $q.request_seq -or $g.nonce -ne $q.nonce){RejectLinux 'LINUX_ACK_MISMATCH' $g $timing}
  if($g.seq -le $script:LinuxSeq){RejectLinux 'LINUX_RESPONSE_REPLAY' $g $timing}
  foreach($key in @('utc','sample_seconds','wsl_available','wsl_total','swap_used','gpu_total','gpu_used','gpu_free','gpu_temp_c','hw_thermal_slowdown','sw_thermal_slowdown','thermal_valid')){
   $v=$g.$key
   if($null -eq $v -or $v -is [bool] -or -not ($v -is [valuetype]) -or [double]::IsNaN([double]$v) -or [double]::IsInfinity([double]$v) -or [double]$v -lt 0){RejectLinux 'LINUX_VALUE_INVALID' $g $timing $key}
  }
  $tl=$g.gpu_t_limit_c
  if($null -eq $tl -or $tl -is [bool] -or -not ($tl -is [valuetype]) -or [double]::IsNaN([double]$tl) -or [double]::IsInfinity([double]$tl)){RejectLinux 'LINUX_VALUE_INVALID' $g $timing 'gpu_t_limit_c'}
  if([int]$g.thermal_valid -ne 1){RejectLinux 'THERMAL_TELEMETRY_INVALID' $g $timing 'thermal_valid'}
  if($g.sample_seconds -gt 2){RejectLinux 'LINUX_SAMPLE_DELAY' $g $timing}
  $t1=Mono;$upper=Seconds $q.windows_t0_ticks $t1
  $timing.windows_received_ticks=$t1;$timing.causal_upper_bound_seconds=$upper
  $timing.cross_utc_difference_seconds=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0-[double]$g.utc
  if($upper -lt 0){RejectLinux 'WINDOWS_MONOTONIC_REVERSED' $g $timing}
  if($upper -gt 3){RejectLinux 'CAUSAL_SAMPLE_TIMEOUT' $g $timing}
  $script:ConsumedRequestSeq=$q.request_seq;$script:LinuxSeq=$g.seq
  $script:Outstanding.consumed=$true;$script:LastGoodLinux=$g
  [IO.File]::AppendAllText((Join-Path $Out 'challenge-events.jsonl'),
   (@{event='ack_validated';request_seq=$q.request_seq;nonce=$q.nonce;sampler_seq=$g.seq
     sampler_run=$g.run_id;guard_run=$RunId;timing=$timing;prior_frames_not_consumed=$ignored}|ConvertTo-Json -Depth 6 -Compress)+[Environment]::NewLine)
  return $g
 }
}
function Sensor($case){
 $watch=[Diagnostics.Stopwatch]::StartNew();$t0=Mono
 $m=[UaeaNativeMemory]::Read()
 $gp=$Counters.Read()
 $vm=@(Get-Process -Name 'vmmem*' -ErrorAction SilentlyContinue|ForEach-Object {@{Name=$_.Name;IDProcess=$_.Id;WorkingSet=$_.WorkingSet64;PrivateBytes=$_.PrivateMemorySize64;WorkingSetPrivate=$null}})
 $script:Seq++
 $d=[ordered]@{run_id=$RunId;seq=$script:Seq;measurement_seconds=$watch.Elapsed.TotalSeconds;source='windows_native';valid=$true;utc=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0;commit_limit=[double]$m.CommitLimit;commit_used=[double]$m.CommittedBytes;physical_available=[double]$m.AvailableMBytes*1MB;pages_input_per_sec=[double]$gp.PagesInputPersec;pages_output_per_sec=[double]$gp.PagesOutputPersec;page_reads_per_sec=[double]$gp.PageReadsPersec;page_writes_per_sec=[double]$gp.PageWritesPersec;cache_bytes=[double]$gp.CacheBytes;modified_bytes=[double]$gp.ModifiedPageListBytes;gpu_shared_usage=[double]$gp.SharedUsage;gpu_dedicated_usage=[double]$gp.DedicatedUsage;gpu_total_committed=[double]$gp.TotalCommitted;gpu_counter_identity=$AdapterCounterName;vmmem=$vm}
 foreach($key in @('commit_limit','commit_used','physical_available','gpu_shared_usage','gpu_dedicated_usage')){if([double]::IsNaN($d[$key]) -or [double]::IsInfinity($d[$key]) -or $d[$key] -lt 0){throw "Invalid metric $key"}}
 if($d.commit_limit -le 0 -or $d.commit_used -gt $d.commit_limit){throw 'Invalid Commit counters'}
 $script:CurrentWindowsSensor=$d
 $q=NewChallenge $t0
 $g=ReadLinuxMetrics $q
 if($watch.Elapsed.TotalSeconds -gt 3){RejectLinux 'SENSOR_PUBLICATION_DELAY' $g @{causal_upper_bound_seconds=$watch.Elapsed.TotalSeconds}}
 $d.measurement_seconds=$watch.Elapsed.TotalSeconds
 $Heart.WriteLine(($d|ConvertTo-Json -Depth 5 -Compress));$Heart.Flush()
 $watch.Stop()
 $x=[pscustomobject]@{case=$case;utc=$d.utc;windows=$d;wsl_gpu=$g;sample_seconds=$watch.Elapsed.TotalSeconds;challenge_seq=$q.request_seq;nonce=$q.nonce;causal_upper_bound_seconds=(Seconds $t0 (Mono))}
 return $x
}
function WriteSampleLog($x,[string]$StopReason=''){
 if($null -ne $script:LastThermalStatus -and $script:LastThermalStatusSeq -eq $x.windows.seq){
  $x | Add-Member -NotePropertyName 'thermal' -NotePropertyValue $script:LastThermalStatus -Force
 }else{
  $x | Add-Member -NotePropertyName 'thermal' -NotePropertyValue $null -Force
  $omitReason=if($x.case -eq 'postflight'){'postflight_no_thermal_eval'}elseif(-not [string]::IsNullOrEmpty($StopReason)){"preempted_by_hard_stop:$StopReason"}else{'thermal_not_evaluated'}
  $x | Add-Member -NotePropertyName 'thermal_omitted_reason' -NotePropertyValue $omitReason -Force
 }
 $Log.WriteLine(($x|ConvertTo-Json -Depth 8 -Compress));$Log.Flush()
}
$script:ThermalStartTicks=$null
$script:LastValidThermalTicks=$null
$script:Tl12SinceTicks=$null
$script:Tl10SinceTicks=$null
$script:MaxTl12SpanS=0.0
$script:MaxTl10SpanS=0.0
$script:Tl5SinceTicks=$null
$script:MaxTl5SpanS=0.0
$script:Core85SinceTicks=$null
$script:MaxCore85SpanS=0.0
$script:PeakTempC=$null
$script:MinTLimitC=$null
$script:ThermalWarnEpisodes=[Collections.Generic.List[object]]::new()
$script:ActiveThermalWarn=$null
$script:ThermalWarnSeq=0
$script:WarnTl12Samples=0
$script:WarnTl5Samples=0
$script:WarnTl0Samples=0
$script:WarnCore85Samples=0
$script:WarnCore88Samples=0
$script:WarnSwSamples=0
$script:Tl0Segs=[Collections.Generic.List[object]]::new()
$script:Core88Segs=[Collections.Generic.List[object]]::new()
$script:SwSegs=[Collections.Generic.List[object]]::new()
$script:MaxTl0Rolling60S=0.0
$script:MaxCore88Rolling60S=0.0
$script:MaxSwRolling60S=0.0
$script:LastThermalStatus=$null
$script:LastThermalStatusSeq=-1
function SaveAtomic($name,$data){
 $p=Join-Path $Out $name;$tmp=$p+'.'+[guid]::NewGuid().ToString('N')+'.tmp'
 $json=($data|ConvertTo-Json -Depth 10)
 $atomicMove={param($src,$dst)
  if($PSVersionTable.PSVersion.Major -ge 7){[IO.File]::Move($src,$dst,$true)}
  else{Move-Item -LiteralPath $src -Destination $dst -Force}
 }
 if($name -ne 'thermal-status.json'){
  [IO.File]::WriteAllText($tmp,$json)
  & $atomicMove $tmp $p
  return
 }
 $lockPath=Join-Path $Out 'thermal-ready.lock'
 $myToken=[guid]::NewGuid().ToString('N')
 $ownerJson=([ordered]@{token=$myToken;host='windows';pid=[int]$PID;created_utc=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0}|ConvertTo-Json -Compress)
 $ownerBytes=[Text.Encoding]::UTF8.GetBytes($ownerJson)
 $lockStream=$null;$acquired=$false
 $lockWatch=[Diagnostics.Stopwatch]::StartNew()
 while(-not $acquired -and $lockWatch.ElapsedMilliseconds -lt 250){
  try{
   $lockStream=[IO.File]::Open($lockPath,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
   $lockStream.Write($ownerBytes,0,$ownerBytes.Length)
   $lockStream.Dispose();$lockStream=$null
   $acquired=$true
  }catch [IO.IOException]{
   if($null -ne $lockStream){try{$lockStream.Dispose()}catch{};$lockStream=$null}
   # Live-PID protection: NEVER reap a lock purely by age or across hosts; only reap a provably dead Windows PID.
   try{
    if([IO.File]::Exists($lockPath)){
     $rawLock=[IO.File]::ReadAllText($lockPath)
     if(-not [string]::IsNullOrWhiteSpace($rawLock)){
      $holder=$rawLock|ConvertFrom-Json
      if($holder.host -eq 'windows' -and $null -ne $holder.pid -and -not [string]::IsNullOrWhiteSpace([string]$holder.token)){
       $hPid=[int]$holder.pid
       if($hPid -gt 0 -and $null -eq (Get-Process -Id $hPid -ErrorAction SilentlyContinue)){
        $recheck=([IO.File]::ReadAllText($lockPath)|ConvertFrom-Json)
        if($recheck.token -eq $holder.token){[IO.File]::Delete($lockPath)}
       }
      }
     }
    }
   }catch{}
   Start-Sleep -Milliseconds 10
  }
 }
 if(-not $acquired){
  # Bounded 250ms contention timeout:
  # 1) FIRST claim the shared one-shot atomic decision file (CreateNew) with reject_contention
  #    so it is impossible for both Guard contention rejection and service ready.json publish to succeed.
  $decisionPath=Join-Path $Out 'ready-decision.json'
  $decStream=$null
  try{
   $decStream=[IO.File]::Open($decisionPath,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
   $decObj=[ordered]@{
    schema='uaea.n1x.ready_decision.v1'
    decision='reject_contention'
    host='windows'
    run_id=$data.run_id
    seq=$data.seq
    hw_thermal_slowdown=$data.hw_thermal_slowdown
    sw_thermal_slowdown=$data.sw_thermal_slowdown
    warn_sw_samples=$data.warn_sw_samples
    max_sw_rolling60_s=$data.max_sw_rolling60_s
    contended_at_utc=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0
   }
   $decBytes=[Text.Encoding]::UTF8.GetBytes(($decObj|ConvertTo-Json -Compress))
   $decStream.Write($decBytes,0,$decBytes.Length)
   $decStream.Flush()
  }catch [IO.IOException]{
   # Already decided (service already linearly won allow_ready or prior contention recorded reject_contention).
  }finally{
   if($null -ne $decStream){try{$decStream.Dispose()}catch{}}
  }
  # 2) SECOND preserve full contending frame atomically; NEVER overwrite thermal-status.json locklessly.
  $script:ThermalLockContentionCount=([int]$script:ThermalLockContentionCount)+1
  $cPath=Join-Path $Out 'thermal-status.contended.json'
  $cTmp=$cPath+'.'+[guid]::NewGuid().ToString('N')+'.tmp'
  $contended=[ordered]@{
   schema='uaea.n1x.guard_thermal_contended.v1'
   contention_count=$script:ThermalLockContentionCount
   contended_at_utc=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0
   run_id=$data.run_id
   seq=$data.seq
   hw_thermal_slowdown=$data.hw_thermal_slowdown
   sw_thermal_slowdown=$data.sw_thermal_slowdown
   warn_sw_samples=$data.warn_sw_samples
   max_sw_rolling60_s=$data.max_sw_rolling60_s
   stop_reason=$data.stop_reason
   frame=$data
  }
  [IO.File]::WriteAllText($cTmp,($contended|ConvertTo-Json -Depth 10))
  & $atomicMove $cTmp $cPath
  try{
   [IO.File]::AppendAllText((Join-Path $Out 'thermal-status.contended.jsonl'),
    ($contended|ConvertTo-Json -Depth 10 -Compress)+[Environment]::NewLine)
  }catch{}
  return
 }
 try{
  [IO.File]::WriteAllText($tmp,$json)
  & $atomicMove $tmp $p
 }finally{
  if($null -ne $lockStream){try{$lockStream.Dispose()}catch{}}
  if($acquired){
   # Token-checked release ONLY: never unlink a successor's lock.
   try{
    if([IO.File]::Exists($lockPath)){
     $cur=([IO.File]::ReadAllText($lockPath)|ConvertFrom-Json)
     if($cur.token -eq $myToken){[IO.File]::Delete($lockPath)}
    }
   }catch{}
  }
 }
}
function ResetThermalWatchdogWindow {
 $now=Mono
 $script:ThermalStartTicks=$now
 $script:LastValidThermalTicks=$now
 $script:Tl12SinceTicks=$null
 $script:Tl10SinceTicks=$null
 $script:Tl5SinceTicks=$null
 $script:Core85SinceTicks=$null
 $script:ActiveThermalWarn=$null
 $script:Tl0Segs=[Collections.Generic.List[object]]::new()
 $script:Core88Segs=[Collections.Generic.List[object]]::new()
 $script:SwSegs=[Collections.Generic.List[object]]::new()
}
function EvaluateThermal($x,[bool]$UpdateState=$true){
 $now=Mono
 $prevValid=$script:LastValidThermalTicks
 $ref=if($null -ne $prevValid){$prevValid}elseif($null -eq $script:LastThermalStatus){$script:ThermalStartTicks}else{$null}
 $gap=if($null -ne $ref){Seconds $ref $now}else{0.0}
 $g=$x.wsl_gpu
 $tv=($null -ne $g -and [int]$g.thermal_valid -eq 1)
 $tc=if($tv){[double]$g.gpu_temp_c}else{$null}
 $tl=if($tv){[double]$g.gpu_t_limit_c}else{$null}
 $hw=if($tv){[int]$g.hw_thermal_slowdown}else{0}
 $sw=if($tv){[int]$g.sw_thermal_slowdown}else{0}
 # Class I Instant Hard Stops (0s; always take precedence over warnings & rolling backstop).
 $stopReason=$null
 if($gap -gt 3.0){$stopReason='THERMAL_TELEMETRY_STALL_GT_3S'}
 elseif(-not $tv){$stopReason='THERMAL_TELEMETRY_INVALID'}
 elseif($hw -ne 0){$stopReason='HW_THERMAL_SLOWDOWN'}
 # On telemetry stall (>3.0s) or invalid frame, immediately clear rolling-60s buffers, active spans, and
 # previous valid anchor so offline or continued evaluation can NEVER stitch across an invalid/gap frame.
 if($UpdateState -and ($gap -gt 3.0 -or -not $tv)){
  $script:Tl0Segs=[Collections.Generic.List[object]]::new()
  $script:Core88Segs=[Collections.Generic.List[object]]::new()
  $script:SwSegs=[Collections.Generic.List[object]]::new()
  $script:Tl12SinceTicks=$null
  $script:Tl10SinceTicks=$null
  $script:Tl5SinceTicks=$null
  $script:Core85SinceTicks=$null
  $script:ActiveThermalWarn=$null
  $script:LastValidThermalTicks=$null
  $prevValid=$null
 }
 $freq=[double][Diagnostics.Stopwatch]::Frequency
 [long]$win60Ticks=[long]([Math]::Round(60.0*$freq))
 [long]$stop30Ticks=[long]([Math]::Round(30.0*$freq))
 $winStart=$now-$win60Ticks
 $updateRolling={
  param([Collections.Generic.List[object]]$segs,[bool]$active,[bool]$canAppend)
  if($active -and $canAppend -and $null -ne $prevValid -and $now -gt $prevValid){
   $segs.Add([pscustomobject]@{s=[long]$prevValid;e=[long]$now})
  }
  [long]$sum=0
  for($idx=$segs.Count-1; $idx -ge 0; $idx--){
   $seg=$segs[$idx]
   if($seg.e -le $winStart){
    $segs.RemoveAt($idx)
    continue
   }
   $cs=if($seg.s -lt $winStart){$winStart}else{$seg.s}
   if($seg.e -gt $cs){$sum+=($seg.e-$cs)}
  }
  return $sum
 }
 if($UpdateState -and $tv){
  $canStitch=($gap -le 3.0)
  if($canStitch){$script:LastValidThermalTicks=$now}
  if($null -eq $script:PeakTempC -or $tc -gt $script:PeakTempC){$script:PeakTempC=$tc}
  if($null -eq $script:MinTLimitC -or $tl -lt $script:MinTLimitC){$script:MinTLimitC=$tl}
  $warnCodes=[Collections.Generic.List[string]]::new()
  # v4 Warn-First: zero positive-margin kill timers; preserve full 1 Hz spans & monotonic warning counters.
  $wTl12=($tl -le 12.0)
  if($wTl12){
   $script:WarnTl12Samples++
   $warnCodes.Add('GPU_T_LIMIT_LE_12C_WARNING')
   if($null -eq $script:Tl12SinceTicks){
    $script:Tl12SinceTicks=$now
    $script:ActiveThermalWarn=[ordered]@{started_utc=$x.utc;ended_utc=$x.utc;duration_s=0.0;min_t_limit_c=$tl;max_temp_c=$tc;recovered=$false}
    $script:ThermalWarnEpisodes.Add($script:ActiveThermalWarn)
   }
   $span12=Seconds $script:Tl12SinceTicks $now
   if($span12 -gt $script:MaxTl12SpanS){$script:MaxTl12SpanS=$span12}
   if($null -ne $script:ActiveThermalWarn){
    $script:ActiveThermalWarn.ended_utc=$x.utc
    $script:ActiveThermalWarn.duration_s=[Math]::Round($span12,3)
    if($tl -lt $script:ActiveThermalWarn.min_t_limit_c){$script:ActiveThermalWarn.min_t_limit_c=$tl}
    if($tc -gt $script:ActiveThermalWarn.max_temp_c){$script:ActiveThermalWarn.max_temp_c=$tc}
   }
  }else{
   if($null -ne $script:ActiveThermalWarn){
    $script:ActiveThermalWarn.ended_utc=$x.utc
    $script:ActiveThermalWarn.recovered=$true
    $script:ActiveThermalWarn.recovered_t_limit_c=$tl
    $script:ActiveThermalWarn=$null
   }
   $script:Tl12SinceTicks=$null
  }
  if($tl -le 10.0){
   if($null -eq $script:Tl10SinceTicks){$script:Tl10SinceTicks=$now}
   $span10=Seconds $script:Tl10SinceTicks $now
   if($span10 -gt $script:MaxTl10SpanS){$script:MaxTl10SpanS=$span10}
  }else{
   $script:Tl10SinceTicks=$null
  }
  $wTl5=($tl -le 5.0)
  if($wTl5){
   $script:WarnTl5Samples++
   $warnCodes.Add('GPU_T_LIMIT_LE_5C_WARNING')
   if($null -eq $script:Tl5SinceTicks){$script:Tl5SinceTicks=$now}
   $span5=Seconds $script:Tl5SinceTicks $now
   if($span5 -gt $script:MaxTl5SpanS){$script:MaxTl5SpanS=$span5}
  }else{
   $script:Tl5SinceTicks=$null
  }
  $wTl0=($tl -le 0.0)
  if($wTl0){
   $script:WarnTl0Samples++
   $warnCodes.Add('GPU_T_LIMIT_LE_0C_WARNING')
  }
  $wCore85=($tc -ge 85.0)
  $core85Warn=$null
  if($wCore85){
   $script:WarnCore85Samples++
   $core85Warn='GPU_CORE_TEMP_GE_85C_TRANSIENT'
   $warnCodes.Add($core85Warn)
   if($null -eq $script:Core85SinceTicks){$script:Core85SinceTicks=$now}
   $spanCore85=Seconds $script:Core85SinceTicks $now
   if($spanCore85 -gt $script:MaxCore85SpanS){$script:MaxCore85SpanS=$spanCore85}
  }else{
   $script:Core85SinceTicks=$null
  }
  $wCore88=($tc -ge 88.0)
  if($wCore88){
   $script:WarnCore88Samples++
   $warnCodes.Add('GPU_CORE_TEMP_GE_88C_WARNING')
  }
  $wSw=($sw -ne 0)
  if($wSw){
   $script:WarnSwSamples++
   $warnCodes.Add('SW_THERMAL_SLOWDOWN_WARN')
  }
  if($warnCodes.Count -gt 0){$script:ThermalWarnSeq++}
  # Exact trailing 60.0s monotonic rolling-window accumulation backstop (never stitches across gap > 3.0s / invalid).
  [long]$tl0RollTicks=& $updateRolling $script:Tl0Segs $wTl0 $canStitch
  [long]$core88RollTicks=& $updateRolling $script:Core88Segs $wCore88 $canStitch
  [long]$swRollTicks=& $updateRolling $script:SwSegs $wSw $canStitch
  $tl0RollS=([double]$tl0RollTicks)/$freq
  $core88RollS=([double]$core88RollTicks)/$freq
  $swRollS=([double]$swRollTicks)/$freq
  if($tl0RollS -gt $script:MaxTl0Rolling60S){$script:MaxTl0Rolling60S=$tl0RollS}
  if($core88RollS -gt $script:MaxCore88Rolling60S){$script:MaxCore88Rolling60S=$core88RollS}
  if($swRollS -gt $script:MaxSwRolling60S){$script:MaxSwRolling60S=$swRollS}
  if($null -eq $stopReason -and $tl0RollTicks -ge $stop30Ticks){$stopReason='GPU_T_LIMIT_LE_0C_ROLLING60_30S'}
  elseif($null -eq $stopReason -and $core88RollTicks -ge $stop30Ticks){$stopReason='GPU_CORE_TEMP_GE_88C_ROLLING60_30S'}
  elseif($null -eq $stopReason -and $swRollTicks -ge $stop30Ticks){$stopReason='SW_THERMAL_SLOWDOWN_ROLLING60_30S'}
  $recOk=($tl -gt 12.0 -and $tc -lt 80.0 -and $hw -eq 0 -and $sw -eq 0 -and $null -eq $stopReason)
  $status=[ordered]@{
   schema='uaea.n1x.guard_thermal_status.v1'
   run_id=$RunId;seq=$x.windows.seq;case=$x.case;valid=$true;utc=$x.utc
   monotonic_seconds=([Math]::Round((Seconds $script:ThermalStartTicks $now),3))
   sample_gap_s=[Math]::Round($gap,3)
   gpu_temp_c=$tc;gpu_t_limit_c=$tl
   hw_thermal_slowdown=$hw;sw_thermal_slowdown=$sw
   peak_temp_c=$script:PeakTempC;min_t_limit_c=$script:MinTLimitC
   tl12_span_s=$(if($null -ne $script:Tl12SinceTicks){[Math]::Round((Seconds $script:Tl12SinceTicks $now),3)}else{0.0})
   max_tl12_span_s=[Math]::Round($script:MaxTl12SpanS,3)
   tl10_span_s=$(if($null -ne $script:Tl10SinceTicks){[Math]::Round((Seconds $script:Tl10SinceTicks $now),3)}else{0.0})
   max_tl10_span_s=[Math]::Round($script:MaxTl10SpanS,3)
   tl5_span_s=$(if($null -ne $script:Tl5SinceTicks){[Math]::Round((Seconds $script:Tl5SinceTicks $now),3)}else{0.0})
   max_tl5_span_s=[Math]::Round($script:MaxTl5SpanS,3)
   tl5_warning_active=($null -ne $script:Tl5SinceTicks)
   core85_span_s=$(if($null -ne $script:Core85SinceTicks){[Math]::Round((Seconds $script:Core85SinceTicks $now),3)}else{0.0})
   max_core85_span_s=[Math]::Round($script:MaxCore85SpanS,3)
   core85_warning_active=($null -ne $script:Core85SinceTicks)
   core85_warning_code=$core85Warn
   tl0_rolling60_s=[Math]::Round($tl0RollS,3)
   max_tl0_rolling60_s=[Math]::Round($script:MaxTl0Rolling60S,3)
   tl0_warning_active=$wTl0
   core88_rolling60_s=[Math]::Round($core88RollS,3)
   max_core88_rolling60_s=[Math]::Round($script:MaxCore88Rolling60S,3)
   core88_warning_active=$wCore88
   sw_rolling60_s=[Math]::Round($swRollS,3)
   max_sw_rolling60_s=[Math]::Round($script:MaxSwRolling60S,3)
   sw_warning_active=$wSw
   thermal_warn_seq=$script:ThermalWarnSeq
   warn_tl12_samples=$script:WarnTl12Samples
   warn_tl5_samples=$script:WarnTl5Samples
   warn_tl0_samples=$script:WarnTl0Samples
   warn_core85_samples=$script:WarnCore85Samples
   warn_core88_samples=$script:WarnCore88Samples
   warn_sw_samples=$script:WarnSwSamples
   warning_codes=[string[]]@($warnCodes)
   thermal_policy='warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5'
   warning_active=($warnCodes.Count -gt 0)
   warning_episodes_count=$script:ThermalWarnEpisodes.Count
   recovery_ok=$recOk;stop_reason=$stopReason
  }
  $script:LastThermalStatus=$status
  $script:LastThermalStatusSeq=$x.windows.seq
  SaveAtomic 'thermal-status.json' $status
 }elseif($UpdateState -and -not $tv){
  [long]$tl0RollTicks=& $updateRolling $script:Tl0Segs $false $false
  [long]$core88RollTicks=& $updateRolling $script:Core88Segs $false $false
  [long]$swRollTicks=& $updateRolling $script:SwSegs $false $false
  $status=[ordered]@{
   schema='uaea.n1x.guard_thermal_status.v1'
   run_id=$RunId;seq=$x.windows.seq;case=$x.case;valid=$false;utc=$x.utc
   monotonic_seconds=([Math]::Round((Seconds $script:ThermalStartTicks $now),3))
   sample_gap_s=[Math]::Round($gap,3)
   gpu_temp_c=$null;gpu_t_limit_c=$null
   hw_thermal_slowdown=0;sw_thermal_slowdown=0
   peak_temp_c=$script:PeakTempC;min_t_limit_c=$script:MinTLimitC
   tl12_span_s=$(if($null -ne $script:Tl12SinceTicks){[Math]::Round((Seconds $script:Tl12SinceTicks $now),3)}else{0.0})
   max_tl12_span_s=[Math]::Round($script:MaxTl12SpanS,3)
   tl10_span_s=$(if($null -ne $script:Tl10SinceTicks){[Math]::Round((Seconds $script:Tl10SinceTicks $now),3)}else{0.0})
   max_tl10_span_s=[Math]::Round($script:MaxTl10SpanS,3)
   tl5_span_s=$(if($null -ne $script:Tl5SinceTicks){[Math]::Round((Seconds $script:Tl5SinceTicks $now),3)}else{0.0})
   max_tl5_span_s=[Math]::Round($script:MaxTl5SpanS,3)
   tl5_warning_active=($null -ne $script:Tl5SinceTicks)
   core85_span_s=$(if($null -ne $script:Core85SinceTicks){[Math]::Round((Seconds $script:Core85SinceTicks $now),3)}else{0.0})
   max_core85_span_s=[Math]::Round($script:MaxCore85SpanS,3)
   core85_warning_active=($null -ne $script:Core85SinceTicks)
   core85_warning_code=$null
   tl0_rolling60_s=[Math]::Round(([double]$tl0RollTicks)/$freq,3)
   max_tl0_rolling60_s=[Math]::Round($script:MaxTl0Rolling60S,3)
   tl0_warning_active=$false
   core88_rolling60_s=[Math]::Round(([double]$core88RollTicks)/$freq,3)
   max_core88_rolling60_s=[Math]::Round($script:MaxCore88Rolling60S,3)
   core88_warning_active=$false
   sw_rolling60_s=[Math]::Round(([double]$swRollTicks)/$freq,3)
   max_sw_rolling60_s=[Math]::Round($script:MaxSwRolling60S,3)
   sw_warning_active=$false
   thermal_warn_seq=$script:ThermalWarnSeq
   warn_tl12_samples=$script:WarnTl12Samples
   warn_tl5_samples=$script:WarnTl5Samples
   warn_tl0_samples=$script:WarnTl0Samples
   warn_core85_samples=$script:WarnCore85Samples
   warn_core88_samples=$script:WarnCore88Samples
   warn_sw_samples=$script:WarnSwSamples
   warning_codes=[string[]]@()
   thermal_policy='warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5'
   warning_active=$false
   warning_episodes_count=$script:ThermalWarnEpisodes.Count
   recovery_ok=$false;stop_reason=$stopReason
  }
  $script:LastThermalStatus=$status
  $script:LastThermalStatusSeq=$x.windows.seq
  SaveAtomic 'thermal-status.json' $status
 }
 return $stopReason
}
function Reason($x,[bool]$UpdateThermal=$true){
 if($x.sample_seconds -gt 3){return 'SENSOR_DELAY'}
 if($x.wsl_gpu.gpu_total -ne [long]$cfg.dedicated_bytes){return 'GPU_CAPACITY_CHANGED'}
 if($x.wsl_gpu.gpu_used -ge [long]$cfg.gpu_stop_bytes){return $gpuStopName}
 if($x.windows.gpu_dedicated_usage -ge [long]$cfg.gpu_stop_bytes){return $dedicatedStopName}
 if(($x.windows.commit_limit-$x.windows.commit_used) -le [Math]::Max(16GB,.2*$x.windows.commit_limit)){return 'WINDOWS_COMMIT'}
 if($x.windows.physical_available -lt 6GB){return 'WINDOWS_PHYSICAL'}
 if($x.wsl_gpu.wsl_available -lt 4GB){return 'WSL_MEMORY'}
 if($x.wsl_gpu.swap_used -gt 256MB){return 'WSL_SWAP'}
 $th=EvaluateThermal $x $UpdateThermal
 if($th){return $th}
 # Shared counters are fresh mandatory telemetry, not spare capacity to add to Dedicated.
 # Host physical/Commit stops remain independently active for Shared-backed pressure.
 return $null
}
$Active=$null;$MetricsStarted=$false
try{
 $mm=Linux 'metrics_start';$MetricsStarted=$true;$script:LinuxRunId=$mm.run_id
 $script:ThermalStartTicks=Mono;$script:LastValidThermalTicks=$null
 $initial=Sensor 'initial';$why=Reason $initial $true;WriteSampleLog $initial $why;if($why){throw "Preflight unsafe: $why"}
 if($Check){Save 'check.json' @{PASS=$true;model_started=$false;thresholds_unchanged=$true;thermal_redlines_active=$true};Write-Output 'CHECK PASS; no model started';return}
 $cases=if($Smoke){@('guard_smoke_limit','guard_smoke_stale')}else{@('guard_smoke_limit','guard_smoke_stale','service')}
 foreach($case in $cases){
  if($case -eq 'service'){
   foreach($f in @('guard-smoke-limit.json','guard-smoke-stale.json')){if(-not ([IO.File]::ReadAllText((Join-Path $Out $f))|ConvertFrom-Json).PASS){throw "Gate failed: $f"}}
  }
  ResetThermalWatchdogWindow
  $Active=$case;$manifest=Linux 'start' $case;Write-Output "START $case"
  $sw=[Diagnostics.Stopwatch]::StartNew();$reason=$null;$stopped=$null;$readyShown=$false
  $fallback=if($case -eq 'service'){$Policy.windows_fallback_seconds}else{130}
  $lastNotice=-300

  while($true){
   $sample=Sensor $case;$reason=Reason $sample ($case -ne 'guard_smoke_stale');WriteSampleLog $sample $reason
   if($case -eq 'service' -and -not $readyShown -and [IO.File]::Exists((Join-Path $Out 'service/ready.json'))){
    Write-Output ("[READY] http://127.0.0.1:$($cfg.port) $($cfg.model); lifecycle="+$Mode+$(if($Experiment){"; finite experiment deadline"}else{"; runs until user stop, failure, or safety guard"}))
    $readyShown=$true
   }
   if($case -eq 'guard_smoke_limit' -and [IO.File]::Exists((Join-Path $Out "$case/phase.json"))){
    $sim=$sample|ConvertTo-Json -Depth 8|ConvertFrom-Json;$sim.wsl_gpu.gpu_used=[long]$cfg.gpu_stop_bytes
    $reason=Reason $sim $false
    if($reason -ne $gpuStopName){throw 'Simulated dedicated stop failed'}
   }
   if($case -eq 'guard_smoke_stale' -and [IO.File]::Exists((Join-Path $Out "$case/phase.json"))){Start-Sleep -Milliseconds 3500}
   if($reason){$stopped=Linux 'stop' $case}
   $statePath=Join-Path $Out "$case/state.json"
   $state=if([IO.File]::Exists($statePath)){[IO.File]::ReadAllText($statePath)|ConvertFrom-Json}else{[pscustomobject]@{done=$false}}
   if($state.done){break}
   if($case -eq 'service' -and ($sw.Elapsed.TotalSeconds-$lastNotice) -ge 300){
    $lastNotice=$sw.Elapsed.TotalSeconds
    Write-Output ("[SERVICE] elapsed="+[int]$sw.Elapsed.TotalSeconds+"s; "+$(if($Experiment){"remaining="+[Math]::Max(0,[int]($ServiceSeconds-$sw.Elapsed.TotalSeconds))+"s"}else{"manual lifecycle; no experiment deadline"}))
   }
   if($null -ne $fallback -and $sw.Elapsed.TotalSeconds -gt $fallback){$reason='WINDOWS_CASE_TIMEOUT';$stopped=Linux 'stop' $case}
   Start-Sleep -Milliseconds 1000
  }
  if($state.remaining.Count -ne 0){throw 'Owned descendants remain'}
  $row=[pscustomobject]@{case=$case;exit_code=$state.exit_code;resource_stop=$reason;supervisor_guard=$state.guard_reason;elapsed_seconds=$sw.Elapsed.TotalSeconds;remaining=$state.remaining}
  $Rows.Add($row);Save 'guard-outcomes.json' @($Rows.ToArray());$Active=$null
  Write-Output "DONE $case exit=$($state.exit_code) guard=$($state.guard_reason) resource=$reason"
  if($case -eq 'guard_smoke_limit'){
   if(-not $stopped -or $stopped.remaining.Count -ne 0){throw 'Threshold termination smoke failed'}
   Save 'guard-smoke-limit.json' @{PASS=$true;simulation=$true;metric='GPU_STOP_BYTES';state=$state;termination=$stopped}
  }elseif($case -eq 'guard_smoke_stale'){
   if($state.guard_reason -ne 'WINDOWS_SENSOR_STALE' -or $state.exit_code -ne -15){throw 'Stale sensor termination failed'}
   Save 'guard-smoke-stale.json' @{PASS=$true;simulation=$true;state=$state}
  }elseif($Experiment -and -not $reason -and $state.guard_reason -eq 'CASE_TIMEOUT' -and $state.exit_code -eq -15){
   Save 'experiment-ended.json' @{reason='experiment_deadline';expected=$true;seconds=$ServiceSeconds;workflow_completed=$false;remaining=$state.remaining}
   Write-Output '[EXPERIMENT END] finite deadline reached; owned model stopped; this is not Workflow completion.'
  }elseif($reason -or $state.guard_reason){throw "Safety stop during $case; reason=$reason supervisor=$($state.guard_reason); no automatic retry"}
   elseif($case -eq 'service' -and $state.exit_code -ne 0){throw "Service exited non-zero during $case; exit_code=$($state.exit_code); no automatic retry"}
 }
 Save 'completed.json' @{completed=$true;scope='controller lifecycle only';workflow_completed=$false;model_started=(-not $Smoke);per_stage_attempt_limit=1;no_automatic_retry=$true}
}catch{Save 'monitor-exception.json' @{message=$_.Exception.Message;active=$Active;primary_sensor_failure=$script:PrimarySensorFailure};throw}
finally{
 if($Active){try{Save 'final-cleanup.json' (Linux 'stop' $Active)}catch{Save 'cleanup-error.json' @{message=$_.Exception.Message}}}
 try{$pf=Sensor 'postflight';WriteSampleLog $pf}catch{Save 'postflight-error.json' @{message=$_.Exception.Message}}
 if($MetricsStarted){try{
  $cleanup=Linux 'metrics_stop';Save 'metrics-cleanup.json' $cleanup
  if($cleanup.remaining.Count -ne 0){Save 'metrics-cleanup-error.json' @{message='Sampler descendants remain'}}
 }catch{Save 'metrics-cleanup-error.json' @{message=$_.Exception.Message}}}
 $Counters.Dispose();$Heart.Dispose();$Log.Dispose()
}
"""One-time startup cleanup of explicitly identified official cooler processes."""
import hashlib,json,os,subprocess,threading
from pathlib import Path
from PySide6.QtCore import QObject,Signal

TARGETS=('BlackSharkEquipmentBox.exe','Brb02Service.exe','Brb03Service.exe')
CLEANUP_TIMEOUT_S = 10
SCRIPT=r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=New-Object System.Text.UTF8Encoding($false)
$names=@('BlackSharkEquipmentBox.exe','Brb02Service.exe','Brb03Service.exe')
$result=@();$remainingTargets=@();$unprocessed=@();$targets=@()
$seen=New-Object 'System.Collections.Generic.HashSet[string]'
$budget=[Diagnostics.Stopwatch]::StartNew()
# Reserve one second for PowerShell startup/result flushing inside the outer 10s timeout.
$workBudgetMs=9000;$budgetExceeded=$false;$limitReached=$false;$remainingVerified=$false;$failure=''
function Assert-CleanupBudget {
 if($budget.ElapsedMilliseconds -ge $workBudgetMs){
  $script:budgetExceeded=$true
  throw [TimeoutException]::new('官方后台清理时间预算已到，剩余项未处理')
 }
}
function Read-CleanupCim($ClassName,$Filter) {
 Assert-CleanupBudget
 $seconds=[Math]::Max(1,[Math]::Floor(($workBudgetMs-$budget.ElapsedMilliseconds)/1000))
 Get-CimInstance -ClassName $ClassName -Filter $Filter -OperationTimeoutSec $seconds
}
function Write-CleanupState($Stage,[bool]$Final=$false) {
 $waiting=@($unprocessed)
 if(-not $Final){foreach($candidate in $targets){
  $key=[string]$candidate.ProcessId+'|'+[string]$candidate.CreationDate
  if(-not $seen.Contains($key)){$waiting+=@{name=$candidate.Name;pid=$candidate.ProcessId;path=$candidate.ExecutablePath}}
 }}
 $bad=@($result|Where-Object {$_.status -in @('failed','still_running','identity_changed','budget_exceeded','stopping','pending')})
 @{stage=$Stage;partial=(-not $Final);targets=@($result);remaining=@($remainingTargets);remaining_verified=$remainingVerified;
   unprocessed=@($waiting);budget_exceeded=$budgetExceeded;limit_reached=$limitReached;
   max_passes=3;max_targets=12;budget_ms=10000;work_budget_ms=$workBudgetMs;elapsed_ms=$budget.ElapsedMilliseconds;error=$failure;
   ok=($Final -and $remainingVerified -and -not $budgetExceeded -and -not $limitReached -and -not $failure -and $remainingTargets.Count -eq 0 -and $bad.Count -eq 0)} |
  ConvertTo-Json -Depth 6 -Compress
}
Write-CleanupState 'enumerating'
try {
 for($pass=0;$pass -lt 3;$pass++) {
  Assert-CleanupBudget
  $targets=@(Read-CleanupCim 'Win32_Process' "Name='BlackSharkEquipmentBox.exe' OR Name='Brb02Service.exe' OR Name='Brb03Service.exe'")
  foreach($target in ($targets|Sort-Object @{Expression={if($_.Name -ieq 'BlackSharkEquipmentBox.exe'){0}else{1}}})) {
   $identity=[string]$target.ProcessId+'|'+[string]$target.CreationDate
   if($seen.Contains($identity)){continue}
   Assert-CleanupBudget
   if($seen.Count -ge 12){$limitReached=$true;break}
   $null=$seen.Add($identity)
   $record=@{name=$target.Name;pid=$target.ProcessId;status='pending';error='';pass=$pass;path=$target.ExecutablePath;parent_pid=$target.ParentProcessId}
   $result+=$record
   Write-CleanupState 'revalidating'
   try {
    $fresh=Read-CleanupCim 'Win32_Process' ('ProcessId='+$target.ProcessId)
    if(-not $fresh){$record.status='already_exited'}
    elseif($fresh.Name -notin $names -or $fresh.CreationDate -ne $target.CreationDate){$record.status='identity_changed'}
    else {
     $services=@(Read-CleanupCim 'Win32_Service' ('ProcessId='+$target.ProcessId))
     Assert-CleanupBudget
     $record.method=if($services.Count -gt 0){'service'}else{'process'}
     $record.services=@($services|ForEach-Object {$_.Name})
     $record.status='stopping'
     Write-CleanupState 'stopping'
     if($services.Count -gt 0){foreach($service in $services){Assert-CleanupBudget;Stop-Service -Name $service.Name -ErrorAction Stop}}
     else {Stop-Process -Id $target.ProcessId -Force -ErrorAction Stop}
     $exitWait=[Diagnostics.Stopwatch]::StartNew()
     do {
      Assert-CleanupBudget
      $remaining=Read-CleanupCim 'Win32_Process' ('ProcessId='+$target.ProcessId)
      if(-not $remaining -or $remaining.CreationDate -ne $target.CreationDate){break}
      $delay=[Math]::Min(100,[Math]::Max(0,$workBudgetMs-$budget.ElapsedMilliseconds))
      if($delay -gt 0){Start-Sleep -Milliseconds $delay}
     } while($exitWait.ElapsedMilliseconds -lt 2000)
     $record.wait_ms=$exitWait.ElapsedMilliseconds
     $record.status=if($remaining -and $remaining.CreationDate -eq $target.CreationDate){'still_running'}else{'closed'}
    }
   } catch [TimeoutException] {$budgetExceeded=$true;$record.status='budget_exceeded';$record.error=$_.Exception.Message}
     catch {$record.status='failed';$record.error=$_.Exception.Message}
   Write-CleanupState 'target_finished'
   if($budgetExceeded){break}
  }
  if($budgetExceeded -or $limitReached){break}
  if($pass -lt 2){Assert-CleanupBudget;Start-Sleep -Milliseconds ([Math]::Min(250,[Math]::Max(0,$workBudgetMs-$budget.ElapsedMilliseconds)))}
 }
 if(-not $budgetExceeded){
  Write-CleanupState 'final_verification'
  $targets=@(Read-CleanupCim 'Win32_Process' "Name='BlackSharkEquipmentBox.exe' OR Name='Brb02Service.exe' OR Name='Brb03Service.exe'")
  foreach($candidate in $targets){
   $live=Read-CleanupCim 'Win32_Process' ('ProcessId='+$candidate.ProcessId)
   if($live -and $live.Name -in $names -and $live.CreationDate -eq $candidate.CreationDate){$remainingTargets+=@{name=$live.Name;pid=$live.ProcessId;path=$live.ExecutablePath}}
  }
  $remainingVerified=$true
 }
} catch [TimeoutException] {$budgetExceeded=$true;$failure=$_.Exception.Message}
  catch {$failure=$_.Exception.Message}
foreach($target in $targets){
 $identity=[string]$target.ProcessId+'|'+[string]$target.CreationDate
 if(-not $seen.Contains($identity)){$unprocessed+=@{name=$target.Name;pid=$target.ProcessId;path=$target.ExecutablePath}}
}
if($budgetExceeded -and -not $failure){$failure='官方后台清理时间预算已到；未处理或未确认项见审计记录'}
$stage=if($budgetExceeded){'budget_exceeded'}elseif($failure){'failed'}else{'complete'}
Write-CleanupState $stage $true
"""


def _last_cleanup_state(output):
    if isinstance(output,bytes):output=output.decode('utf-8-sig','replace')
    states=[]
    for line in (output or '').splitlines():
        try:value=json.loads(line.lstrip('\ufeff'))
        except (ValueError,TypeError):continue
        if isinstance(value,dict) and isinstance(value.get('targets'),list):states.append(value)
    if not states:raise ValueError('官方后台清理未返回可核对的审计记录')
    return states[-1]


def close_official(runner=None):
    if runner is not None:return runner(SCRIPT)
    exe=Path(os.environ.get('SystemRoot',r'C:\Windows'))/'System32/WindowsPowerShell/v1.0/powershell.exe'
    metadata={'script_sha256':hashlib.sha256(SCRIPT.encode('utf-8')).hexdigest(),'launch_mode':'readable_powershell_command'}
    try:
        command=[str(exe),'-NoProfile','-NonInteractive','-WindowStyle','Hidden','-Command',SCRIPT]
        result=subprocess.run(command,capture_output=True,timeout=CLEANUP_TIMEOUT_S,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        data=_last_cleanup_state(result.stdout)
        if result.returncode:data.update(ok=False,exitcode=result.returncode)
    except subprocess.TimeoutExpired as error:
        try:data=_last_cleanup_state(error.stdout)
        except ValueError:data={'targets':[]}
        data.update(ok=False,status='budget_exceeded',stage='budget_exceeded',budget_exceeded=True,
                    partial=True,remaining_verified=False,budget_ms=10000,
                    error='官方后台清理超过10秒，已停止等待；保留截至超时前的结果，仍在进行的原生操作状态未确认')
    except Exception as error:data={'ok':False,'targets':[],'error':str(error),'status':'unconfirmed'}
    return {**data,**metadata}

class OfficialStartupGuard(QObject):
    ready=Signal(dict)
    def __init__(self,worker,config,parent,cleanup=None):
        super().__init__(parent);self.worker=worker;self.config=config;self.cleanup=cleanup or close_official;self.ready.connect(self._done)
    def start(self):
        if not getattr(self.config,'close_official_on_start',True):self._done({'ok':True,'skipped':True});return
        def work():
            try:result=self.cleanup()
            except Exception as error:result={'ok':False,'error':str(error),'targets':[]}
            try:self.ready.emit(result)
            except RuntimeError:pass
        threading.Thread(target=work,name='OfficialStartupCleanup',daemon=True).start()
    def _done(self,result):
        self.worker.official_cleanup_report=result
        from .logbuf import LOGBUF
        if not result.get('skipped'):
            for r in result.get('targets',[]):LOGBUF.write(f'[官方后台] {r.get("name")}：{r.get("status")} {r.get("error","")}')
            if not result.get('ok'):LOGBUF.write('[官方后台] 未完全关闭：'+str(result.get('error','请查看详细结果')))
        if getattr(self.worker,'_stop',False) is not True:self.worker.start()

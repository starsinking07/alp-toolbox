"""Independent, bounded stop helper for this recorder's unique ETW session.

The helper does no collection. It is armed before the native start and can stop
only the validated AlpProtocol UUID, even if the GUI exits unexpectedly.
"""
from pathlib import Path
import json
import os
import re
import subprocess
import time

WATCHDOG_SCRIPT = r"""param(
    [Parameter(Mandatory=$true)][ValidatePattern('^AlpProtocol_[0-9a-f]{32}$')][string]$Session,
    [Parameter(Mandatory=$true)][string]$Directory,
    [ValidateRange(10,180)][int]$MaxSeconds=180
)
$ErrorActionPreference = 'Stop'
$Directory = [System.IO.Path]::GetFullPath($Directory)
$readyPath = Join-Path $Directory '.watchdog-ready'
$armedPath = Join-Path $Directory '.watchdog-armed'
$closedPath = Join-Path $Directory '.watchdog-closed'
$statusPath = Join-Path $Directory 'watchdog-status.json'
$utf8 = New-Object System.Text.UTF8Encoding($false)
function Save-State([string]$Status, $Code, [string]$Output) {
    $record = @{status=$Status;session=$Session;at=[DateTime]::UtcNow.ToString('o');returncode=$Code;output=$Output;max_seconds=$MaxSeconds}
    [System.IO.File]::WriteAllText($statusPath, ($record | ConvertTo-Json -Depth 4), $utf8)
}
function Stop-OwnedTrace {
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = Join-Path $env:SystemRoot 'System32\logman.exe'
    $info.Arguments = 'stop ' + $Session + ' -ets'
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $child = New-Object System.Diagnostics.Process
    $child.StartInfo = $info
    try {
        [void]$child.Start()
        $stdout = $child.StandardOutput.ReadToEndAsync()
        $stderr = $child.StandardError.ReadToEndAsync()
        if (-not $child.WaitForExit(20000)) {
            $child.Kill()
            Save-State 'stop_timeout' $null 'Owned logman stop exceeded 20 seconds'
            return
        }
        $output = $stdout.Result + $stderr.Result
        if ($output.Length -gt 12000) {$output=$output.Substring($output.Length-12000)}
        if ($child.ExitCode -eq 0) {Save-State 'stopped' 0 $output}
        else {Save-State 'stop_failed' $child.ExitCode $output}
    } finally {$child.Dispose()}
}
Save-State 'ready' $null ''
[System.IO.File]::WriteAllText($readyPath, $Session, $utf8)
$clock = [System.Diagnostics.Stopwatch]::StartNew()
$armedAt = $null
while ($true) {
    if ([System.IO.File]::Exists($closedPath)) {Save-State 'disarmed' $null '';exit 0}
    if ($null -eq $armedAt -and [System.IO.File]::Exists($armedPath)) {
        $armedAt=$clock.Elapsed.TotalSeconds
        Save-State 'armed' $null ''
    }
    if ($null -ne $armedAt -and ($clock.Elapsed.TotalSeconds-$armedAt) -ge $MaxSeconds) {
        Stop-OwnedTrace
        exit 0
    }
    if ($null -eq $armedAt -and $clock.Elapsed.TotalSeconds -ge 30) {
        Save-State 'not_armed' $null 'No session start requested'
        exit 0
    }
    Start-Sleep -Milliseconds 100
}
"""


class CaptureWatchdog:
    def __init__(self, directory, session, duration):
        if not re.fullmatch(r'AlpProtocol_[0-9a-f]{32}',session):
            raise ValueError('Invalid owned capture session')
        if not 10 <= duration <= 180: raise ValueError('Invalid watchdog duration')
        self.directory = Path(directory).resolve()
        self.session,self.duration = session,duration
        self.process = None
        self.armed = False

    def prepare(self):
        script = self.directory/'capture-watchdog.ps1'
        script.write_text(WATCHDOG_SCRIPT,encoding='utf-8-sig')
        powershell = Path(os.environ.get('SystemRoot',r'C:\Windows'))/'System32/WindowsPowerShell/v1.0/powershell.exe'
        self.process = subprocess.Popen([str(powershell),'-NoProfile','-NonInteractive',
            '-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-File',str(script),
            '-Session',self.session,'-Directory',str(self.directory),'-MaxSeconds',str(self.duration)],
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'CREATE_NEW_PROCESS_GROUP',0))
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            if self.process.poll() is not None:
                raise RuntimeError('独立超时停止程序未能启动，未开始系统录制')
            ready=self.directory/'.watchdog-ready'
            if ready.is_file() and ready.read_text(encoding='utf-8')==self.session:return
            time.sleep(.05)
        self.disarm()
        raise TimeoutError('独立超时停止程序未就绪，未开始系统录制')

    def arm(self):
        if self.process is None or self.process.poll() is not None:
            raise RuntimeError('独立超时停止程序已退出，未开始系统录制')
        (self.directory/'.watchdog-armed').write_text(self.session,encoding='utf-8')
        self.armed=True

    def disarm(self):
        (self.directory/'.watchdog-closed').write_text(self.session,encoding='utf-8')
        if self.process is not None:
            try:self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:pass

    def snapshot(self):
        state={}
        try:state=json.loads((self.directory/'watchdog-status.json').read_text(encoding='utf-8-sig'))
        except (OSError,ValueError):pass
        return {'kind':'independent_powershell','session':self.session,'duration':self.duration,
                'armed':self.armed,'pid':getattr(self.process,'pid',None),'state':state}

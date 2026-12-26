param(
    [string]$InstallDir = $env:ALP_MIGRATE_INSTDIR,
    [string]$RecoveryDir,
    [string]$TaskName = 'AlpToolbox',
    [string]$RunRegPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run',
    [string]$RunValueName = 'Brb02Toolbox'
)

$ErrorActionPreference = 'Stop'

function Rewrite-LegacyCommand {
    param(
        [string]$Command,
        [string[]]$LegacyExePaths,
        [string]$NewExePath
    )
    if (-not $Command) { return $null }
    $trimmed = $Command.Trim()
    foreach ($legacy in $LegacyExePaths) {
        $quotedLegacy = '"' + $legacy + '"'
        if ($trimmed.StartsWith($quotedLegacy, [System.StringComparison]::OrdinalIgnoreCase)) {
            $rest = $trimmed.Substring($quotedLegacy.Length)
            if ($rest.Length -eq 0 -or [char]::IsWhiteSpace($rest[0])) {
                return ('"' + $NewExePath + '"' + $rest)
            }
        }
        if ($trimmed.StartsWith($legacy, [System.StringComparison]::OrdinalIgnoreCase)) {
            $rest = $trimmed.Substring($legacy.Length)
            if ($rest.Length -eq 0 -or [char]::IsWhiteSpace($rest[0])) {
                return ('"' + $NewExePath + '"' + $rest)
            }
        }
    }
    return $null
}

function Read-AlpRun {
    if (Test-Path -LiteralPath $RunRegPath) {
        return (Get-ItemProperty -LiteralPath $RunRegPath).$RunValueName
    }
}

function Write-AlpRun([string]$Command) {
    Set-ItemProperty -LiteralPath $RunRegPath -Name $RunValueName -Value $Command
}

function Read-AlpTask {
    $service = New-Object -ComObject 'Schedule.Service'
    $service.Connect()
    $root = $service.GetFolder('\')
    try {
        return $root.GetTask($TaskName).Xml
    } catch {
        # HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND) alone means no previous task.
        $failure = $_.Exception.GetBaseException()
        if ($failure.HResult -eq -2147024894) { return $null }
        throw
    }
}

function Write-AlpTask([string]$Xml) {
    $file = Join-Path $RecoveryDir 'apply-task.xml'
    [IO.File]::WriteAllText($file, $Xml, [Text.Encoding]::Unicode)
    & "$env:SystemRoot\System32\schtasks.exe" /Create /F /TN $TaskName /XML $file | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Task registration failed ($LASTEXITCODE)" }
}

function Get-AlpCommands([xml]$Xml) {
    foreach ($node in $Xml.SelectNodes('//*[local-name()="Exec"]/*[local-name()="Command"]')) {
        $node.InnerText.Trim().Trim('"')
    }
}

function Confirm-AlpTask([string]$Expected) {
    $actual = Read-AlpTask
    if (-not $actual -or ((Get-AlpCommands $Expected) -join "`n") -ine ((Get-AlpCommands $actual) -join "`n")) {
        throw 'Task command verification failed'
    }
}

if (-not $InstallDir) { exit 0 }
$inst = $InstallDir.Trim().TrimEnd('\', '/')
if (-not $inst) { exit 0 }

$newExe = Join-Path (Join-Path $inst 'app') 'Alp Toolbox.exe'
$legacyPaths = @(
    (Join-Path $inst 'Alp Toolbox.exe'),
    (Join-Path $inst ([string]::Concat('Alp', [char]0x5DE5, [char]0x5177, [char]0x7BB1, '.exe')))
)

$runTouched = $false
$taskTouched = $false
try {
    $oldRun = Read-AlpRun
    $updated = Rewrite-LegacyCommand $oldRun $legacyPaths $newExe
    $oldTask = Read-AlpTask
    $changed = $false
    if ($oldTask) {
        [xml]$doc = $oldTask
        foreach ($node in $doc.SelectNodes('//*[local-name()="Exec"]/*[local-name()="Command"]')) {
            if ($legacyPaths -contains $node.InnerText.Trim().Trim('"')) {
                $node.InnerText = $newExe
                $changed = $true
            }
        }
    }
    if (-not $updated -and -not $changed) { exit 0 }
    if (-not $RecoveryDir) {
        $RecoveryDir = Join-Path $env:TEMP ('alp-recovery-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $RecoveryDir | Out-Null
    }
    if ($updated) {
        [IO.File]::WriteAllText((Join-Path $RecoveryDir 'original-run.txt'), $oldRun)
        $runTouched = $true
        Write-AlpRun $updated
        if ((Read-AlpRun) -cne $updated) { throw 'Run entry verification failed' }
    }
    if ($changed) {
        [IO.File]::WriteAllText((Join-Path $RecoveryDir 'original-task.xml'), $oldTask, [Text.Encoding]::Unicode)
        $taskTouched = $true
        Write-AlpTask $doc.OuterXml
        Confirm-AlpTask $doc.OuterXml
    }
    exit 0
} catch {
    [Console]::Error.WriteLine("Alp autostart migration failed: $_")
    $incomplete = $false
    if ($taskTouched) {
        try {
            if ((Read-AlpTask) -cne $oldTask) { Write-AlpTask $oldTask }
            Confirm-AlpTask $oldTask
        } catch {
            [Console]::Error.WriteLine("Task recovery failed: $_")
            $incomplete = $true
        }
    }
    if ($runTouched) {
        try {
            if ((Read-AlpRun) -cne $oldRun) { Write-AlpRun $oldRun }
            if ((Read-AlpRun) -cne $oldRun) { throw 'Run recovery verification failed' }
        } catch {
            [Console]::Error.WriteLine("Run recovery failed: $_")
            $incomplete = $true
        }
    }
    if ($incomplete) {
        [Console]::Error.WriteLine("Recover original settings from $RecoveryDir")
        exit 36
    }
    exit 1
}

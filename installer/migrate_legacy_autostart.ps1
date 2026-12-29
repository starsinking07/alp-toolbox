param(
    [string]$InstallDir = $env:ALP_MIGRATE_INSTDIR,
    [string]$RecoveryDir,
    [string]$TaskName = 'AlpToolbox',
    [string]$RunRegPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run',
    [string]$RunValueName = 'Brb02Toolbox'
)

$ErrorActionPreference = 'Stop'

function Test-AlpAutostartArgs([string]$RawArgs) {
    $clean = if ($null -eq $RawArgs) { '' } else { $RawArgs.Trim(" `t`r`n") }
    if ($clean.Length -eq 0) { return $true }
    foreach ($flag in @('--tray', '--minimized', '--tray-only')) {
        if ([string]::Equals($clean, $flag, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

# Ownership requires literal paths. Dependency checks still expand and normalize them.
function Test-AlpUntrustedPathSyntax([string]$Path) {
    return ($Path -match '%[^%\\/]+%' -or $Path -match '(?:^|[\\/])\.\.(?:[\\/]|\z)')
}

function Rewrite-LegacyCommand {
    param(
        [object]$Command,
        [string[]]$LegacyExePaths,
        [string]$NewExePath
    )
    if ($null -eq $Command) { return $null }
    if ($Command -is [System.Collections.IDictionary]) {
        $kind = [string]$Command['Kind']
        if (-not [string]::Equals($kind, 'String', [System.StringComparison]::OrdinalIgnoreCase) -and
            -not [string]::Equals($kind, 'ExpandString', [System.StringComparison]::OrdinalIgnoreCase)) {
            return $null
        }
        $Command = $Command['Value']
    } elseif ($Command.PSObject.Properties['Kind'] -and $Command.PSObject.Properties['Value']) {
        $kind = [string]$Command.Kind
        if (-not [string]::Equals($kind, 'String', [System.StringComparison]::OrdinalIgnoreCase) -and
            -not [string]::Equals($kind, 'ExpandString', [System.StringComparison]::OrdinalIgnoreCase)) {
            return $null
        }
        $Command = $Command.Value
    }
    if (-not ($Command -is [string]) -or -not $Command) { return $null }
    # Validate the entire list before an earlier entry can match.
    foreach ($path in (@($Command, $NewExePath) + $LegacyExePaths)) {
        if (Test-AlpUntrustedPathSyntax $path) { return $null }
    }
    $trimmed = $Command.Trim(" `t`r`n")
    foreach ($legacy in $LegacyExePaths) {
        $quotedLegacy = '"' + $legacy + '"'
        if ($trimmed.StartsWith($quotedLegacy, [System.StringComparison]::OrdinalIgnoreCase)) {
            $rest = $trimmed.Substring($quotedLegacy.Length)
            if (($rest.Length -eq 0 -or $rest[0] -eq ' ' -or $rest[0] -eq "`t") -and (Test-AlpAutostartArgs $rest)) {
                return ('"' + $NewExePath + '"' + $rest)
            }
        }
        if ($trimmed.StartsWith($legacy, [System.StringComparison]::OrdinalIgnoreCase)) {
            $rest = $trimmed.Substring($legacy.Length)
            if (($rest.Length -eq 0 -or $rest[0] -eq ' ' -or $rest[0] -eq "`t") -and (Test-AlpAutostartArgs $rest)) {
                return ('"' + $NewExePath + '"' + $rest)
            }
        }
    }
    return $null
}

function Read-AlpRun {
    try {
        if (-not (Test-Path -LiteralPath $RunRegPath -ErrorAction Stop)) { return $null }
        $item = Get-Item -LiteralPath $RunRegPath -ErrorAction Stop
    } catch [System.Management.Automation.ItemNotFoundException] {
        return $null
    }
    try {
        $names = @($item.GetValueNames())
        $found = $false
        foreach ($name in $names) {
            if ([string]::Equals([string]$name, $RunValueName, [System.StringComparison]::OrdinalIgnoreCase)) {
                $found = $true
                break
            }
        }
        if (-not $found) { return $null }
        $kind = $item.GetValueKind($RunValueName)
        $val = $item.GetValue($RunValueName, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        return [pscustomobject]@{
            Kind  = $kind.ToString()
            Value = $val
        }
    } finally {
        if ($item -is [System.IDisposable]) { $item.Dispose() }
    }
}

function Write-AlpRun([string]$Command, [string]$Kind = 'String') {
    $regType = if ([string]::Equals($Kind, 'ExpandString', [System.StringComparison]::OrdinalIgnoreCase)) { 'ExpandString' } else { 'String' }
    Set-ItemProperty -LiteralPath $RunRegPath -Name $RunValueName -Value $Command -Type $regType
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

function Get-AlpCurrentUserSid {
    try {
        $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
        if ($identity -and $identity.User) { return $identity.User.Value }
    } catch {}
    return $null
}

function Unwrap-AlpXmlCommand([string]$Raw) {
    if (-not $Raw) { return '' }
    $t = $Raw.Trim(" `t`r`n")
    if ($t.Length -ge 2 -and $t.StartsWith('"') -and $t.EndsWith('"')) {
        $t = $t.Substring(1, $t.Length - 2)
    }
    if ($t.Contains('"')) { return '' }
    return $t
}

function Get-AlpCommands([xml]$Xml) {
    foreach ($node in $Xml.SelectNodes('//*[local-name()="Exec"]/*[local-name()="Command"]')) {
        Unwrap-AlpXmlCommand $node.InnerText
    }
}

function Get-AlpTaskActionsSummary([xml]$Xml) {
    $rows = @()
    foreach ($node in @($Xml.SelectNodes('//*[local-name()="Actions"]/*'))) {
        if ($node.LocalName -eq 'Exec') {
            $cmdNode = $node.SelectSingleNode('*[local-name()="Command"]')
            $argNode = $node.SelectSingleNode('*[local-name()="Arguments"]')
            $cwdNode = $node.SelectSingleNode('*[local-name()="WorkingDirectory"]')
            $rows += [ordered]@{
                tag = 'Exec'
                command = if ($cmdNode) { (Unwrap-AlpXmlCommand $cmdNode.InnerText).ToLowerInvariant() } else { '' }
                arguments = if ($argNode) { $argNode.InnerText } else { '' }
                workingDirectory = if ($cwdNode) { (Unwrap-AlpXmlCommand $cwdNode.InnerText).ToLowerInvariant() } else { '' }
            }
        } else {
            $rows += [ordered]@{
                tag = $node.LocalName
                xml = $node.OuterXml
            }
        }
    }
    return (ConvertTo-Json -InputObject @($rows) -Compress -Depth 6)
}

function Normalize-AlpEnabled([string]$Raw) {
    $value = $Raw.Trim(" `t`r`n").ToLowerInvariant()
    if ($value.Equals('1') -or $value.Equals('true')) { return 'true' }
    if ($value.Equals('0') -or $value.Equals('false')) { return 'false' }
    return $Raw
}

function Get-AlpTaskSettingsSummary([xml]$Xml) {
    $map = [ordered]@{}
    foreach ($name in @('Enabled', 'DisallowStartIfOnBatteries', 'StopIfGoingOnBatteries', 'ExecutionTimeLimit', 'Priority')) {
        $node = $Xml.SelectSingleNode('//*[local-name()="Settings"]/*[local-name()="' + $name + '"]')
        $map[$name] = if ($name -eq 'Enabled') {
            if ($node) { Normalize-AlpEnabled $node.InnerText } else { 'true' }
        } elseif ($node) {
            $node.InnerText.Trim(" `t`r`n").ToLowerInvariant()
        } else { $null }
    }
    return (ConvertTo-Json -InputObject $map -Compress -Depth 4)
}

function Get-AlpLogonTriggerLimitsSummary([xml]$Xml) {
    $rows = @()
    foreach ($trigger in @($Xml.SelectNodes('//*[local-name()="Triggers"]/*'))) {
        $en = $trigger.SelectSingleNode('*[local-name()="Enabled"]')
        $uid = $trigger.SelectSingleNode('*[local-name()="UserId"]')
        $lim = $trigger.SelectSingleNode('*[local-name()="ExecutionTimeLimit"]')
        $rows += [ordered]@{
            tag = $trigger.LocalName
            enabled = if ($en) { Normalize-AlpEnabled $en.InnerText } else { $null }
            userId = if ($uid) { $uid.InnerText.Trim(" `t`r`n").ToLowerInvariant() } else { $null }
            limit = if ($lim) { $lim.InnerText.Trim(" `t`r`n").ToLowerInvariant() } else { $null }
        }
    }
    return (ConvertTo-Json -InputObject @($rows) -Compress -Depth 5)
}

function Test-AlpTaskScopeOwned([xml]$Doc, [string]$CurrentSid) {
    if (-not $CurrentSid) { return $false }
    $expectedSid = $CurrentSid.Trim(" `t`r`n")
    if (-not $expectedSid) { return $false }

    foreach ($principal in @($Doc.SelectNodes('//*[local-name()="Principals"]/*[local-name()="Principal"]'))) {
        $groupNode = $principal.SelectSingleNode('*[local-name()="GroupId"]')
        if ($groupNode -and $groupNode.InnerText.Trim(" `t`r`n")) { return $false }
        $ltNode = $principal.SelectSingleNode('*[local-name()="LogonType"]')
        if ($ltNode) {
            $lt = $ltNode.InnerText.Trim(" `t`r`n")
            if ($lt -and
                -not [string]::Equals($lt, 'InteractiveToken', [System.StringComparison]::OrdinalIgnoreCase) -and
                -not [string]::Equals($lt, 'InteractiveTokenOrPassword', [System.StringComparison]::OrdinalIgnoreCase)) {
                return $false
            }
        }
        $uidNode = $principal.SelectSingleNode('*[local-name()="UserId"]')
        if ($uidNode) {
            $uid = $uidNode.InnerText.Trim(" `t`r`n")
            if ($uid -and -not [string]::Equals($uid, $expectedSid, [System.StringComparison]::OrdinalIgnoreCase)) {
                return $false
            }
        }
    }

    $triggers = @($Doc.SelectNodes('//*[local-name()="Triggers"]/*'))
    if ($triggers.Count -eq 0) { return $false }
    foreach ($trigger in $triggers) {
        if ($trigger.LocalName -ne 'LogonTrigger') { return $false }
        $tuidNode = $trigger.SelectSingleNode('*[local-name()="UserId"]')
        if ($tuidNode) {
            $tuid = $tuidNode.InnerText.Trim(" `t`r`n")
            if ($tuid -and -not [string]::Equals($tuid, $expectedSid, [System.StringComparison]::OrdinalIgnoreCase)) {
                return $false
            }
        }
    }
    return $true
}

function Set-AlpTaskSetting([xml]$Doc, [System.Xml.XmlElement]$Settings, [string]$Name, [string]$Value, [switch]$OnlyIfDefault7) {
    $node = $Settings.SelectSingleNode('*[local-name()="' + $Name + '"]')
    if ($OnlyIfDefault7) {
        if ($node -and $node.InnerText.Trim() -ne '7') { return $false }
    }
    if (-not $node) {
        $ns = $Doc.DocumentElement.NamespaceURI
        $node = if ($ns) { $Doc.CreateElement($Name, $ns) } else { $Doc.CreateElement($Name) }
        $node.InnerText = $Value
        [void]$Settings.AppendChild($node)
        return $true
    }
    if ($node.InnerText.Trim() -ine $Value) {
        $node.InnerText = $Value
        return $true
    }
    return $false
}

function Harden-AlpTaskSettings([xml]$Doc) {
    $settings = $Doc.SelectSingleNode('//*[local-name()="Settings"]')
    $modified = $false
    if (-not $settings) {
        $ns = $Doc.DocumentElement.NamespaceURI
        $settings = if ($ns) { $Doc.CreateElement('Settings', $ns) } else { $Doc.CreateElement('Settings') }
        $actions = $Doc.SelectSingleNode('//*[local-name()="Actions"]')
        if ($actions -and $actions.ParentNode) {
            [void]$actions.ParentNode.InsertBefore($settings, $actions)
        } else {
            [void]$Doc.DocumentElement.AppendChild($settings)
        }
        $modified = $true
    }
    if (Set-AlpTaskSetting $Doc $settings 'DisallowStartIfOnBatteries' 'false') { $modified = $true }
    if (Set-AlpTaskSetting $Doc $settings 'StopIfGoingOnBatteries' 'false') { $modified = $true }
    if (Set-AlpTaskSetting $Doc $settings 'ExecutionTimeLimit' 'PT0S') { $modified = $true }
    if (Set-AlpTaskSetting $Doc $settings 'Priority' '5' -OnlyIfDefault7) { $modified = $true }
    foreach ($trigger in @($Doc.SelectNodes('//*[local-name()="Triggers"]/*[local-name()="LogonTrigger"]'))) {
        $limit = $trigger.SelectSingleNode('*[local-name()="ExecutionTimeLimit"]')
        if ($limit) {
            $txt = $limit.InnerText.Trim()
            if ($txt -and $txt -ine 'PT0S') {
                [void]$trigger.RemoveChild($limit)
                $modified = $true
            }
        }
    }
    return $modified
}

function Test-AlpPathInList([string]$Candidate, [string[]]$Allowed) {
    if (-not $Candidate) { return $false }
    foreach ($item in $Allowed) {
        if ([string]::Equals($Candidate, $item, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Test-AlpOwnedTaskPath([string]$CmdPath, [string[]]$OwnedPaths) {
    foreach ($path in (@($CmdPath) + $OwnedPaths)) {
        if (Test-AlpUntrustedPathSyntax $path) { return $false }
    }
    return (Test-AlpPathInList $CmdPath $OwnedPaths)
}

function Get-AlpTaskPrincipalsSummary([xml]$Xml) {
    $rows = @()
    foreach ($principal in @($Xml.SelectNodes('//*[local-name()="Principals"]/*[local-name()="Principal"]'))) {
        $uid = $principal.SelectSingleNode('*[local-name()="UserId"]')
        $gid = $principal.SelectSingleNode('*[local-name()="GroupId"]')
        $lt = $principal.SelectSingleNode('*[local-name()="LogonType"]')
        $rl = $principal.SelectSingleNode('*[local-name()="RunLevel"]')
        $rows += [ordered]@{
            userId = if ($uid) { $uid.InnerText.Trim(" `t`r`n").ToLowerInvariant() } else { $null }
            groupId = if ($gid) { $gid.InnerText.Trim(" `t`r`n").ToLowerInvariant() } else { $null }
            logonType = if ($lt) { $lt.InnerText.Trim(" `t`r`n").ToLowerInvariant() } else { $null }
            runLevel = if ($rl) { $rl.InnerText.Trim(" `t`r`n").ToLowerInvariant() } else { $null }
        }
    }
    return (ConvertTo-Json -InputObject @($rows) -Compress -Depth 5)
}

function Normalize-AlpLegacyPath([string]$RawPath) {
    if (-not $RawPath) { return '' }
    if ($RawPath.Contains('"')) { return '' }
    $first = $RawPath[0]
    if ($first -eq ' ' -or $first -eq "`t" -or $first -eq "`r" -or $first -eq "`n") { return '' }
    $last = $RawPath[$RawPath.Length - 1]
    if ($last -eq ' ' -or $last -eq "`t" -or $last -eq "`r" -or $last -eq "`n" -or $last -eq '\' -or $last -eq '/') { return '' }
    $candidate = $RawPath
    if ($candidate.StartsWith('\\?\', [System.StringComparison]::Ordinal) -and $candidate.Length -gt 6 -and $candidate[5] -eq ':' -and ($candidate[6] -eq '\' -or $candidate[6] -eq '/')) {
        $candidate = $candidate.Substring(4)
    }
    if (-not ($candidate -match '^[A-Za-z]:[\\/]' -or $candidate.StartsWith('\\'))) {
        return ''
    }
    try {
        $full = [System.IO.Path]::GetFullPath($candidate.Replace('/', '\'))
        if ($full.EndsWith('\') -or $full.EndsWith('/')) { return '' }
        return $full
    } catch {
        return ''
    }
}

function Split-AlpFirstToken([string]$Command) {
    if (-not $Command) { return '' }
    $text = $Command.Trim(" `t`r`n")
    if (-not $text) { return '' }
    $sb = New-Object System.Text.StringBuilder
    $inQuote = $false
    $idx = 0
    $len = $text.Length
    while ($idx -lt $len) {
        $ch = $text[$idx]
        if ($ch -eq '\') {
            $slashes = 0
            while ($idx -lt $len -and $text[$idx] -eq '\') {
                $slashes++
                $idx++
            }
            if ($idx -lt $len -and $text[$idx] -eq '"') {
                if ($slashes -ge 2) { [void]$sb.Append('\', [int][Math]::Floor($slashes / 2)) }
                if (($slashes % 2) -eq 1) {
                    [void]$sb.Append('"')
                } else {
                    $inQuote = -not $inQuote
                }
                $idx++
            } else {
                [void]$sb.Append('\', $slashes)
            }
            continue
        }
        if ($ch -eq '"') {
            if ($inQuote -and ($idx + 1) -lt $len -and $text[$idx + 1] -eq '"') {
                [void]$sb.Append('"')
                $idx += 2
            } else {
                $inQuote = -not $inQuote
                $idx++
            }
            continue
        }
        if (-not $inQuote -and ($ch -eq ' ' -or $ch -eq "`t")) {
            break
        }
        [void]$sb.Append($ch)
        $idx++
    }
    if ($inQuote) { return '' }
    return $sb.ToString()
}

# Expansion is evidence of a dependency only, never of permission to rewrite.
function Get-AlpDependencyCandidates([string]$Raw, [bool]$Expand) {
    $Raw
    if ($Expand -and $Raw.Contains('%')) {
        $expanded = [System.Environment]::ExpandEnvironmentVariables($Raw)
        if (-not [string]::Equals($expanded, $Raw, [System.StringComparison]::Ordinal)) {
            $expanded
        }
        # WOW64 can resolve ProgramFiles differently from the native logon process.
        if ($env:ProgramW6432 -or $env:CommonProgramW6432) {
            $native = [regex]::Replace($Raw, '%(Common)?ProgramFiles%', {
                param($m)
                if ($m.Groups[1].Success) {
                    if ($env:CommonProgramW6432) { return $env:CommonProgramW6432 }
                } elseif ($env:ProgramW6432) {
                    return $env:ProgramW6432
                }
                return $m.Value
            }, [Text.RegularExpressions.RegexOptions]'IgnoreCase, CultureInvariant')
            if (-not $native.Equals($Raw)) {
                $native = [Environment]::ExpandEnvironmentVariables($native)
                if (-not $native.Equals($expanded) -and -not $native.Equals($Raw)) { $native }
            }
        }
    }
}

function Test-AlpRunReferencesLegacy([object]$Entry, [string[]]$LegacyPaths) {
    if ($null -eq $Entry) { return $false }
    $raw = $Entry
    $kind = 'String'
    if ($Entry -is [System.Collections.IDictionary]) {
        $kind = [string]$Entry['Kind']
        if (-not [string]::Equals($kind, 'String', [System.StringComparison]::OrdinalIgnoreCase) -and
            -not [string]::Equals($kind, 'ExpandString', [System.StringComparison]::OrdinalIgnoreCase)) {
            return $false
        }
        $raw = $Entry['Value']
    } elseif ($Entry.PSObject.Properties['Kind'] -and $Entry.PSObject.Properties['Value']) {
        $kind = [string]$Entry.Kind
        if (-not [string]::Equals($kind, 'String', [System.StringComparison]::OrdinalIgnoreCase) -and
            -not [string]::Equals($kind, 'ExpandString', [System.StringComparison]::OrdinalIgnoreCase)) {
            return $false
        }
        $raw = $Entry.Value
    }
    if (-not ($raw -is [string]) -or -not $raw) { return $false }
    $expand = [string]::Equals($kind, 'ExpandString', [System.StringComparison]::OrdinalIgnoreCase)
    $normLegacy = @($LegacyPaths | ForEach-Object { Normalize-AlpLegacyPath $_ } | Where-Object { $_ })
    foreach ($candidate in (Get-AlpDependencyCandidates $raw $expand)) {
        $trimmed = $candidate.Trim(" `t`r`n")
        if (-not $trimmed) { continue }
        $firstToken = Split-AlpFirstToken $trimmed
        if ((Test-AlpPathInList $firstToken $LegacyPaths) -or (Test-AlpPathInList (Normalize-AlpLegacyPath $firstToken) $normLegacy)) {
            return $true
        }
        if ($trimmed.StartsWith('"')) { continue }
        for ($i = 1; $i -le $trimmed.Length; $i++) {
            if ($i -eq $trimmed.Length -or $trimmed[$i] -eq ' ' -or $trimmed[$i] -eq "`t") {
                $prefix = $trimmed.Substring(0, $i)
                if ((Test-AlpPathInList $prefix $LegacyPaths) -or (Test-AlpPathInList (Normalize-AlpLegacyPath $prefix) $normLegacy)) {
                    return $true
                }
            }
        }
    }
    return $false
}

function Test-AlpTaskReferencesLegacy([xml]$Doc, [string[]]$LegacyPaths) {
    $normLegacy = @($LegacyPaths | ForEach-Object { Normalize-AlpLegacyPath $_ } | Where-Object { $_ })
    foreach ($cmdNode in @($Doc.SelectNodes('//*[local-name()="Actions"]/*[local-name()="Exec"]/*[local-name()="Command"]'))) {
        foreach ($candidate in (Get-AlpDependencyCandidates $cmdNode.InnerText $true)) {
            $cmdPath = Unwrap-AlpXmlCommand $candidate
            if (-not $cmdPath) { continue }
            if ((Test-AlpPathInList $cmdPath $LegacyPaths) -or (Test-AlpPathInList (Normalize-AlpLegacyPath $cmdPath) $normLegacy)) {
                return $true
            }
        }
    }
    return $false
}

function Test-AlpRunMatches([object]$Entry, [string]$ExpectedValue, [string]$ExpectedKind) {
    if ($null -eq $Entry) { return $false }
    $val = $Entry
    $kind = 'String'
    if ($Entry -is [System.Collections.IDictionary]) {
        $kind = [string]$Entry['Kind']
        $val = $Entry['Value']
    } elseif ($Entry.PSObject.Properties['Kind'] -and $Entry.PSObject.Properties['Value']) {
        $kind = [string]$Entry.Kind
        $val = $Entry.Value
    }
    if (-not ($val -is [string])) { return $false }
    if (-not [string]::Equals($val, $ExpectedValue, [System.StringComparison]::Ordinal)) { return $false }
    if (-not [string]::Equals($kind, $ExpectedKind, [System.StringComparison]::OrdinalIgnoreCase)) { return $false }
    return $true
}

function Confirm-AlpTask([string]$Expected) {
    $actual = Read-AlpTask
    if (-not $actual -or
        -not [string]::Equals((Get-AlpTaskActionsSummary $Expected), (Get-AlpTaskActionsSummary $actual), [System.StringComparison]::Ordinal) -or
        -not [string]::Equals((Get-AlpTaskSettingsSummary $Expected), (Get-AlpTaskSettingsSummary $actual), [System.StringComparison]::Ordinal) -or
        -not [string]::Equals((Get-AlpLogonTriggerLimitsSummary $Expected), (Get-AlpLogonTriggerLimitsSummary $actual), [System.StringComparison]::Ordinal) -or
        -not [string]::Equals((Get-AlpTaskPrincipalsSummary $Expected), (Get-AlpTaskPrincipalsSummary $actual), [System.StringComparison]::Ordinal)) {
        throw 'Task verification failed'
    }
}

if (-not $InstallDir) { exit 0 }
$inst = $InstallDir.Trim(" `t`r`n").TrimEnd('\', '/')
if (-not $inst) { exit 0 }
$legacyNames = @('Alp Toolbox.exe', [string]::Concat('Alp', [char]0x5DE5, [char]0x5177, [char]0x7BB1, '.exe'))
if (Test-AlpUntrustedPathSyntax $inst) {
    # NSIS will discard the old flat launchers on commit. Keep them usable via rollback.
    if ($RecoveryDir) {
        $backup = Join-Path $RecoveryDir 'legacy'
        foreach ($name in $legacyNames) {
            if (Test-Path -LiteralPath (Join-Path $backup $name) -PathType Leaf) {
                [Console]::Error.WriteLine("Untrusted install path '$inst': rolling back to preserve the legacy launcher '$name' and its startup entries.")
                exit 1
            }
        }
    }
    exit 0
}

$newExe = Join-Path (Join-Path $inst 'app') 'Alp Toolbox.exe'
$legacyPaths = foreach ($name in $legacyNames) { Join-Path $inst $name }
$ownedPaths = @($legacyPaths + $newExe)

$runTouched = $false
$taskTouched = $false
try {
    $oldRunEntry = Read-AlpRun
    $oldRun = if ($null -ne $oldRunEntry -and $oldRunEntry.PSObject.Properties['Value']) { $oldRunEntry.Value } else { $oldRunEntry }
    $oldRunKind = if ($null -ne $oldRunEntry -and $oldRunEntry.PSObject.Properties['Kind']) { [string]$oldRunEntry.Kind } else { 'String' }
    $updated = Rewrite-LegacyCommand $oldRunEntry $legacyPaths $newExe
    if (-not $updated -and (Test-AlpRunReferencesLegacy $oldRunEntry $legacyPaths)) {
        throw "Run entry '$RunValueName' references a legacy Alp executable path that cannot be automatically migrated; aborting to preserve existing startup entry"
    }
    $oldTask = Read-AlpTask
    $changed = $false
    if ($oldTask) {
        [xml]$doc = $oldTask
        $currentSid = Get-AlpCurrentUserSid
        if (Test-AlpTaskScopeOwned $doc $currentSid) {
            $actions = @($doc.SelectNodes('//*[local-name()="Actions"]/*'))
            $ownedCount = 0
            $foreignCount = 0
            $execNodes = @()
            foreach ($action in $actions) {
                if ($action.LocalName -ne 'Exec') {
                    $foreignCount++
                    continue
                }
                $cmdNode = $action.SelectSingleNode('*[local-name()="Command"]')
                $argNode = $action.SelectSingleNode('*[local-name()="Arguments"]')
                $cmdPath = if ($cmdNode) { Unwrap-AlpXmlCommand $cmdNode.InnerText } else { '' }
                $argText = if ($argNode) { $argNode.InnerText } else { '' }
                if ((Test-AlpOwnedTaskPath $cmdPath $ownedPaths) -and (Test-AlpAutostartArgs $argText)) {
                    $ownedCount++
                    $execNodes += $cmdNode
                } else {
                    $foreignCount++
                }
            }
            if ($ownedCount -gt 0 -and $foreignCount -gt 0) {
                throw "Task '$TaskName' contains mixed Alp and non-Alp actions; preserving original task"
            }
            if ($ownedCount -eq 0 -and (Test-AlpTaskReferencesLegacy $doc $legacyPaths)) {
                throw "Task '$TaskName' references a legacy Alp executable path with non-autostart arguments; aborting to preserve existing task"
            }
            if ($ownedCount -gt 0 -and $foreignCount -eq 0) {
                $quotedNewExe = if ($newExe -match '[ \t]') { '"' + $newExe + '"' } else { $newExe }
                foreach ($cmdNode in $execNodes) {
                    $cmdPath = Unwrap-AlpXmlCommand $cmdNode.InnerText
                    if (Test-AlpPathInList $cmdPath $legacyPaths) {
                        $cmdNode.InnerText = $quotedNewExe
                        $changed = $true
                    }
                }
                if (Harden-AlpTaskSettings $doc) {
                    $changed = $true
                }
            }
        } elseif (Test-AlpTaskReferencesLegacy $doc $legacyPaths) {
            throw "Task '$TaskName' references a legacy Alp executable path outside current-user logon ownership; aborting to preserve existing task"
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
        Write-AlpRun $updated $oldRunKind
        if (-not (Test-AlpRunMatches (Read-AlpRun) $updated $oldRunKind)) { throw 'Run entry verification failed' }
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
            if (-not [string]::Equals((Read-AlpTask), $oldTask, [System.StringComparison]::Ordinal)) { Write-AlpTask $oldTask }
            Confirm-AlpTask $oldTask
        } catch {
            [Console]::Error.WriteLine("Task recovery failed: $_")
            $incomplete = $true
        }
    }
    if ($runTouched) {
        try {
            if (-not (Test-AlpRunMatches (Read-AlpRun) $oldRun $oldRunKind)) { Write-AlpRun $oldRun $oldRunKind }
            if (-not (Test-AlpRunMatches (Read-AlpRun) $oldRun $oldRunKind)) { throw 'Run recovery verification failed' }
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

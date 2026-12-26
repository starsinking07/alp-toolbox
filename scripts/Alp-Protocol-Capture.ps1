param([string]$Executable)
$ErrorActionPreference = 'Stop'
try {
    if (-not $Executable) {
        $names = @('Alp Toolbox.exe', 'Alp工具箱.exe')
        $parentDir = Split-Path -Path $PSScriptRoot -Parent
        $locations = @(
            $PSScriptRoot,
            (Join-Path $PSScriptRoot 'app')
        )
        if ($parentDir) {
            $locations += (Join-Path $parentDir 'app')
            $locations += $parentDir
        }
        foreach ($view in @([Microsoft.Win32.RegistryView]::Registry64, [Microsoft.Win32.RegistryView]::Registry32)) {
            $baseKey = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, $view)
            $appKey = $null
            try {
                $appKey = $baseKey.OpenSubKey('Software\Microsoft\Windows\CurrentVersion\Uninstall\Alp Toolbox')
                if ($appKey) {
                    $installLocation = [string]$appKey.GetValue('InstallLocation')
                    if ($installLocation) {
                        $locations += (Join-Path $installLocation 'app')
                        $locations += $installLocation
                    }
                }
            } finally {
                if ($appKey) { $appKey.Dispose() }
                $baseKey.Dispose()
            }
        }
        $defaultRoot = Join-Path $env:ProgramFiles 'Alp 工具箱'
        $locations += (Join-Path $defaultRoot 'app')
        $locations += $defaultRoot
        $candidates = foreach ($name in $names) {
            foreach ($location in ($locations | Select-Object -Unique)) {
                Join-Path $location $name
            }
        }
        $Executable = $candidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    }
    if (-not $Executable -or -not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        throw '请先安装新版 setup，或将此脚本置于安装目录 tools\ 或 Alp Toolbox.exe 所在目录。'
    }
    Start-Process -FilePath $Executable -ArgumentList '--protocol-capture' -WindowStyle Hidden
} catch {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show($_.Exception.Message, 'Alp 通信采集') | Out-Null
    exit 1
}

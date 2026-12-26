Unicode true
ManifestDPIAware true

!include "MUI2.nsh"
!include "Alp-layout.nsh"
!define APP_NAME "Alp 工具箱"
!ifndef APP_VERSION
!define APP_VERSION "0.2.2-beta-v8"
!endif
!ifndef DEVELOPER_PREVIEW
!define DEVELOPER_PREVIEW "0"
!endif
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Alp Toolbox"

Name "${APP_NAME} ${APP_VERSION}"
!ifndef SETUP_OUT
!define SETUP_OUT "..\dist\Alp-toolbox-setup-v${APP_VERSION}.exe"
!endif
!ifndef APP_BUNDLE_DIR
!define APP_BUNDLE_DIR "..\dist\Alp Toolbox"
!endif
OutFile "${SETUP_OUT}"
InstallDir "$PROGRAMFILES64\${APP_NAME}"
InstallDirRegKey HKLM "${UNINST_KEY}" "InstallLocation"
RequestExecutionLevel admin
SetCompressor /SOLID lzma
!define MUI_ICON "..\assets\app.ico"
!define MUI_UNICON "..\assets\app.ico"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\app\Alp Toolbox.exe"
!define MUI_FINISHPAGE_RUN_TEXT "打开 Alp Toolbox"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Var StageDir
Var BackupDir
Var Tidy
Var Flat
Var Recovery
Var HadApp
Var HadDocs
Var HadTools
Var HadMenu
!insertmacro AlpFiles AlpVars
!insertmacro AlpLinks AlpLinkVars
!insertmacro AlpRegistry AlpRegVars
Var OldInternal
Var OldExe
Var OldLegacy
Var OldSensor
Var OldPanel
Var OldReadme
Var OldPrivacy
Var OldLicense
Var OldReleaseNotes
Var OldCapCmd
Var OldCapPs1
Var OldCapTxt
Var RollbackFailed

Section "Install"
  !insertmacro AlpPreflight
  DetailPrint "关闭正在运行的 ${APP_NAME}..."
  ExecWait 'taskkill /F /T /IM "Alp工具箱.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Toolbox.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Sensor Monitor.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Control Panel.exe"'
  Sleep 500
  ClearErrors
  SetOutPath "$INSTDIR"
  IfErrors v8_abort_locked

  ; Preflight lock check on both tidy app\ layout and legacy flat root layout (retry up to 6x400ms)
  StrCpy $1 0
v8_check_lock:
  IfFileExists "$INSTDIR\app\Alp Toolbox.exe" 0 v8_chk_app_py
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\app\Alp Toolbox.exe", i 0x40000000, i 7, p 0, i 3, i 0x80, p 0) p.r0'
  StrCmp $0 "-1" v8_retry_lock
  System::Call 'kernel32::CloseHandle(p r0)'
v8_chk_app_py:
  IfFileExists "$INSTDIR\app\_internal\python314.dll" 0 v8_chk_app_sensor
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\app\_internal\python314.dll", i 0x40000000, i 7, p 0, i 3, i 0x80, p 0) p.r0'
  StrCmp $0 "-1" v8_retry_lock
  System::Call 'kernel32::CloseHandle(p r0)'
v8_chk_app_sensor:
  IfFileExists "$INSTDIR\app\Alp Sensor Monitor.exe" 0 v8_chk_app_panel
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\app\Alp Sensor Monitor.exe", i 0x40000000, i 7, p 0, i 3, i 0x80, p 0) p.r0'
  StrCmp $0 "-1" v8_retry_lock
  System::Call 'kernel32::CloseHandle(p r0)'
v8_chk_app_panel:
  IfFileExists "$INSTDIR\app\Alp Control Panel.exe" 0 v8_chk_legacy_exe
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\app\Alp Control Panel.exe", i 0x40000000, i 7, p 0, i 3, i 0x80, p 0) p.r0'
  StrCmp $0 "-1" v8_retry_lock
  System::Call 'kernel32::CloseHandle(p r0)'
v8_chk_legacy_exe:
  IfFileExists "$INSTDIR\Alp Toolbox.exe" 0 v8_chk_py
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\Alp Toolbox.exe", i 0x40000000, i 7, p 0, i 3, i 0x80, p 0) p.r0'
  StrCmp $0 "-1" v8_retry_lock
  System::Call 'kernel32::CloseHandle(p r0)'
v8_chk_py:
  IfFileExists "$INSTDIR\_internal\python314.dll" 0 v8_chk_legacy
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\_internal\python314.dll", i 0x40000000, i 7, p 0, i 3, i 0x80, p 0) p.r0'
  StrCmp $0 "-1" v8_retry_lock
  System::Call 'kernel32::CloseHandle(p r0)'
v8_chk_legacy:
  IfFileExists "$INSTDIR\Alp工具箱.exe" 0 v8_chk_sensor
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\Alp工具箱.exe", i 0x40000000, i 7, p 0, i 3, i 0x80, p 0) p.r0'
  StrCmp $0 "-1" v8_retry_lock
  System::Call 'kernel32::CloseHandle(p r0)'
v8_chk_sensor:
  IfFileExists "$INSTDIR\Alp Sensor Monitor.exe" 0 v8_chk_panel
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\Alp Sensor Monitor.exe", i 0x40000000, i 7, p 0, i 3, i 0x80, p 0) p.r0'
  StrCmp $0 "-1" v8_retry_lock
  System::Call 'kernel32::CloseHandle(p r0)'
v8_chk_panel:
  IfFileExists "$INSTDIR\Alp Control Panel.exe" 0 v8_stage
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\Alp Control Panel.exe", i 0x40000000, i 7, p 0, i 3, i 0x80, p 0) p.r0'
  StrCmp $0 "-1" v8_retry_lock
  System::Call 'kernel32::CloseHandle(p r0)'
  Goto v8_stage

v8_retry_lock:
  IntOp $1 $1 + 1
  IntCmp $1 6 v8_locked v8_wait v8_locked
v8_wait:
  Sleep 400
  Goto v8_check_lock

v8_locked:
  IfSilent v8_abort_locked
  MessageBox MB_ICONEXCLAMATION|MB_RETRYCANCEL "无法替换安装目录中的 Alp Toolbox。$\r$\n请先退出托盘中的 Alp 工具箱（或暂停反作弊游戏/杀软扫描），再点「重试」。$\r$\n点「取消」保留原版不改动。" IDRETRY v8_check_lock
v8_abort_locked:
  SetErrorLevel 32
  Abort "目标文件仍被占用，未改动已安装的程序。"

v8_stage:
  ClearErrors
  GetTempFileName $StageDir "$INSTDIR"
  IfErrors v8_stage_fail
  Delete "$StageDir"
  CreateDirectory "$StageDir\app"
  IfErrors v8_stage_fail
  GetTempFileName $BackupDir "$INSTDIR"
  IfErrors v8_stage_fail
  Delete "$BackupDir"
  CreateDirectory "$BackupDir\legacy"
  IfErrors v8_stage_fail

  CreateDirectory "$BackupDir\app"
  CreateDirectory "$BackupDir\docs"
  CreateDirectory "$BackupDir\tools"
  IfErrors v8_stage_fail
  IfFileExists "$INSTDIR\app\*.*" 0 +2
  StrCpy $HadApp 1
  IfFileExists "$INSTDIR\docs\*.*" 0 +2
  StrCpy $HadDocs 1
  IfFileExists "$INSTDIR\tools\*.*" 0 +2
  StrCpy $HadTools 1
  IfFileExists "$SMPROGRAMS\${APP_NAME}\*.*" 0 +2
  StrCpy $HadMenu 1
  StrCpy $OldInternal 0
  StrCpy $OldExe 0
  StrCpy $OldLegacy 0
  StrCpy $OldSensor 0
  StrCpy $OldPanel 0
  StrCpy $OldReadme 0
  StrCpy $OldPrivacy 0
  StrCpy $OldLicense 0
  StrCpy $OldReleaseNotes 0
  StrCpy $OldCapCmd 0
  StrCpy $OldCapPs1 0
  StrCpy $OldCapTxt 0
  StrCpy $RollbackFailed 0

  ClearErrors
  SetOutPath "$StageDir\app"
  IfErrors v8_stage_fail
  SetOverwrite try
  File /r "${APP_BUNDLE_DIR}\*.*"
  IfErrors v8_stage_fail
  FileOpen $0 "$StageDir\app\.alp-install-manifest.txt" w
  IfErrors v8_stage_fail
  FileWrite $0 "Alp Toolbox ${APP_VERSION}$\r$\n"
  FileClose $0
  IfErrors v8_stage_fail
  ClearErrors
  SetOutPath "$StageDir\docs"
  IfErrors v8_stage_fail
  File "..\README.md"
  File "..\PRIVACY.md"
  File "..\LICENSE"
  File /oname=RELEASE-NOTES.md "..\RELEASE-NOTES-v${APP_VERSION}.md"

  IfErrors v8_stage_fail
  SetOutPath "$StageDir\tools"
  IfErrors v8_stage_fail
  File "..\scripts\Alp-Protocol-Capture.cmd"
  File "..\scripts\Alp-Protocol-Capture.ps1"
  File "..\scripts\通信采集-使用说明.txt"

  IfErrors v8_stage_fail
  WriteUninstaller "$StageDir\Uninstall.exe"
  IfErrors v8_stage_fail
  InitPluginsDir
  IfErrors v8_stage_fail
  SetOutPath "$PLUGINSDIR"
  IfErrors v8_stage_fail
  File /oname=migrate_legacy_autostart.ps1 "migrate_legacy_autostart.ps1"
  IfErrors v8_stage_fail
  SetOverwrite on
  SetOutPath "$INSTDIR"
  ${If} $Flat == 1
    !insertmacro AlpBackupLegacy "_internal" "\*.*" $OldInternal
    !insertmacro AlpBackupLegacy "Alp Toolbox.exe" "" $OldExe
    !insertmacro AlpBackupLegacy "Alp工具箱.exe" "" $OldLegacy
    !insertmacro AlpBackupLegacy "Alp Sensor Monitor.exe" "" $OldSensor
    !insertmacro AlpBackupLegacy "Alp Control Panel.exe" "" $OldPanel
    !insertmacro AlpBackupLegacy "README.md" "" $OldReadme
    !insertmacro AlpBackupLegacy "PRIVACY.md" "" $OldPrivacy
    !insertmacro AlpBackupLegacy "LICENSE" "" $OldLicense
    !insertmacro AlpBackupLegacy "RELEASE-NOTES.md" "" $OldReleaseNotes
    !insertmacro AlpBackupLegacy "Alp-Protocol-Capture.cmd" "" $OldCapCmd
    !insertmacro AlpBackupLegacy "Alp-Protocol-Capture.ps1" "" $OldCapPs1
    !insertmacro AlpBackupLegacy "通信采集-使用说明.txt" "" $OldCapTxt
  ${EndIf}
  ClearErrors
  CreateDirectory "$INSTDIR\app"
  IfErrors v8_rollback
  SetOutPath "$INSTDIR\docs"
  IfErrors v8_rollback
  SetOutPath "$INSTDIR\tools"
  IfErrors v8_rollback
  SetOutPath "$INSTDIR"
  IfErrors v8_rollback
  !insertmacro AlpFiles AlpReplace

v8_entries:
  !insertmacro AlpLinks AlpSaveLink
  ClearErrors
  SetOutPath "$INSTDIR\app"
  CreateShortCut "$INSTDIR\${APP_NAME}.lnk" "$INSTDIR\app\Alp Toolbox.exe"
  IfErrors v8_rollback
  CreateShortCut "$DESKTOP\${APP_NAME}.lnk" "$INSTDIR\app\Alp Toolbox.exe"
  IfErrors v8_rollback
  CreateDirectory "$SMPROGRAMS\${APP_NAME}"
  CreateShortCut "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk" "$INSTDIR\app\Alp Toolbox.exe"
  IfErrors v8_rollback
  CreateShortCut "$SMPROGRAMS\${APP_NAME}\卸载 Alp 工具箱.lnk" "$INSTDIR\Uninstall.exe"
  IfErrors v8_rollback
  CreateShortCut "$SMPROGRAMS\${APP_NAME}\一键通信采集.lnk" "$INSTDIR\app\Alp Toolbox.exe" "--protocol-capture"
  IfErrors v8_rollback
  !if "${DEVELOPER_PREVIEW}" == "1"
    CreateShortCut "$SMPROGRAMS\${APP_NAME}\开发者模式（设备模拟）.lnk" "$INSTDIR\app\Alp Toolbox.exe" "--developer-preview"
  IfErrors v8_rollback
  !else
    Delete "$SMPROGRAMS\${APP_NAME}\开发者模式（设备模拟）.lnk"
  !endif
  IfErrors v8_rollback
  SetOutPath "$INSTDIR"
  !insertmacro AlpRegistry AlpSetReg

v8_migrate:
  ClearErrors
  ExecWait '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "$PLUGINSDIR\migrate_legacy_autostart.ps1" -InstallDir "$INSTDIR" -RecoveryDir "$BackupDir"' $R1
  IfErrors v8_rollback
  ${If} $R1 != 0
    DetailPrint "自启迁移或复验失败（$R1），正在恢复原安装。"
    ${If} $R1 != 1
      StrCpy $Recovery 1
    ${EndIf}
    Goto v8_rollback
  ${EndIf}

v8_commit:
  !insertmacro AlpCleanupDir "$BackupDir"
  !insertmacro AlpCleanupDir "$StageDir"
  Goto v8_driver

v8_rollback:
  SetOutPath "$INSTDIR"
  !insertmacro AlpRegistry AlpUndoReg
  !insertmacro AlpLinks AlpRestoreLink
  StrCmp $HadMenu 1 +2
  RMDir "$SMPROGRAMS\${APP_NAME}"
  !insertmacro AlpFiles AlpUndo
  StrCmp $HadApp 1 +2
  RMDir "$INSTDIR\app"
  StrCmp $HadDocs 1 +2
  RMDir "$INSTDIR\docs"
  StrCmp $HadTools 1 +2
  RMDir "$INSTDIR\tools"
  !insertmacro AlpRestoreLegacy "通信采集-使用说明.txt" $OldCapTxt
  !insertmacro AlpRestoreLegacy "Alp-Protocol-Capture.ps1" $OldCapPs1
  !insertmacro AlpRestoreLegacy "Alp-Protocol-Capture.cmd" $OldCapCmd
  !insertmacro AlpRestoreLegacy "RELEASE-NOTES.md" $OldReleaseNotes
  !insertmacro AlpRestoreLegacy "LICENSE" $OldLicense
  !insertmacro AlpRestoreLegacy "PRIVACY.md" $OldPrivacy
  !insertmacro AlpRestoreLegacy "README.md" $OldReadme
  !insertmacro AlpRestoreLegacy "Alp Control Panel.exe" $OldPanel
  !insertmacro AlpRestoreLegacy "Alp Sensor Monitor.exe" $OldSensor
  !insertmacro AlpRestoreLegacy "Alp工具箱.exe" $OldLegacy
  !insertmacro AlpRestoreLegacy "Alp Toolbox.exe" $OldExe
  !insertmacro AlpRestoreLegacy "_internal" $OldInternal
  ${If} $RollbackFailed == 1
  ${OrIf} $Recovery == 1
    DetailPrint "回滚未完成，已保留恢复文件：$BackupDir"
    DetailPrint "安装暂存目录：$StageDir"
    IfSilent +2
    MessageBox MB_ICONSTOP "未能恢复全部原文件。关闭占用文件的程序，保留并检查恢复目录：$\r$\n$BackupDir$\r$\n$StageDir"
    SetErrorLevel 33
    Abort "回滚未完成。"
  ${EndIf}
v8_stage_fail:
  SetOutPath "$INSTDIR"
  ${If} $StageDir != ""
    !insertmacro AlpCleanupDir "$StageDir"
  ${EndIf}
  ${If} $BackupDir != ""
    !insertmacro AlpCleanupDir "$BackupDir"
  ${EndIf}
  SetErrorLevel 34
  Abort "暂存或替换新版 Alp Toolbox 失败，原安装文件已保留。"

v8_driver:
  ; PawnIO (CPU 温度驱动): 服务已存在则跳过
  ClearErrors
  ReadRegStr $0 HKLM "SYSTEM\CurrentControlSet\Services\PawnIO" "DisplayName"
  ${If} ${Errors}
    SetOutPath "$PLUGINSDIR"
    File /oname=PawnIO_setup.exe "pawnio\PawnIO_setup.exe"
    DetailPrint "安装 PawnIO 驱动 (CPU 温度监控依赖)..."
    ExecWait '"$PLUGINSDIR\PawnIO_setup.exe" -install -silent' $R0
    ClearErrors
    ReadRegStr $1 HKLM "SYSTEM\CurrentControlSet\Services\PawnIO" "DisplayName"
    ${If} ${Errors}
      DetailPrint "PawnIO 安装失败, CPU 温度功能可能不可用"
    ${ElseIf} $R0 != 0
      DetailPrint "PawnIO 安装失败 (退出码 $R0), CPU 温度功能可能不可用"
    ${EndIf}
    Delete "$PLUGINSDIR\PawnIO_setup.exe"
  ${Else}
    DetailPrint "PawnIO 已安装, 跳过"
  ${EndIf}

SectionEnd

Section "un.Install"
  !insertmacro AlpCheckPath "$INSTDIR"
  !insertmacro AlpCheckPath "$INSTDIR\app"
  !insertmacro AlpCheckPath "$INSTDIR\app\_internal"
  !insertmacro AlpCheckPath "$INSTDIR\docs"
  !insertmacro AlpCheckPath "$INSTDIR\tools"
  Goto un_safe
alp_foreign:
  SetErrorLevel 35
  Abort "安装目录或子目录已变成链接，已停止卸载，请先核对路径。"
un_safe:
  ExecWait 'schtasks /Delete /F /TN "AlpToolbox"'
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "Brb02Toolbox"
  DetailPrint "关闭正在运行的 ${APP_NAME}..."
  ExecWait 'taskkill /F /T /IM "Alp Toolbox.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Sensor Monitor.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Control Panel.exe"'
  ExecWait 'taskkill /F /T /IM "Alp工具箱.exe"'
  Sleep 500
  Delete "$DESKTOP\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\卸载 Alp 工具箱.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\一键通信采集.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\开发者模式（设备模拟）.lnk"
  RMDir "$SMPROGRAMS\${APP_NAME}"
  Delete "$INSTDIR\${APP_NAME}.lnk"
un_payload:
  ${If} ${FileExists} "$INSTDIR\app\.alp-install-manifest.txt"
  ${OrIf} ${FileExists} "$INSTDIR\app\Alp Toolbox.exe"
    RMDir /r "$INSTDIR\app\_internal"
    Delete "$INSTDIR\app\Alp Toolbox.exe"
    Delete "$INSTDIR\app\Alp Sensor Monitor.exe"
    Delete "$INSTDIR\app\Alp Control Panel.exe"
    Delete "$INSTDIR\app\.alp-install-manifest.txt"
    Delete "$INSTDIR\docs\README.md"
    Delete "$INSTDIR\docs\PRIVACY.md"
    Delete "$INSTDIR\docs\LICENSE"
    Delete "$INSTDIR\docs\RELEASE-NOTES.md"
    Delete "$INSTDIR\tools\Alp-Protocol-Capture.cmd"
    Delete "$INSTDIR\tools\Alp-Protocol-Capture.ps1"
    Delete "$INSTDIR\tools\通信采集-使用说明.txt"
    RMDir "$INSTDIR\docs"
    RMDir "$INSTDIR\tools"
    RMDir "$INSTDIR\app"
  ${EndIf}
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKLM "${UNINST_KEY}"
SectionEnd

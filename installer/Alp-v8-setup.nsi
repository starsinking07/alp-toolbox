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
!define MUI_FINISHPAGE_RUN "$INSTDIR\Alp Toolbox.exe"
!define MUI_FINISHPAGE_RUN_TEXT "打开 Alp Toolbox"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Var StageDir
Var BackupDir
Var OldInternal
Var OldExe
Var OldLegacy
Var OldSensor
Var OldPanel
Var NewInternal
Var NewExe
Var NewLegacy
Var NewSensor
Var NewPanel
Var RollbackFailed

Section "Install"
  DetailPrint "关闭正在运行的 ${APP_NAME}..."
  ExecWait 'taskkill /F /T /IM "Alp工具箱.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Toolbox.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Sensor Monitor.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Control Panel.exe"'
  Sleep 500
  SetOutPath "$INSTDIR"

  ; Preflight check on incumbent executables & runtime DLL (retry up to 6x400ms)
  StrCpy $1 0
v8_check_lock:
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
  CreateDirectory "$StageDir"
  IfErrors v8_stage_fail
  GetTempFileName $BackupDir "$INSTDIR"
  IfErrors v8_stage_fail
  Delete "$BackupDir"
  CreateDirectory "$BackupDir"
  IfErrors v8_stage_fail

  StrCpy $OldInternal 0
  StrCpy $OldExe 0
  StrCpy $OldLegacy 0
  StrCpy $OldSensor 0
  StrCpy $OldPanel 0
  StrCpy $NewInternal 0
  StrCpy $NewExe 0
  StrCpy $NewLegacy 0
  StrCpy $NewSensor 0
  StrCpy $NewPanel 0
  StrCpy $RollbackFailed 0
  SetOutPath "$StageDir"
  SetOverwrite try
  ClearErrors
  File /r "${APP_BUNDLE_DIR}\*.*"
  SetOverwrite on
  IfErrors v8_stage_fail
  ; Keep the exact target of existing scheduled tasks and legacy Run entries.
  ; When invoked by that name, the launcher forwards to the new engine EXE.
  System::Call 'kernel32::CopyFileW(w "$StageDir\Alp Toolbox.exe", w "$StageDir\Alp工具箱.exe", i 1) i.r0'
  StrCmp $0 0 v8_stage_fail

  SetOutPath "$INSTDIR"
  !insertmacro AlpBackup "_internal" "\*.*" $OldInternal
  !insertmacro AlpBackup "Alp Toolbox.exe" "" $OldExe
  !insertmacro AlpBackup "Alp工具箱.exe" "" $OldLegacy
  !insertmacro AlpBackup "Alp Sensor Monitor.exe" "" $OldSensor
  !insertmacro AlpBackup "Alp Control Panel.exe" "" $OldPanel
  !insertmacro AlpPromote "_internal" $NewInternal
  !insertmacro AlpPromote "Alp Toolbox.exe" $NewExe
  !insertmacro AlpPromote "Alp Sensor Monitor.exe" $NewSensor
  !insertmacro AlpPromote "Alp Control Panel.exe" $NewPanel
  !insertmacro AlpPromote "Alp工具箱.exe" $NewLegacy

  !insertmacro AlpCleanupDir "$BackupDir"
  !insertmacro AlpCleanupDir "$StageDir"
  Goto v8_docs

v8_rollback:
  !insertmacro AlpRestore "Alp工具箱.exe" $OldLegacy $NewLegacy
  !insertmacro AlpRestore "Alp Control Panel.exe" $OldPanel $NewPanel
  !insertmacro AlpRestore "Alp Sensor Monitor.exe" $OldSensor $NewSensor
  !insertmacro AlpRestore "Alp Toolbox.exe" $OldExe $NewExe
  !insertmacro AlpRestore "_internal" $OldInternal $NewInternal
  ${If} $RollbackFailed == 1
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

v8_docs:
  SetOutPath "$INSTDIR"
  File "..\README.md"
  File "..\PRIVACY.md"
  File "..\LICENSE"
  File "..\scripts\Alp-Protocol-Capture.cmd"
  File "..\scripts\Alp-Protocol-Capture.ps1"
  File "..\scripts\通信采集-使用说明.txt"
  File /oname=RELEASE-NOTES.md "..\docs\releases\RELEASE-NOTES-v${APP_VERSION}.md"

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

  SetOutPath "$INSTDIR"
  CreateShortCut "$DESKTOP\${APP_NAME}.lnk" "$INSTDIR\Alp Toolbox.exe"
  CreateDirectory "$SMPROGRAMS\${APP_NAME}"
  CreateShortCut "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk" "$INSTDIR\Alp Toolbox.exe"
  CreateShortCut "$SMPROGRAMS\${APP_NAME}\卸载 Alp 工具箱.lnk" "$INSTDIR\Uninstall.exe"
  CreateShortCut "$SMPROGRAMS\${APP_NAME}\一键通信采集.lnk" "$INSTDIR\Alp Toolbox.exe" "--protocol-capture"
  !if "${DEVELOPER_PREVIEW}" == "1"
    CreateShortCut "$SMPROGRAMS\${APP_NAME}\开发者模式（设备模拟）.lnk" "$INSTDIR\Alp Toolbox.exe" "--developer-preview"
  !else
    Delete "$SMPROGRAMS\${APP_NAME}\开发者模式（设备模拟）.lnk"
  !endif
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayName" "${APP_NAME}"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKLM "${UNINST_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKLM "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\Alp Toolbox.exe"
  WriteRegStr HKLM "${UNINST_KEY}" "Publisher" "Alp"
  WriteRegDWORD HKLM "${UNINST_KEY}" "EstimatedSize" 180000
SectionEnd

Section "un.Install"
  ExecWait 'schtasks /Delete /F /TN "AlpToolbox"'
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "Brb02Toolbox"
  DetailPrint "关闭正在运行的 ${APP_NAME}..."
  ExecWait 'taskkill /F /T /IM "Alp Toolbox.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Sensor Monitor.exe"'
  ExecWait 'taskkill /F /T /IM "Alp Control Panel.exe"'
  ExecWait 'taskkill /F /T /IM "Alp工具箱.exe"'
  Sleep 500
  Delete "$DESKTOP\${APP_NAME}.lnk"
  RMDir /r "$SMPROGRAMS\${APP_NAME}"
  Delete "$INSTDIR\Alp Toolbox.exe"
  Delete "$INSTDIR\Alp工具箱.exe"
  Delete "$INSTDIR\Alp Sensor Monitor.exe"
  Delete "$INSTDIR\Alp Control Panel.exe"
  RMDir /r "$INSTDIR\_internal"
  Delete "$INSTDIR\Alp-Protocol-Capture.cmd"
  Delete "$INSTDIR\Alp-Protocol-Capture.ps1"
  Delete "$INSTDIR\通信采集-使用说明.txt"
  Delete "$INSTDIR\README.md"
  Delete "$INSTDIR\PRIVACY.md"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\RELEASE-NOTES.md"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKLM "${UNINST_KEY}"
SectionEnd

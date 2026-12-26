!ifndef ALP_LAYOUT_NSH
!define ALP_LAYOUT_NSH

; Back up and promote each path independently. Return values are checked before
; marking a move as complete, so rollback touches only paths moved by this run.
!macro AlpBackup name exists flag
  ${If} ${FileExists} "$INSTDIR\${name}${exists}"
    System::Call 'kernel32::MoveFileExW(w "$INSTDIR\${name}", w "$BackupDir\${name}", i 8) i.r0'
    StrCmp $0 0 v8_rollback
    StrCpy ${flag} 1
  ${EndIf}
!macroend

; Move known legacy root clutter into $BackupDir\legacy so upgrade cleans the
; install root atomically and rollback restores every moved legacy item intact.
!macro AlpBackupLegacy name exists flag
  !if "${exists}" == ""
    IfFileExists "$INSTDIR\${name}\*.*" v8_rollback
  !endif
  ${If} ${FileExists} "$INSTDIR\${name}${exists}"
    System::Call 'kernel32::MoveFileExW(w "$INSTDIR\${name}", w "$BackupDir\legacy\${name}", i 8) i.r0'
    StrCmp $0 0 v8_rollback
    StrCpy ${flag} 1
  ${EndIf}
!macroend

!macro AlpPromote name flag
  System::Call 'kernel32::MoveFileExW(w "$StageDir\${name}", w "$INSTDIR\${name}", i 8) i.r0'
  StrCmp $0 0 v8_rollback
  StrCpy ${flag} 1
!macroend

!macro AlpRestore name old new
  ${If} ${new} == 1
    System::Call 'kernel32::MoveFileExW(w "$INSTDIR\${name}", w "$StageDir\${name}", i 8) i.r0'
    ${If} $0 == 0
      StrCpy $RollbackFailed 1
    ${EndIf}
  ${EndIf}
  ${If} ${old} == 1
    System::Call 'kernel32::MoveFileExW(w "$BackupDir\${name}", w "$INSTDIR\${name}", i 8) i.r0'
    ${If} $0 == 0
      StrCpy $RollbackFailed 1
    ${EndIf}
  ${EndIf}
!macroend

!macro AlpRestoreLegacy name flag
  ${If} ${flag} == 1
    System::Call 'kernel32::MoveFileExW(w "$BackupDir\legacy\${name}", w "$INSTDIR\${name}", i 8) i.r0'
    ${If} $0 == 0
      StrCpy $RollbackFailed 1
    ${EndIf}
  ${EndIf}
!macroend

!macro AlpCleanupDir dir
  StrCpy $1 0
  ${Do}
    RMDir /r "${dir}"
    ${IfNot} ${FileExists} "${dir}\*.*"
      ${ExitDo}
    ${EndIf}
    IntOp $1 $1 + 1
    ${If} $1 >= 8
      ${ExitDo}
    ${EndIf}
    Sleep 150
  ${Loop}
!macroend


; Only a known installation or an empty destination may be modified.
!macro AlpPreflight
  ; A directory with an executable or document name must never be archived as a file.
  !insertmacro AlpFiles AlpCheckFile
  !insertmacro AlpCheckFile LegacyExe "Alp Toolbox.exe" ""
  !insertmacro AlpCheckFile LegacyName "Alp工具箱.exe" ""
  !insertmacro AlpCheckFile Sensor "Alp Sensor Monitor.exe" ""
  !insertmacro AlpCheckFile Control "Alp Control Panel.exe" ""
  !insertmacro AlpCheckFile RootLink "${APP_NAME}.lnk" ""
  StrCpy $Flat 0
  StrCpy $Tidy 0
  ReadRegStr $R2 HKLM "${UNINST_KEY}" "InstallLocation"
  ${If} ${FileExists} "$INSTDIR\app\Alp Toolbox.exe"
  ${AndIf} ${FileExists} "$INSTDIR\app\_internal\*.*"
    StrCpy $Tidy 1
  ${EndIf}
  ${If} $Tidy != 1
    ${If} ${FileExists} "$INSTDIR\Alp Toolbox.exe"
    ${OrIf} ${FileExists} "$INSTDIR\Alp工具箱.exe"
      StrCpy $Flat 1
    ${EndIf}
  ${EndIf}
  StrCmp $Tidy 1 alp_known
  IfFileExists "$INSTDIR\Alp Toolbox.exe" alp_known
  IfFileExists "$INSTDIR\Alp工具箱.exe" alp_known
  StrCmp $R2 "$INSTDIR" alp_known
  IfFileExists "$INSTDIR\*.*" 0 alp_known
  System::Call 'shlwapi::PathIsDirectoryEmptyW(w "$INSTDIR") i.r0'
  StrCmp $0 0 alp_foreign
alp_known:
  ; Neither a flat install nor a registry match owns new-layout files.
  ${If} $Tidy != 1
    IfFileExists "$INSTDIR\${APP_NAME}.lnk" alp_foreign
    ${If} $Flat != 1
      IfFileExists "$INSTDIR\Uninstall.exe" alp_foreign
    ${EndIf}
    !insertmacro AlpFiles AlpRejectCollision
  ${EndIf}
  !insertmacro AlpCheckPath "$INSTDIR"
  !insertmacro AlpCheckContainer "$INSTDIR\app"
  !insertmacro AlpCheckContainer "$INSTDIR\docs"
  !insertmacro AlpCheckContainer "$INSTDIR\tools"
  !insertmacro AlpCheckPath "$INSTDIR\app\_internal"
  !insertmacro AlpCheckPath "$INSTDIR\_internal"
  Goto alp_safe
alp_foreign:
  IfSilent +2
  MessageBox MB_ICONSTOP "目录非空且无法确认属于 Alp，或存在不安全的链接。请选择空目录或原 Alp 安装目录。"
  SetErrorLevel 35
  Abort "已停止安装，未改动目标目录。"
alp_safe:
!macroend

!macro AlpRejectCollision id name suffix
  !if "${id}" != "Uninstall"
    IfFileExists "$INSTDIR\${name}${suffix}" alp_foreign
    !if "${suffix}" != ""
      IfFileExists "$INSTDIR\${name}" alp_foreign
    !endif
  !endif
!macroend

!macro AlpCheckFile id name suffix
  !if "${suffix}" == ""
    IfFileExists "$INSTDIR\${name}\*.*" alp_foreign
  !endif
!macroend

!macro AlpCheckContainer target
  System::Call 'kernel32::GetFileAttributesW(w "${target}") i.r0'
  ${If} $0 != -1
    ; Must be a directory (0x10) and not a reparse point (0x400).
    IntOp $0 $0 & 0x410
    IntCmp $0 16 +2
    Goto alp_foreign
  ${EndIf}
!macroend

!macro AlpCheckPath target
  System::Call 'kernel32::GetFileAttributesW(w "${target}") i.r0'
  ${If} $0 != -1
    IntOp $0 $0 & 0x400
    StrCmp $0 0 +2
    Goto alp_foreign
  ${EndIf}
!macroend

; Leave the containers in place. Only replace our files and the private runtime.
!macro AlpFiles operation
  !insertmacro ${operation} Runtime "app\_internal" "\*.*"
  !insertmacro ${operation} Launcher "app\Alp Toolbox.exe" ""
  !insertmacro ${operation} SensorApp "app\Alp Sensor Monitor.exe" ""
  !insertmacro ${operation} PanelApp "app\Alp Control Panel.exe" ""
  !insertmacro ${operation} Manifest "app\.alp-install-manifest.txt" ""
  !insertmacro ${operation} DocReadme "docs\README.md" ""
  !insertmacro ${operation} DocPrivacy "docs\PRIVACY.md" ""
  !insertmacro ${operation} DocLicense "docs\LICENSE" ""
  !insertmacro ${operation} DocNotes "docs\RELEASE-NOTES.md" ""
  !insertmacro ${operation} ToolCmd "tools\Alp-Protocol-Capture.cmd" ""
  !insertmacro ${operation} ToolPs "tools\Alp-Protocol-Capture.ps1" ""
  !insertmacro ${operation} ToolTxt "tools\通信采集-使用说明.txt" ""
  !insertmacro ${operation} Uninstall "Uninstall.exe" ""
!macroend

!macro AlpVars id name suffix
  Var Old${id}
  Var New${id}
!macroend

!macro AlpReplace id name suffix
  !insertmacro AlpBackup "${name}" "${suffix}" $Old${id}
  !insertmacro AlpPromote "${name}" $New${id}
!macroend

!macro AlpUndo id name suffix
  !insertmacro AlpRestore "${name}" $Old${id} $New${id}
!macroend

; Copy rather than rename links: the desktop may be on another volume.
!macro AlpLinks operation
  !insertmacro ${operation} RootLink "$INSTDIR\${APP_NAME}.lnk"
  !insertmacro ${operation} DesktopLink "$DESKTOP\${APP_NAME}.lnk"
  !insertmacro ${operation} StartLink "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk"
  !insertmacro ${operation} RemoveLink "$SMPROGRAMS\${APP_NAME}\卸载 Alp 工具箱.lnk"
  !insertmacro ${operation} CaptureLink "$SMPROGRAMS\${APP_NAME}\一键通信采集.lnk"
  !insertmacro ${operation} PreviewLink "$SMPROGRAMS\${APP_NAME}\开发者模式（设备模拟）.lnk"
!macroend

!macro AlpLinkVars id target
  Var ${id}
!macroend

!macro AlpSaveLink id target
  System::Call 'kernel32::GetFileAttributesW(w "${target}") i.r0'
  ${If} $0 != -1
    IntOp $0 $0 & 0x410
    StrCmp $0 0 +2
    Goto v8_rollback
  ${EndIf}
  ${If} ${FileExists} "${target}"
    System::Call 'kernel32::CopyFileW(w "${target}", w "$BackupDir\${id}.lnk", i 1) i.r0'
    StrCmp $0 0 v8_rollback
    StrCpy $${id} 1
  ${Else}
    StrCpy $${id} 2
  ${EndIf}
!macroend

!macro AlpRestoreLink id target
  ${If} $${id} == 1
    System::Call 'kernel32::CopyFileW(w "$BackupDir\${id}.lnk", w "${target}", i 0) i.r0'
    StrCmp $0 0 0 +2
    StrCpy $RollbackFailed 1
  ${ElseIf} $${id} == 2
    ClearErrors
    Delete "${target}"
    IfErrors 0 +2
    StrCpy $RollbackFailed 1
  ${EndIf}
!macroend

!macro AlpRegistry operation
  !insertmacro ${operation} Str DisplayName "${APP_NAME}"
  !insertmacro ${operation} Str DisplayVersion "${APP_VERSION}"
  !insertmacro ${operation} Str UninstallString '"$INSTDIR\Uninstall.exe"'
  !insertmacro ${operation} Str InstallLocation "$INSTDIR"
  !insertmacro ${operation} Str DisplayIcon "$INSTDIR\app\Alp Toolbox.exe"
  !insertmacro ${operation} Str Publisher "Alp"
  !insertmacro ${operation} DWORD EstimatedSize 180000
!macroend

!macro AlpRegVars kind field value
  Var Reg${field}
  Var Had${field}
!macroend

!macro AlpSetReg kind field value
  ClearErrors
  ReadReg${kind} $Reg${field} HKLM "${UNINST_KEY}" "${field}"
  ${If} ${Errors}
    StrCpy $Had${field} 2
  ${Else}
    StrCpy $Had${field} 1
  ${EndIf}
  ClearErrors
  WriteReg${kind} HKLM "${UNINST_KEY}" "${field}" '${value}'
  IfErrors v8_rollback
  ReadReg${kind} $0 HKLM "${UNINST_KEY}" "${field}"
  IfErrors v8_rollback
  StrCmp $0 '${value}' +2
  Goto v8_rollback
!macroend

!macro AlpUndoReg kind field value
  ClearErrors
  ${If} $Had${field} == 1
    WriteReg${kind} HKLM "${UNINST_KEY}" "${field}" "$Reg${field}"
    ${If} ${Errors}
      StrCpy $RollbackFailed 1
    ${EndIf}
  ${ElseIf} $Had${field} == 2
    DeleteRegValue HKLM "${UNINST_KEY}" "${field}"
    ${If} ${Errors}
      ClearErrors
      ReadReg${kind} $0 HKLM "${UNINST_KEY}" "${field}"
      ${IfNot} ${Errors}
        StrCpy $RollbackFailed 1
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend

!endif

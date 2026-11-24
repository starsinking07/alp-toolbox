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

!endif

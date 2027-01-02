; VirtualLive — Inno Setup 6 installer script
; Build with packaging/windows/build.ps1 (stages dist\win\VirtualLive, then ISCC).
; Russian UI is the default; English is available via the language dialog.
;
; Installed layout (per-user, no admin needed for the app):
;   {localappdata}\Programs\VirtualLive
;     app.py, vl\, voice\, faceswap\, assets\, docs\, runtime\, VirtualLive.exe
;
; VB-Cable is NOT bundled (author license forbids integrating the package into
; another installer).  When the user keeps the default task checked, the
; official package is downloaded from vb-audio.com, extracted to a temp folder
; with PowerShell and its own elevated setup is run.  If VB-Cable is already
; installed (registry / Program Files probe), nothing is downloaded or run and
; no reboot is offered.

#define MyAppName "VirtualLive"
#define MyAppVersion "1.3.2"
#define MyAppPublisher "VirtualLive contributors"
#define MyAppURL "https://github.com/AkitaFI/VirtualLive"
#define MyAppExeName "VirtualLive.exe"
#define MyAppId "{{8E3B6C4A-5D2F-4A91-9C7B-2F6D1E8A4C10}"
#define VbCableUrl "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip"

; Stage dir: default ..\..\dist\win\VirtualLive (relative to this script).
; build.ps1 passes /DDistDir=... and /DStageDir=... so it can be run from anywhere.
#ifndef DistDir
  #define DistDir "..\..\dist\win\VirtualLive"
#endif
#ifndef StageDir
  #define StageDir "..\.."
#endif

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
VersionInfoVersion=1.3.2.0
VersionInfoProductName={#MyAppName}
VersionInfoProductVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription=VirtualLive - real-time voice changer and face swap
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
DisableDirPage=no
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
UsePreviousAppDir=yes
UsePreviousGroup=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#StageDir}\dist
OutputBaseFilename=VirtualLive-Setup-{#MyAppVersion}
SetupIconFile={#StageDir}\assets\virtuallive.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName} {#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
WizardSizePercent=110
CloseApplications=yes
RestartApplications=no
AllowNoIcons=yes
LicenseFile={#StageDir}\LICENSE
InfoBeforeFile={#StageDir}\packaging\windows\install_info_ru.txt
InfoAfterFile={#StageDir}\packaging\windows\install_after_ru.txt
ChangesAssociations=no
DisableWelcomePage=no
SetupLogging=yes
ShowLanguageDialog=auto

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
russian.WelcomeLabel1=Добро пожаловать в установщик VirtualLive
russian.WelcomeLabel2=Виртуальный голос (RVC v2) и замена лиц в реальном времени.%n%nПриложение ставится в вашу папку пользователя и не требует прав администратора. Для драйвера виртуального кабеля VB-Cable (если он ещё не установлен) потребуется подтвердить запрос UAC.%n%nНажмите «Далее», чтобы продолжить.
english.WelcomeLabel1=Welcome to the VirtualLive Setup Wizard
english.WelcomeLabel2=Real-time voice changer (RVC v2) and face swap.%n%nThe app is installed into your user profile and needs no administrator rights. The optional VB-Cable virtual audio driver (if not already installed) will ask for UAC confirmation.%n%nClick Next to continue.
russian.FinishedLabel=VirtualLive установлен
russian.FinishedHeadingLabel=Установка завершена
english.FinishedLabel=VirtualLive has been installed
english.FinishedHeadingLabel=Setup complete
; --- Tasks page ---
russian.TaskGroupIcons=Ярлыки
russian.TaskDesktopIcon=Создать ярлык на рабочем столе
russian.TaskStartMenuIcon=Создать ярлык в меню «Пуск»
russian.TaskGroupDriver=Виртуальный аудиокабель
russian.TaskVbCable=Установить драйвер VB-Cable (рекомендуется)
russian.TaskVbCableHint=Без него игра/Discord не услышит изменённый голос. VB-Cable не входит в установщик: официальный пакет скачивается с vb-audio.com (donationware). Если драйвер уже установлен, он не трогается.
russian.TaskGroupUpdates=Обновления
russian.TaskAutoUpdate=Проверять обновления автоматически
russian.TaskAutoUpdateHint=VirtualLive раз в сутки проверяет GitHub на новую версию и показывает уведомление. Ничего не устанавливается без вашего нажатия; переключатель можно изменить во вкладке «Установка → Обновления».
english.TaskGroupIcons=Shortcuts
english.TaskDesktopIcon=Create a desktop shortcut
english.TaskStartMenuIcon=Create a Start menu shortcut
english.TaskGroupDriver=Virtual audio cable
english.TaskVbCable=Install the VB-Cable driver (recommended)
english.TaskVbCableHint=Required so games/Discord can hear the converted voice. VB-Cable is not bundled: the official package is downloaded from vb-audio.com (donationware). If the driver is already installed it is left untouched.
english.TaskGroupUpdates=Updates
english.TaskAutoUpdate=Check for updates automatically
english.TaskAutoUpdateHint=VirtualLive checks GitHub once a day for a new version and shows a notice. Nothing is installed without your click; you can change this switch in Install → Updates.
; --- Run page ---
russian.LaunchApp=Запустить VirtualLive
english.LaunchApp=Launch VirtualLive
russian.LaunchAfterInstall=После установки запустить VirtualLive
english.LaunchAfterInstall=Launch VirtualLive after installation
; --- messages used from [Code] ---
russian.VbCableAlready=VB-Cable уже установлен — установка драйвера не требуется.
english.VbCableAlready=VB-Cable is already installed — the driver will not be touched.
russian.VbCableWait=Установка VB-Cable завершилась.\n\nПерезагрузить компьютер сейчас? (рекомендуется)
english.VbCableWait=The VB-Cable setup has finished.\n\nReboot the computer now? (recommended)
russian.VbCableRebootTitle=VB-Cable установлен
english.VbCableRebootTitle=VB-Cable installed
russian.VbCableRebootNo=Хорошо, перезагрузите компьютер позже, чтобы драйвер активировался.\nVirtualLive можно запустить уже сейчас — вкладка «Установка» → «Драйверы» покажет статус кабеля.
english.VbCableRebootNo=OK — reboot later to activate the driver.\nYou can start VirtualLive now; the Install tab → Drivers shows the cable status.
russian.VbCableFailed=Не удалось автоматически скачать или запустить установщик VB-Cable.\n\nВы можете установить драйвер позже из вкладки «Установка» → «Драйверы» в VirtualLive или вручную с https://vb-audio.com/Cable/\n\nПродолжить установку VirtualLive?
english.VbCableFailed=Could not download or run the VB-Cable setup automatically.\n\nYou can install the driver later from VirtualLive's Install tab → Drivers, or manually from https://vb-audio.com/Cable/\n\nContinue installing VirtualLive?
russian.VbCableCancel=Установка VirtualLive отменена.
english.VbCableCancel=VirtualLive setup was cancelled.
russian.VbCableDownloading=Скачиваю установщик VB-Cable и запускаю его (подтвердите UAC)…
english.VbCableDownloading=Downloading and running the VB-Cable setup (confirm UAC)…
russian.VbCableOrigin=VB-Cable — donationware от Vincent Burel (vb-audio.com). Пакет не входит в установщик VirtualLive и скачивается с сайта автора.
english.VbCableOrigin=VB-Cable is donationware by Vincent Burel (vb-audio.com). It is not bundled with VirtualLive and is downloaded from the author's site.

[Tasks]
Name: "desktopicon"; Description: "{cm:TaskDesktopIcon}"; GroupDescription: "{cm:TaskGroupIcons}"; Flags: checkedonce
Name: "startmenuicon"; Description: "{cm:TaskStartMenuIcon}"; GroupDescription: "{cm:TaskGroupIcons}"; Flags: checkedonce
Name: "vbcable"; Description: "{cm:TaskVbCable}"; GroupDescription: "{cm:TaskGroupDriver}"; Flags: checkedonce
Name: "autoupdate"; Description: "{cm:TaskAutoUpdate}"; GroupDescription: "{cm:TaskGroupUpdates}"; Flags: checkedonce

[Dirs]
; Empty data folders so the app can write into its own root right away.
Name: "{app}\voice\voices"; Permissions: users-modify
Name: "{app}\voice\accounts"; Permissions: users-modify
Name: "{app}\faceswap\models"; Permissions: users-modify
Name: "{app}\faceswap\logs"; Permissions: users-modify
Name: "{app}\faceswap\outputs"; Permissions: users-modify
Name: "{app}\cloud-pack\voice"; Permissions: users-modify
Name: "{app}\cache"; Permissions: users-modify
Name: "{app}\logs"; Permissions: users-modify

[Files]
; --- application sources, launcher and bundled runtime (staged by build.ps1) ---
; dist\win\VirtualLive\* already contains VirtualLive.exe (launcher), app.py,
; vl\, voice\, faceswap\, assets\, docs\, runtime\.
; IMPORTANT for upgrades/updates: voice\voices\voices.json is the USER's voice
; registry (ids/names/epochs).  It must be excluded from the recursive overwrite
; and installed only when absent, otherwise every upgrade/auto-update would
; wipe the user's voice library list (the voice folders themselves stay, but
; the app would show "no voices installed").
Source: "{#DistDir}\*"; DestDir: "{app}"; Excludes: "*.log,*.pyc,*.pyo,__pycache__,voice\voices\voices.json"; Flags: ignoreversion recursesubdirs createallsubdirs
; Empty default registry only for a first install; never overwrite an existing one.
Source: "{#DistDir}\voice\voices\voices.json"; DestDir: "{app}\voice\voices"; Flags: onlyifdoesntexist uninsneveruninstall
; --- top-level docs / licenses ---
Source: "{#StageDir}\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\NOTICE.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\PRIVACY.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\THIRD_PARTY.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\README_RU.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\CHANGELOG.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\docs\VB-CABLE-README.txt"; DestDir: "{app}\docs"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#MyAppExeName}"; Comment: "VirtualLive — голос и замена лиц"; Tasks: startmenuicon
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#MyAppExeName}"; Comment: "VirtualLive — голос и замена лиц"; Tasks: desktopicon

[Run]
; Launch as the original (non-elevated) user even if setup was elevated.
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchAfterInstall}"; Flags: nowait postinstall skipifsilent runasoriginaluser
Filename: "{app}\README_RU.md"; Description: "Открыть README (русский)"; Flags: shellexec nowait postinstall skipifsilent unchecked
Filename: "{app}\docs\VB-CABLE-README.txt"; Description: "VB-Cable: памятка автора (readme)"; Flags: shellexec nowait postinstall skipifsilent unchecked

[UninstallDelete]
Type: filesandordirs; Name: "{app}\cache"
Type: filesandordirs; Name: "{app}\logs"
Type: filesandordirs; Name: "{app}\__pycache__"

[Code]
var
  VbCableTaskSelected: Boolean;
  VbCableWasInstalled: Boolean;
  VbCableFreshlyInstalled: Boolean;

const
  VB_CABLE_REG = 'SOFTWARE\VB-Audio\VBCABLE';
  VB_CABLE_REG_WOW = 'SOFTWARE\WOW6432Node\VB-Audio\VBCABLE';

{ ------------------------------------------------------------------------- }
{ VB-Cable detection: registry (64/32-bit view) or the author's setup file.   }
{ ------------------------------------------------------------------------- }
function VbCableInstalled(): Boolean;
begin
  Result := False;
  if RegKeyExists(HKLM, VB_CABLE_REG) or RegKeyExists(HKLM, VB_CABLE_REG_WOW) then
  begin
    Result := True;
    Exit;
  end;
  if RegKeyExists(HKLM32, VB_CABLE_REG) or RegKeyExists(HKLM64, VB_CABLE_REG) or
     RegKeyExists(HKLM32, VB_CABLE_REG_WOW) or RegKeyExists(HKLM64, VB_CABLE_REG_WOW) then
  begin
    Result := True;
    Exit;
  end;
  if FileExists(ExpandConstant('{commonpf}\VB\CABLE\VBCABLE_Setup_x64.exe')) or
     FileExists(ExpandConstant('{commonpf32}\VB\CABLE\VBCABLE_Setup_x64.exe')) then
  begin
    Result := True;
    Exit;
  end;
end;

{ ------------------------------------------------------------------------- }
{ Download the official pack, extract it and run the author's setup.          }
{ A small PowerShell helper does download + Expand-Archive +                 }
{ Start-Process -Verb RunAs -Wait, so UAC and waiting are handled by Windows. }
{ ------------------------------------------------------------------------- }
function InstallVbCableFromWizard(): Boolean;
var
  Ps1Path, Ps1, WorkDir, ZipPath, ExePath, Cmd: String;
  Rc: Integer;
begin
  Result := False;
  WorkDir := ExpandConstant('{tmp}\vl_vbcable');
  ForceDirectories(WorkDir);
  ZipPath := WorkDir + '\VBCABLE_Driver_Pack45.zip';
  ExePath := WorkDir + '\VBCABLE_Setup_x64.exe';
  Ps1Path := ExpandConstant('{tmp}\vl_vbcable_install.ps1');
  Ps1 :=
    '$ErrorActionPreference = ''Stop'';' + #13#10 +
    '$ProgressPreference = ''SilentlyContinue'';' + #13#10 +
    '$dir = ''' + WorkDir + ''';' + #13#10 +
    '$zip = ''' + ZipPath + ''';' + #13#10 +
    'New-Item -ItemType Directory -Force -Path $dir | Out-Null;' + #13#10 +
    '[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12;' + #13#10 +
    'Invoke-WebRequest -Uri ''' + '{#VbCableUrl}' + ''' -OutFile $zip -UseBasicParsing;' + #13#10 +
    'Expand-Archive -LiteralPath $zip -DestinationPath $dir -Force;' + #13#10 +
    '$exe = Join-Path $dir ''VBCABLE_Setup_x64.exe'';' + #13#10 +
    'if (-not (Test-Path -LiteralPath $exe)) { exit 3 };' + #13#10 +
    '$p = Start-Process -FilePath $exe -WorkingDirectory $dir -Verb RunAs -PassThru -Wait;' + #13#10 +
    'if ($null -ne $p -and $null -ne $p.ExitCode -and $p.ExitCode -ne 0) { exit 4 };' + #13#10 +
    'exit 0';
  if not SaveStringToFile(Ps1Path, Ps1, False) then
  begin
    Log('VB-Cable: could not write helper script');
    Exit;
  end;
  Log('VB-Cable: downloading from vb-audio.com and running setup (helper: ' + Ps1Path + ')');
  Cmd := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe') +
         ' -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + Ps1Path + '"';
  if not Exec(Cmd, '', '', SW_HIDE, ewWaitUntilTerminated, Rc) then
  begin
    Log('VB-Cable: could not start PowerShell helper');
    Exit;
  end;
  Log('VB-Cable: helper exit code ' + IntToStr(Rc));
  if Rc <> 0 then
  begin
    Log('VB-Cable: download or setup failed (code ' + IntToStr(Rc) + ')');
    Exit;
  end;
  Sleep(2000);
  VbCableFreshlyInstalled := VbCableInstalled();
  Log('VB-Cable: detected after setup: ' + IntToStr(Ord(VbCableFreshlyInstalled)));
  Result := True;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if not VbCableTaskSelected then
    Exit;
  if VbCableInstalled() then
  begin
    VbCableWasInstalled := True;
    Log('VB-Cable already installed; skipping download/setup');
    Exit;
  end;
  if not InstallVbCableFromWizard() then
  begin
    if WizardSilent then
      Log('VB-Cable: setup failed in silent mode (continuing without driver)')
    else if MsgBox(CustomMessage('VbCableFailed'), mbConfirmation, MB_YESNO) = IDNO then
      Result := CustomMessage('VbCableCancel');
  end;
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  VbCableTaskSelected := False;
  VbCableFreshlyInstalled := False;
  VbCableWasInstalled := VbCableInstalled();
  Log('VB-Cable pre-installed: ' + IntToStr(Ord(VbCableWasInstalled)));
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if CurPageID = wpSelectTasks then
    Log('Tasks page shown');
  if CurPageID = wpReady then
  begin
    VbCableTaskSelected := WizardIsTaskSelected('vbcable');
    Log('Ready to install. VB-Cable task selected: ' + IntToStr(Ord(VbCableTaskSelected)));
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Rc: Integer;
  UpdateAuto: Boolean;
  PrefPath, PrefJson: String;
begin
  if CurStep = ssPostInstall then
  begin
    // Auto-update preference chosen on the Tasks page ("Check for updates
    // automatically", checked by default).  The app reads cache\update_prefs.json
    // on start; the switch in Install → Updates overrides it afterwards.
    // On a silent UPGRADE the existing preference is preserved (the old app
    // wrote it there); a silent first install with the task selected writes it.
    UpdateAuto := WizardIsTaskSelected('autoupdate');
    PrefPath := ExpandConstant('{app}\cache\update_prefs.json');
    if WizardSilent and FileExists(PrefPath) then
      Log('Auto-update preference: silent upgrade, keeping the existing file')
    else
    begin
      ForceDirectories(ExpandConstant('{app}\cache'));
      if UpdateAuto then
        PrefJson := '{"auto_check": true}'
      else
        PrefJson := '{"auto_check": false}';
      if SaveStringToFile(PrefPath, PrefJson, False) then
        Log('Auto-update preference written: ' + PrefJson)
      else
        Log('WARNING: could not write the auto-update preference');
    end;
    if VbCableFreshlyInstalled then
    begin
      Log('VB-Cable freshly installed; asking about reboot');
      if WizardSilent then
      begin
        // Unattended install (CI / MSI-style deployment): never force-reboot.
        Log('Silent mode: skipping reboot prompt');
      end
      else if MsgBox(CustomMessage('VbCableWait'), mbConfirmation, MB_YESNO) = IDYES then
      begin
        Log('Rebooting in 10 seconds (shutdown /r /t 10)');
        Exec(ExpandConstant('{sys}\shutdown.exe'),
             '/r /t 10 /c "VirtualLive: reboot to activate VB-Cable"', '', SW_HIDE, ewNoWait, Rc);
      end
      else
      begin
        MsgBox(CustomMessage('VbCableRebootNo'), mbInformation, MB_OK);
      end;
    end
    else if VbCableTaskSelected and VbCableWasInstalled then
    begin
      Log('VB-Cable was already installed; no reboot needed');
      if not WizardSilent then
        MsgBox(CustomMessage('VbCableAlready'), mbInformation, MB_OK);
    end;
  end;
end;

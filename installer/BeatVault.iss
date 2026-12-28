; =====================================================================
; BeatVault - Inno Setup Script
; Studio-Grade Music Archival & Synchronized Lyrics Workstation
; =====================================================================

#define MyAppName "BeatVault"
#ifndef MyAppVersion
#define MyAppVersion "1.8.4"
#endif
#define MyAppPublisher "Aaditya Shekhar"
#define MyAppURL "https://github.com/aadityashekhar321/BeatVault"
#define MyAppExeName "BeatVault.exe"

[Setup]
; Unique App ID (Generated for BeatVault — keeps upgrades in-place)
AppId={{5E3A1C90-8B94-4F1E-9C3E-2A4D7B8C0F12}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} v{#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
UsePreviousAppDir=yes
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
LicenseFile=..\LICENSE
OutputDir=..\dist
OutputBaseFilename=BeatVault-Setup
SetupIconFile=..\assets\icon.ico
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
CloseApplications=yes
CloseApplicationsFilter=BeatVault.exe
RestartApplications=yes
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName} - Music & Synchronized Lyrics Workstation
VersionInfoVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppName} Standalone Installer
VersionInfoProductName={#MyAppName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
; Clean --onedir payload (no runtime %TEMP% _MEI extraction -> faster start & fewer AV false positives)
#ifdef UseOnedir
Source: "..\dist\BeatVaultApp\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
#else
Source: "..\dist\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
#endif
; Assets & Icons
Source: "..\assets\icon.ico"; DestDir: "{app}\assets"; Flags: ignoreversion
Source: "..\assets\icon.png"; DestDir: "{app}\assets"; Flags: ignoreversion
; Documentation & License
Source: "..\README.md"; DestDir: "{app}"; Flags: isreadme ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[InstallDelete]
; Remove any stale single-file artifacts when upgrading cleanly to --onedir
Type: files; Name: "{app}\*.bak"

[Icons]
; Start Menu Shortcuts
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\icon.ico"
Name: "{group}\{cm:ProgramOnTheWeb,{#MyAppName}}"; Filename: "{#MyAppURL}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
; Desktop Shortcut (checked by default on fresh installs & preserved on silent upgrades)
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\icon.ico"; Tasks: desktopicon

[Run]
; Auto-launch after install (and after silent /RESTARTAPPLICATIONS upgrades)
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent runasoriginaluser
Filename: "{app}\{#MyAppExeName}"; Flags: nowait postinstall skipifnotsilent runasoriginaluser

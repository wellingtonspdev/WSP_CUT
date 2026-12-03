; ViceCut Desktop Installer (Inno Setup 6)
#define MyAppName "ViceCut"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "ViceCut"
#define MyAppExeName "ViceCut.exe"
#define MyAppURL "http://127.0.0.1:8766/app"

[Setup]
AppId={{8F6D5E12-4A93-4C5E-A49E-8C2F1D7E91A4}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppSupportURL={#MyAppURL}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=dist
OutputBaseFilename=ViceCut-Setup-{#MyAppVersion}
SetupIconFile=assets\vicecut.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
RestartApplications=no

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Criar atalho na Area de Trabalho"; GroupDescription: "Atalhos:"; Flags: checkedonce
Name: "autostart"; Description: "Iniciar o ViceCut automaticamente junto com o Windows (recomendado)"; GroupDescription: "Inicializacao:"; Flags: checkedonce

[Files]
Source: "dist\ViceCut\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "ViceCut"; ValueData: """{app}\{#MyAppExeName}"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Abrir o ViceCut agora"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Nunca remove {localappdata}\ViceCutData para preservar videos, clipes e configuracoes do usuario.
Type: dirifempty; Name: "{app}"

#ifndef MyVersion
  #define MyVersion "1.0"
#endif

[Setup]
AppId={{6B1C7E52-3F0D-4C8A-9B7E-VIDEOCUTTER01}
AppName=Video Cutter
AppVersion={#MyVersion}
AppPublisher=Video Cutter
DefaultDirName={localappdata}\Programs\VideoCutter
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
OutputDir=output
OutputBaseFilename=VideoCutter-Setup
SetupIconFile=app\icon.ico
UninstallDisplayIcon={app}\VideoCutter.exe
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "uk"; MessagesFile: "compiler:Languages\Ukrainian.isl"

[Tasks]
Name: "desktopicon"; Description: "Створити ярлик на робочому столі"; GroupDescription: "Ярлики:"

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "dist\VideoCutter\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Video Cutter"; Filename: "{app}\VideoCutter.exe"
Name: "{autodesktop}\Video Cutter"; Filename: "{app}\VideoCutter.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\VideoCutter.exe"; Description: "Запустити Video Cutter"; Flags: nowait postinstall skipifsilent

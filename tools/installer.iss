; CAD_Easy Inno Setup 脚本（可选）
;
; 前置：先用 python tools/build.py 生成 dist\CAD_Easy
;      再从 https://jrsoftware.org/isdl.php 安装 Inno Setup 6
;      用 Inno Setup Compiler 打开本脚本编译，产物在 dist_installer\
;
; 注意：ODA File Converter 有独立许可，不随本安装包分发。
;       安装后首次打开 DWG 时会提示用户安装（见用户手册）。

#define MyAppName "CAD_Easy"
#define MyAppVersion "0.1.0"
#define MyAppPublisher "CAD_Easy"
#define MyAppExeName "CAD_Easy.exe"
#define MyAppAssocName "CAD_Easy 图纸"

[Setup]
AppId={{8F4E2C1D-9B3A-4C7E-9C0B-6D1E7A5F2B44}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
LicenseFile=..\LICENSE
OutputDir=..\dist_installer
OutputBaseFilename=CAD_Easy_setup_{#MyAppVersion}
SetupIconFile=..\assets\app.ico
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
ChangesAssociations=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "assocdxf"; Description: "关联 .dxf 文件"; GroupDescription: "文件关联"
Name: "assocdwg"; Description: "关联 .dwg 文件"; GroupDescription: "文件关联"

[Files]
Source: "..\dist\CAD_Easy\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\app.ico"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
Root: HKA; Subkey: "Software\Classes\.dxf"; ValueType: string; ValueName: ""; ValueData: "CAD_EasyDXFfile"; Flags: uninsdeletevalue; Tasks: assocdxf
Root: HKA; Subkey: "Software\Classes\CAD_EasyDXFfile"; ValueType: string; ValueName: ""; ValueData: "{#MyAppAssocName}"; Flags: uninsdeletekey; Tasks: assocdxf
Root: HKA; Subkey: "Software\Classes\CAD_EasyDXFfile\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; Tasks: assocdxf
Root: HKA; Subkey: "Software\Classes\.dwg"; ValueType: string; ValueName: ""; ValueData: "CAD_EasyDWGfile"; Flags: uninsdeletevalue; Tasks: assocdwg
Root: HKA; Subkey: "Software\Classes\CAD_EasyDWGfile"; ValueType: string; ValueName: ""; ValueData: "{#MyAppAssocName}"; Flags: uninsdeletekey; Tasks: assocdwg
Root: HKA; Subkey: "Software\Classes\CAD_EasyDWGfile\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; Tasks: assocdwg

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

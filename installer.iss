; installer.iss
; סקריפט ל-Inno Setup שבונה מתקין יחיד (Setup.exe) עבור MTK ROM Dumper.
; המתקין כולל: התוכנה שלנו (MTK_Dumper.exe) + mtkclient מקומפל (mtk.exe),
; כך שהמשתמש הסופי לא צריך Python, SP Flash Tool, או כל התקנה נוספת.
;
; לפני הרצת הקובץ הזה דרך Inno Setup Compiler, יש להכין:
;   1. dist\MTK_Dumper.exe        <- התוכנה שלנו, אחרי pyinstaller
;   2. mtkclient_build\mtk.exe     <- mtkclient מקומפל, אחרי pyinstaller (ראו README)
;   3. mtkclient_build\*           <- כל שאר הקבצים שליוו את ה-build של mtkclient
;      (DLL-ים, קבצי loader וכו' - תיקיית dist המלאה של pyinstaller ל-mtkclient)
;
; את שני אלה שמים באותה תיקייה שבה נמצא הקובץ הזה, לפי המבנה:
;   installer.iss
;   dist\MTK_Dumper.exe
;   mtkclient_build\mtk.exe
;   mtkclient_build\... (שאר הקבצים הנלווים)

#define MyAppName "MTK ROM Dumper"
#define MyAppVersion "1.0"
#define MyAppPublisher "Personal Tools"
#define MyAppExeName "MTK_Dumper.exe"

[Setup]
AppId={{B4F1C9E2-7A3D-4E5F-9C1A-1234567890AB}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=installer_output
OutputBaseFilename=MTK_Dumper_Setup
Compression=lzma
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "dist\MTK_Dumper.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "mtkclient_build\*"; DestDir: "{app}\mtkclient"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

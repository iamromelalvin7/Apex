' Starts Apex with no console window. Double-click this file, or the "Apex" desktop shortcut.
' Uses its own folder, so it works wherever the repo lives.
Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

' Already running? Bring it to the front instead of starting a second copy.
Set procs = GetObject("winmgmts:").ExecQuery("SELECT * FROM Win32_Process WHERE Name = 'apex.exe'")
If procs.Count > 0 Then
    WshShell.AppActivate "Apex"
    WScript.Quit
End If

WshShell.CurrentDirectory = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "app")
' 0 hides the CMD window
WshShell.Run "cmd /c npm run tauri dev", 0, False

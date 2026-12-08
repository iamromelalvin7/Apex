' Starts Apex with no console window. Double-click this file, or pin a shortcut to it.
' Uses its own folder, so it works wherever the repo lives.
Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
WshShell.CurrentDirectory = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "app")
' 0 hides the CMD window
WshShell.Run "cmd /c npm run tauri dev", 0, False

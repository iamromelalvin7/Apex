


Set WshShell = CreateObject("WScript.Shell")
' Run npm run tauri dev silently (0 hides the CMD window)
WshShell.CurrentDirectory = "C:\Users\admin\Desktop\Projects\The Boogie man\TheBoogieMan\app"
WshShell.Run "cmd /c npm run tauri dev", 0, False

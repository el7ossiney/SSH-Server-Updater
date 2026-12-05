Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
venvPython = fso.BuildPath(baseDir, ".venv\Scripts\pythonw.exe")
appScript = fso.BuildPath(baseDir, "main.py")

If fso.FileExists(venvPython) Then
    pythonExe = """" & venvPython & """"
Else
    pythonExe = "pythonw.exe"
End If

shell.CurrentDirectory = baseDir
shell.Run pythonExe & " """ & appScript & """", 0, False

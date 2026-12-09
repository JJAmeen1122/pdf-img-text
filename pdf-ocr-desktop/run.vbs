Set shell = CreateObject("Wscript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = folder
quote = Chr(34)
python = quote & folder & "\.venv\Scripts\python.exe" & quote
app = quote & folder & "\app.py" & quote
shell.Run python & " " & app, 0, False

Dim fso, ws, dir, py
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
Set ws = CreateObject("WScript.Shell")
ws.CurrentDirectory = dir
py = "C:\Program Files\python\pythonw.exe"
If Not fso.FileExists(py) Then
    MsgBox "未找到 Python，路径：" & vbCrLf & py & vbCrLf & "请安装 Python 3.8 或更高版本（python.org），安装时勾选 Add Python to PATH。", 16, "抖音直播录屏大师_BY吾爱出品"
    WScript.Quit 1
End If
ws.Run """" & py & """ """ & dir & "\main.py""", 0, False

' DeepSeek Worker Monitor - silent launcher.
' If the loopback service is already running, just opens the browser.
' Otherwise it starts the generated start-monitor.cmd hidden and polls again.
' No console window is shown and schtasks is not required.
Option Explicit

Dim shell, fso, url, logPath, startCmd, i
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
url = "http://127.0.0.1:4174/"
logPath = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\DeepSeekWorkerMonitor\monitor.log"
startCmd = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\DeepSeekWorkerMonitor\runtime\start-monitor.cmd"

' Quick check first: if the service is already up, just open the browser so we
' never start a duplicate monitor process.
For i = 1 To 2
  If IsReachable(url) Then
    shell.Run url, 1, False
    WScript.Quit 0
  End If
  WScript.Sleep 500
Next

' Not running: start the generated launcher hidden.
If Not fso.FileExists(startCmd) Then
  MsgBox "start-monitor.cmd is missing." & vbCrLf & _
         "Run install-monitor.ps1 again to recreate it." & vbCrLf & _
         "Log: " & logPath, _
         vbExclamation + vbOKOnly, "DeepSeek Worker Monitor"
  WScript.Quit 1
End If
shell.Run """" & startCmd & """", 0, False

' Poll up to 10 seconds for the service to become reachable.
For i = 1 To 20
  If IsReachable(url) Then
    shell.Run url, 1, False
    WScript.Quit 0
  End If
  WScript.Sleep 500
Next

MsgBox "DeepSeek Worker Monitor could not start." & vbCrLf & vbCrLf & _
       "Check the log file:" & vbCrLf & logPath & vbCrLf & vbCrLf & _
       "If the monitor is not installed yet, run install-monitor.ps1.", _
       vbExclamation + vbOKOnly, "DeepSeek Worker Monitor"

Function CreateHttp()
  On Error Resume Next
  Dim http
  Set http = CreateObject("MSXML2.XMLHTTP.6.0")
  If Err.Number <> 0 Then
    Err.Clear
    Set http = CreateObject("MSXML2.XMLHTTP")
  End If
  If Err.Number <> 0 Then
    Err.Clear
    Set http = CreateObject("WinHttp.WinHttpRequest.5.1")
  End If
  Set CreateHttp = http
  On Error GoTo 0
End Function

Function IsReachable(targetUrl)
  On Error Resume Next
  Dim http
  IsReachable = False
  Set http = CreateHttp()
  If Not (http Is Nothing) Then
    http.open "GET", targetUrl, False
    http.send ""
    If Err.Number = 0 And http.Status = 200 Then
      IsReachable = True
    End If
    Set http = Nothing
  End If
  Err.Clear
  On Error GoTo 0
End Function

$ErrorActionPreference = 'Stop'
$taskRoot = $PSScriptRoot
$taskExe = Join-Path $taskRoot 'app\runtime\pythonw.exe'
if (Test-Path -LiteralPath $taskExe) {
    Start-Process -FilePath $taskExe -ArgumentList @(('"' + (Join-Path $taskRoot 'app\run_clipping.pyw') + '"'),'--quit') -WorkingDirectory $taskRoot -WindowStyle Hidden -Wait
} else {
    $taskPython = Join-Path $taskRoot '.venv\Scripts\pythonw.exe'
    Start-Process -FilePath $taskPython -ArgumentList @(('"' + (Join-Path $taskRoot 'desktop_entry.py') + '"'),'--quit') -WorkingDirectory $taskRoot -WindowStyle Hidden -Wait
}
Write-Host 'Clipping will finish queued edits and close.'

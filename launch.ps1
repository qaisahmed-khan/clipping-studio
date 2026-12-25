param([string]$Game = '')
$ErrorActionPreference = 'Stop'
$taskRoot = $PSScriptRoot
$taskExe = Join-Path $taskRoot 'app\runtime\pythonw.exe'
$taskArgs = @()
if (Test-Path -LiteralPath $taskExe) {
    $taskProgram = $taskExe
    $taskArgs = @(('"' + (Join-Path $taskRoot 'app\run_clipping.pyw') + '"'))
} else {
    $taskProgram = Join-Path $taskRoot '.venv\Scripts\pythonw.exe'
    $taskArgs = @(('"' + (Join-Path $taskRoot 'desktop_entry.py') + '"'))
    if (-not (Test-Path -LiteralPath $taskProgram)) { throw 'The standalone app is missing. Run Setup Clipper.cmd first.' }
}
if ($Game) { $taskArgs += @('--game',('"' + $Game.Replace('"','') + '"')) }
if ($taskArgs.Count) {
    Start-Process -FilePath $taskProgram -ArgumentList $taskArgs -WorkingDirectory $taskRoot -WindowStyle Normal
} else {
    Start-Process -FilePath $taskProgram -WorkingDirectory $taskRoot -WindowStyle Normal
}

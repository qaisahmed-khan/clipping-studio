$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$taskPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $taskPython)) {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        & py.exe -3.12 -m venv '.venv'
    } else {
        & python.exe -m venv '.venv'
    }
    if ($LASTEXITCODE -ne 0) { throw 'Could not create Python environment.' }
}
& $taskPython -c "import sys,struct; sys.exit(0 if sys.version_info[:2]==(3,12) and struct.calcsize('P')==8 else 1)"
if ($LASTEXITCODE -ne 0) { throw 'Use 64-bit Python 3.12 for this project.' }
foreach ($toolName in @('ffmpeg','ffprobe')) {
    if (-not (Get-Command "$toolName.exe" -ErrorAction SilentlyContinue) -and -not (Test-Path -LiteralPath "tools\$toolName.exe")) {
        throw "Install FFmpeg with $toolName on PATH or in the tools folder."
    }
}
if (-not (Test-Path -LiteralPath 'settings.json')) {
    Copy-Item -LiteralPath 'build_resources\default_settings.json' -Destination 'settings.json'
}
& $taskPython -m pip install --require-hashes --only-binary=:all: -r requirements-lock.txt
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
& $taskPython -m clipper.tools prepare
if ($LASTEXITCODE -ne 0) { throw 'Caption model setup failed.' }
Write-Host 'Ready. Open Start Clipper.cmd to edit a video or sign in.'

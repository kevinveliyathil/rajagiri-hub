$ErrorActionPreference = "Stop"

$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    $py = "python"
}

& $py -m pip show pyinstaller *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing PyInstaller..."
    & $py -m pip install pyinstaller
}

Write-Host "Building standalone RajagiriHub.exe..."
& $py -m PyInstaller --clean --noconfirm (Join-Path $PSScriptRoot "RajagiriHub.spec")
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

$exe = Join-Path $PSScriptRoot "dist\RajagiriHub.exe"
if (Test-Path $exe) {
    $mb = [math]::Round((Get-Item $exe).Length / 1MB, 2)
    Write-Host "Build succeeded: $exe ($mb MB)"
} else {
    throw "Expected output not found: $exe"
}

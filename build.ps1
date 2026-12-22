# Builds dist\Vintage Lens Tagger\Vintage Lens Tagger.exe with PyInstaller.
# Usage:  .\build.ps1        (then .\install.ps1 to install it)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m PyInstaller --version *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing PyInstaller..."
    python -m pip install --upgrade pyinstaller
}

if (-not (Test-Path "google_client.json")) {
    Write-Warning "google_client.json not found: the build won't be able to use a Google Sheet lens list (see README)."
}

python -m PyInstaller --noconfirm --clean vintage_lens_tagger.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

Write-Host ""
Write-Host "Built: $PSScriptRoot\dist\Vintage Lens Tagger\Vintage Lens Tagger.exe"
Write-Host "Run .\install.ps1 to install it and add the Explorer right-click menu."

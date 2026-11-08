# Installs the built app for the current user (no admin needed):
#   - copies dist\Vintage Lens Tagger\ to %LOCALAPPDATA%\Programs\Vintage Lens Tagger\
#   - adds a Start Menu shortcut
#   - adds "Vintage Lens Tagger" to the Explorer right-click menu
# Re-run after each build to update the installed copy.
$ErrorActionPreference = "Stop"
$AppName = "Vintage Lens Tagger"
$Source = Join-Path $PSScriptRoot "dist\$AppName"
$Target = Join-Path $env:LOCALAPPDATA "Programs\$AppName"
$Exe = Join-Path $Target "$AppName.exe"
$Shortcut = Join-Path ([Environment]::GetFolderPath("Programs")) "$AppName.lnk"

if (-not (Test-Path (Join-Path $Source "$AppName.exe"))) {
    throw "No build found at $Source. Run .\build.ps1 first."
}
if (Get-Process -Name $AppName -ErrorAction SilentlyContinue) {
    throw "$AppName is running. Close it and run this script again."
}

# Mirror the build into place (also removes files left over from older builds).
robocopy $Source $Target /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "Copying files failed (robocopy exit code $LASTEXITCODE)." }

$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut($Shortcut)
$lnk.TargetPath = $Exe
$lnk.WorkingDirectory = $Target
$lnk.IconLocation = "$Exe,0"
$lnk.Description = "Write lens metadata into CR3/DNG files"
$lnk.Save()

$p = Start-Process -FilePath $Exe -ArgumentList "--register" -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "Registering the right-click menu failed; see the app's log file." }

Write-Host "Installed to $Target"
Write-Host "Start Menu shortcut: $Shortcut"
Write-Host "Right-click menu added (Windows 11: under 'Show more options' / Shift+F10)."

exit 0

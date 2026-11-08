# Removes the installed app, its Start Menu shortcut, and the Explorer
# right-click menu entries. Your presets/settings in %APPDATA%\CR3LensTagger are kept.
$ErrorActionPreference = "Stop"
$AppName = "Vintage Lens Tagger"
$Target = Join-Path $env:LOCALAPPDATA "Programs\$AppName"
$Exe = Join-Path $Target "$AppName.exe"
$Shortcut = Join-Path ([Environment]::GetFolderPath("Programs")) "$AppName.lnk"

if (Get-Process -Name $AppName -ErrorAction SilentlyContinue) {
    throw "$AppName is running. Close it and run this script again."
}
if (Test-Path $Exe) {
    Start-Process -FilePath $Exe -ArgumentList "--unregister" -Wait
}
Remove-Item $Shortcut -ErrorAction SilentlyContinue
Remove-Item $Target -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "$AppName uninstalled. Settings in $env:APPDATA\CR3LensTagger were kept."

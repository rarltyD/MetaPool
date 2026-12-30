# Compact the MetaPool WSL virtual disk (ext4.vhdx) so freed space returns to drive C:.
# Run in PowerShell **as administrator**. Stops ALL WSL distributions first (wsl --shutdown):
# close any work running inside WSL before you start.
# Only the MetaPool disk is compacted; its contents are not changed (diskpart "compact vdisk").

$ErrorActionPreference = "Stop"
$identity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "Run this script in PowerShell started as administrator." -ForegroundColor Red
    exit 1
}
$disk = Join-Path $env:LOCALAPPDATA "MetaPool\wsl\Ubuntu-24.04\ext4.vhdx"
if (-not (Test-Path $disk)) { Write-Host "Not found: $disk" -ForegroundColor Red; exit 1 }

function FreeGB { [math]::Round((Get-PSDrive C).Free / 1GB, 1) }
Write-Host "Free on C: before: $(FreeGB) GB"

Write-Host "Stopping WSL (wsl --shutdown)..."
wsl --shutdown
Start-Sleep -Seconds 5

$script = Join-Path $env:TEMP "metapool-compact-vdisk.txt"
@(
    "select vdisk file=`"$disk`"",
    "attach vdisk readonly",
    "compact vdisk",
    "detach vdisk"
) | Out-File -Encoding ascii $script
diskpart /s $script
Remove-Item $script

Write-Host "Free on C: after: $(FreeGB) GB" -ForegroundColor Green
Write-Host "MetaPool will start WSL again by itself when needed."

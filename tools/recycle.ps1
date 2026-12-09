# Send one file or folder to the Recycle Bin. The only allowed way to delete in this repo.
# Usage: powershell -NoProfile -File D:\WakeyWakey\tools\recycle.ps1 -Path "D:\...\item"
param([Parameter(Mandatory = $true)][string]$Path)
$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($Path)) { throw "Refused: empty path" }
if (-not [System.IO.Path]::IsPathRooted($Path)) { throw "Refused: path must be absolute: '$Path'" }
$full = [System.IO.Path]::GetFullPath($Path).TrimEnd('\')

if (-not $full.StartsWith('D:\', [StringComparison]::OrdinalIgnoreCase)) {
    throw "Refused: only paths on D:\ are allowed: '$full'"
}
$blocked = @('D:', 'D:\WakeyWakey', 'D:\WakeyWakey\.git')
foreach ($b in $blocked) {
    if ([string]::Equals($full, $b, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refused: protected path: '$full'"
    }
}
if (-not (Test-Path -LiteralPath $full)) { throw "Refused: does not exist: '$full'" }

Add-Type -AssemblyName Microsoft.VisualBasic
$fs = [Microsoft.VisualBasic.FileIO.FileSystem]
$ui = [Microsoft.VisualBasic.FileIO.UIOption]::OnlyErrorDialogs
$rc = [Microsoft.VisualBasic.FileIO.RecycleOption]::SendToRecycleBin

Write-Output "Sending to Recycle Bin: $full"
if (Test-Path -LiteralPath $full -PathType Container) {
    $fs::DeleteDirectory($full, $ui, $rc)
} else {
    $fs::DeleteFile($full, $ui, $rc)
}
if (Test-Path -LiteralPath $full) { throw "Not removed (cancelled or too large): '$full'" }
Write-Output "Done: in the Recycle Bin."

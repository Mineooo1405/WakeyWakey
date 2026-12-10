# Point every python / uv / pytest / pnpm run at D:\ (AGENTS.md section 0).
# Dot-source this before running anything:
#   . D:\WakeyWakey\tools\env.ps1
# If that is refused with "running scripts is disabled on this system", set the
# process policy first (it does not change the machine policy):
#   $env:PSExecutionPolicyPreference = 'Bypass'; . D:\WakeyWakey\tools\env.ps1
$root = 'D:\WakeyWakey'
$tmp = Join-Path $root '.tmp'
$uvPython = 'D:\uv\python'
$uvCache = 'D:\uv\cache'
$pnpmStore = 'D:\pnpm\store'

Write-Output "wakey env: cwd=$((Get-Location).Path)"
Write-Output "  TEMP/TMP              -> $tmp"
Write-Output "  UV_PYTHON_INSTALL_DIR -> $uvPython"
Write-Output "  UV_CACHE_DIR          -> $uvCache"
Write-Output "  npm_config_store_dir  -> $pnpmStore"
foreach ($dir in @($tmp, $uvPython, $uvCache, $pnpmStore)) {
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
}

$env:TEMP = $tmp
$env:TMP = $tmp
$env:UV_PYTHON_INSTALL_DIR = $uvPython
$env:UV_CACHE_DIR = $uvCache
# pnpm reads npm_config_store_dir; DSH_PNPM_STORE_DIR mirrors it for the plugin.
$env:npm_config_store_dir = $pnpmStore
$env:PNPM_STORE_DIR = $pnpmStore

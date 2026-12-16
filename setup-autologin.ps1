# One-time setup for automatic sign-in: downloads and builds the "Automatic Purdue sign-in"
# extension (github.com/pmxi/purdue-sso) into autologin/, then opens its settings page in the
# bridge's browser so you can enter your details. The bridge loads it automatically afterwards.
#   .\setup-autologin.ps1            -> install or update, then open settings
#   .\setup-autologin.ps1 -NoSettings -> only install or update the extension
param([switch]$NoSettings)
$ErrorActionPreference = "Stop"
$dir = Join-Path $PSScriptRoot "autologin\purdue-sso"

if (Test-Path "$dir\.git") {
    git -C $dir pull --ff-only
} else {
    git clone --depth 1 https://github.com/pmxi/purdue-sso.git $dir
}
Push-Location $dir
try { npm run build:chrome } finally { Pop-Location }
if ($NoSettings) { exit }

# The browser profile can only be open once: stop a running bridge from this folder first.
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*$PSScriptRoot\bridge.py*" } |
    ForEach-Object { Write-Host "Stopping the running bridge (process $($_.ProcessId))"; taskkill /PID $_.ProcessId /T /F | Out-Null }

python "$PSScriptRoot\autologin_setup.py"
Write-Host "Done. The bridge now signs in with the extension; set GE_EMAIL to your Purdue email if Google asks which account."

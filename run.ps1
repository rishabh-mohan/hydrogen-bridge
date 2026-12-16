# Start the Gemini Enterprise bridge (if needed) and open OpenCode on a project.
# Signs in by itself when PURDUE_USER / PURDUE_PASS / TOTP_SECRET are set (see README); otherwise a browser
# window opens when you need to sign in, and closes itself once you have.
#   hydrogen-manual                        -> OpenCode in the current folder
#   hydrogen-manual C:\path\to\project     -> OpenCode in that folder
#   hydrogen-manual -BridgeOnly            -> just run the bridge (for other tools)
#   hydrogen-manual -ShowBrowser           -> keep the bridge's browser window visible the whole time
#   hydrogen-manual -Model gemini-4-neon -> start OpenCode on Neon (switch any time with /models)
#   hydrogen-manual -BridgeOnly -Detach    -> start the bridge in the background and return (used by opencode-t3.cmd)
param(
    [string]$Project = (Get-Location).Path,
    [switch]$BridgeOnly,
    [switch]$Detach,
    [switch]$ShowBrowser,
    [string]$Model = "gemini-4-hydrogen",
    [int]$Port = 8766,
    # How long -Detach waits for the bridge before returning; it keeps starting (or waiting for sign-in) after.
    [int]$DetachWaitSeconds = 15
)

$base = "http://127.0.0.1:$Port/v1"
function Test-Bridge { try { Invoke-RestMethod "$base/models" -TimeoutSec 2 | Out-Null; $true } catch { $false } }

$bridge = $null
# A bridge from this folder that is still launching: wait for it rather than start a second one,
# which would fail on the locked browser profile.
$launching = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*$PSScriptRoot\bridge.py*" } | Select-Object -First 1
if (Test-Bridge) {
    Write-Host "Bridge already running at $base"
} else {
    if ($launching) {
        $bridge = Get-Process -Id $launching.ProcessId -ErrorAction SilentlyContinue
        Write-Host "Bridge is already starting (process $($launching.ProcessId))..."
    } else {
        $env:PORT = "$Port"; $env:MODEL = $Model
        $env:HEADLESS = if ($ShowBrowser) { "" } else { "1" }
        $bridge = Start-Process python -ArgumentList "-u", "`"$PSScriptRoot\bridge.py`"" -PassThru -WindowStyle Hidden `
            -RedirectStandardOutput "$PSScriptRoot\bridge.log" -RedirectStandardError "$PSScriptRoot\bridge.err.log"
        Write-Host "Starting bridge... signs in automatically if set up; if a browser window opens, sign in there."
    }
    # The server answers within seconds; sign-in continues in the background and chats wait for it.
    $deadline = (Get-Date).AddSeconds($(if ($Detach) { $DetachWaitSeconds } else { 120 }))
    while (-not (Test-Bridge)) {
        if ($bridge -and $bridge.HasExited) {
            Write-Error "Bridge failed to start. See $PSScriptRoot\bridge.err.log"; exit 1
        }
        if ((Get-Date) -gt $deadline) {
            if ($Detach) { Write-Host "Bridge still starting; continuing."; exit }
            Write-Error "Bridge failed to start. See $PSScriptRoot\bridge.err.log"; exit 1
        }
        Start-Sleep -Milliseconds 500
    }
    Write-Host "Bridge ready at $base"
}
if ($Detach) { exit }

if ($BridgeOnly) {
    Write-Host "Base URL: $base   API key: x   Model: $Model"
    if ($bridge) { Write-Host "Press Ctrl+C to stop."; Wait-Process -Id $bridge.Id }
    exit
}

# OpenCode is a Node package; make sure node and global npm bins are reachable.
$env:Path = "C:\Program Files\nodejs;$env:APPDATA\npm;$env:Path"
$env:OPENCODE_CONFIG = "$PSScriptRoot\opencode.json"
$env:HYDROGEN_PORT = "$Port"  # opencode.json reads the bridge port from this

Push-Location $Project
try {
    opencode --model "hydrogen/$Model"
} finally {
    Pop-Location
    if ($bridge -and -not $bridge.HasExited) { Stop-Process -Id $bridge.Id }
}

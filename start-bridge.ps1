# Starts the bridge headless in the background, e.g. from a "Hydrogen Bridge" scheduled task that runs at logon.
# With PURDUE_USER / PURDUE_PASS / TOTP_SECRET set (bridge.env or BRIDGE_ENV_FILE) it signs itself back in
# whenever the session expires, so it can run unattended.
# Exits right away if a bridge is already listening, so it never starts a second copy.
param([int]$Port = $(if ($env:HYDROGEN_PORT) { [int]$env:HYDROGEN_PORT } else { 8766 }))
if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) { exit 0 }

$env:HEADLESS = "1"
$env:PORT = "$Port"
$py = (Get-Command python -ErrorAction Stop).Source
$p = Start-Process $py -ArgumentList "-u", "`"$PSScriptRoot\bridge.py`"" -WorkingDirectory $PSScriptRoot `
    -WindowStyle Hidden -PassThru -Wait `
    -RedirectStandardOutput "$PSScriptRoot\bridge.log" -RedirectStandardError "$PSScriptRoot\bridge.err.log"
# A non-zero exit lets Task Scheduler restart it (see the task's restart settings).
exit $p.ExitCode

#!/usr/bin/env bash
# Installs the proxy as a macOS launchd agent, runs it, and waits for the
# one-time Gemini Enterprise login in the Chrome window it opens.
#
#   ./install.sh                     # Purdue's Gemini Enterprise
#   ./install.sh '<your GE URL>'     # any Gemini Enterprise app: the browser URL
#                                    # containing /u/0/<location>/home/cid/<id>
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="${GE_LABEL:-local.gemini-enterprise-proxy}"
PORT="${GE_PROXY_PORT:-8788}"
GE_URL="${1:-https://vertexaisearch.cloud.google.com/u/0/us/home/cid/3d214ebb-d244-423a-a021-61b49b8b5f09}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

die() { echo "install: $*" >&2; exit 1; }

[[ "$(uname)" == Darwin ]] || die "this installer is macOS-only. Elsewhere run 'GE_URL=... npm start' under your own service manager."
[[ "$GE_URL" =~ /u/[0-9]+/[a-z0-9-]+/home/cid/[0-9a-f-]+ ]] || die "GE URL must look like https://vertexaisearch.cloud.google.com/u/0/us/home/cid/<id>"
[[ -d "/Applications/Google Chrome.app" ]] || die "Google Chrome is required (the proxy drives a dedicated Chrome profile)."
NODE="$(command -v node)" || die "Node.js 20+ is required."
[[ "$("$NODE" -p 'process.versions.node.split(".")[0]')" -ge 20 ]] || die "Node.js 20+ is required (found $("$NODE" -v))."
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1 && ! launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  die "port $PORT is in use. Rerun with GE_PROXY_PORT=<free port> ./install.sh"
fi

cd "$DIR"
npm ci --no-audit --no-fund
npm test

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
  <dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key>
    <array><string>$NODE</string><string>$DIR/src/server.mjs</string></array>
    <key>WorkingDirectory</key><string>$DIR</string>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>$DIR/proxy.log</string>
    <key>StandardErrorPath</key><string>$DIR/proxy.log</string>
    <key>EnvironmentVariables</key>
    <dict>
      <key>PATH</key><string>$(dirname "$NODE"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
      <key>GE_PROXY_PORT</key><string>$PORT</string>
      <key>GE_URL</key><string>$GE_URL</string>
    </dict>
  </dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

echo
echo ">>> If a Chrome window opens on Gemini Enterprise, log in there (school SSO)."
echo ">>> Waiting up to 10 minutes for the proxy to come up on http://127.0.0.1:$PORT ..."
for _ in $(seq 1 300); do
  if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    echo "Proxy is up. Models:"
    curl -fsS "http://127.0.0.1:$PORT/v1/models" | "$NODE" -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>JSON.parse(s).data.forEach(m=>console.log("  "+m.id+"  ("+m.name+")")))'
    exit 0
  fi
  sleep 2
done
die "proxy did not come up. See $DIR/proxy.log"

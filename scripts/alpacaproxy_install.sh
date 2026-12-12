#!/bin/bash
# Sample Script I use to install a background service for
# my alapcaproxy.py code on macOS
# This sets up a LaunchAgent plist for the service and ensures it runs at load
# It also configures environment variables and program arguments for the service

service=local.alpacaproxy
plist="$HOME/Library/LaunchAgents/$service.plist"
domain="gui/$(id -u)"

if [ "$1" = "list" ]; then
  launchctl list | grep 'local\.' | grep --color=always -E "$service|\$"

elif [ "$1" = "restart" ]; then
  launchctl kickstart -k "$domain/$service"
  launchctl list | grep 'local\.' | grep --color=always -E "$service|\$"

elif [ "$1" = "uninstall" ]; then
  # stop the job, then wait for it to leave the domain so a later
  # bootstrap can't race a terminating job or a KeepAlive respawn
  launchctl bootout "$domain/$service" 2>/dev/null || true
  i=0
  while launchctl print "$domain/$service" >/dev/null 2>&1 && [ "$i" -lt 50 ]; do
    sleep 0.1
    i=$((i + 1))
  done
  rm -f "$plist"
  rm -rf "$HOME/.local/share/alpacaproxy"
  rm -f "/tmp/${service}.log"
  launchctl list | grep 'local\.' | grep --color=always -E "$service|\$"

elif [ "$1" = "log" ]; then
  cat "/tmp/${service}.log"

elif [ "$1" = "install" ]; then
  # uninstall any prior version first (same teardown as above)
  launchctl bootout "$domain/$service" 2>/dev/null || true
  i=0
  while launchctl print "$domain/$service" >/dev/null 2>&1 && [ "$i" -lt 50 ]; do
    sleep 0.1
    i=$((i + 1))
  done
  rm -f "$plist"
  rm -rf "$HOME/.local/share/alpacaproxy"
  rm -f "/tmp/${service}.log"

  mkdir -p "$HOME/.local/share/alpacaproxy"
  cp alpacaproxy.py "$HOME/.local/share/alpacaproxy"
  cat <<EOF > "$plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${service}</string>
    <key>StandardOutPath</key>
    <string>/tmp/${service}.log</string>
    <key>StandardErrorPath</key>
    <string>/tmp/${service}.log</string>
    <key>WorkingDirectory</key>
    <string>${HOME}/.local/share/alpacaproxy</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin</string>
        <key>PYTHONDONTWRITEBYTECODE</key>
        <string>1</string>
    </dict>
    <key>ProgramArguments</key>
    <array>
        <string>$HOME/.local/bin/uv</string>
        <string>run</string>
        <string>--with</string>
        <string>httpx</string>
        <string>alpacaproxy.py</string>
    </array>
</dict>
</plist>
EOF
  cat "$plist"
  plutil -lint "$plist"
  launchctl bootstrap "$domain" "$plist"
  launchctl list | grep 'local\.' | grep --color=always -E "$service|\$"
else
  echo 'accepts: list restart uninstall install log'
fi

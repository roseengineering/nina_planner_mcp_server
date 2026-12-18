#!/bin/bash
# Sample Script I use to install a background service for
# OpenCode on macOS
# This sets up a LaunchAgent plist for the service and ensures it runs at load
# It also configures environment variables and program arguments for the service
# WorkingDirectory sets where /new starts a new session
# Run this script in the directory where you want the service to use as its working directory

service=local.opencode
plist="$HOME/Library/LaunchAgents/$service.plist"
domain="gui/$(id -u)"

list_services() {
  launchctl list | grep 'local\.' | grep --color=always -E "$service|\$"
}

stop_service() {
  # stop the job, then wait for it to leave the domain so a later
  # bootstrap can't race a terminating job or a KeepAlive respawn
  launchctl bootout "$domain/$service" 2>/dev/null || true
  i=0
  while launchctl print "$domain/$service" >/dev/null 2>&1 && [ "$i" -lt 50 ]; do
    sleep 0.1
    i=$((i + 1))
  done
}

remove_service() {
  stop_service
  rm -f "$plist"
  rm -f "/tmp/${service}.log"
}

if [ "$1" = "list" ]; then
  list_services

elif [ "$1" = "restart" ]; then
  cat "$plist"
  launchctl kickstart -k "$domain/$service"
  list_services

elif [ "$1" = "uninstall" ]; then
  remove_service
  list_services

elif [ "$1" = "log" ]; then
  cat "/tmp/${service}.log"

elif [ "$1" = "install" ]; then
  # uninstall any prior version first
  remove_service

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
    <string>$(pwd)</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin</string>
        <key>NPM_CONFIG_USERCONFIG</key>
        <string>$HOME/.config/npm/npmrc</string>
        <key>OPENCODE_SERVER_PASSWORD</key>
        <string>passw0rd</string>
        <key>PYTHONDONTWRITEBYTECODE</key>
        <string>1</string>
    </dict>
    <key>ProgramArguments</key>
    <array>
        <string>$HOME/.local/bin/opencode</string>
        <string>serve</string>
        <string>--port</string>
        <string>4096</string>
    </array>
</dict>
</plist>
EOF
  cat "$plist"
  plutil -lint "$plist"
  launchctl bootstrap "$domain" "$plist"
  list_services
else
  echo 'accepts: list restart uninstall install log'
fi

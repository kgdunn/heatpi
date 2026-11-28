#!/bin/bash
# Pull the latest code from GitHub, then restart only the services whose code changed.
# Web pages (web/) and cron scripts need no restart: they are read fresh each time.
set -e
cd "$(dirname "$0")"

# A file can feed several services (the P1 logger runs once per meter); a service not installed is skipped.
declare -A SERVICE=([p1_logger.py]="p1-logger p1-logger-bnb" [loudness_logger.py]=loudness-logger
                    [room_logger.py]=room-logger [evohome_logger.py]=evohome-logger
                    [dashboard.py]=dashboard
                    [balance.py]=dashboard [house.py]=dashboard [rooms.py]=dashboard)   # imported by the dashboard

before=$(git rev-parse HEAD)
git pull --ff-only --quiet
changed=$(git diff --name-only "$before" HEAD)
if [ -z "$changed" ]; then echo "Already up to date."; exit 0; fi

git log --oneline "$before..HEAD"
declare -A seen                                  # a service is restarted once, however many of its files changed
for file in $changed; do
  for service in ${SERVICE[$file]}; do
    [ -z "${seen[$service]}" ] || continue
    systemctl cat "$service" >/dev/null 2>&1 || continue
    seen[$service]=1
    if ! systemctl is-active --quiet "$service"; then
      echo "$service is not running, so not restarted: start it with  sudo systemctl start $service"
    elif sudo systemctl restart "$service"; then
      echo "restarted $service"
    else                                         # e.g. the sudo password was not given: say so, loudly
      echo "!! $service was NOT restarted: run  sudo systemctl restart $service"
    fi
  done
  if [[ $file == *.service ]]; then
    echo "$file changed: sudo cp $file /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl restart ${file%.service}"
  fi
done

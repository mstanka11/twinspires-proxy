#!/bin/sh
# Starts the virtual screen, the browser view (VNC + noVNC) and the app.
# The screen and browser view are watched: if one stops, it is started again within a few seconds,
# so "Open browser view" keeps working for as long as the container runs.

export DISPLAY=:99
LOG=/tmp/supervise.log

rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
rm -f /data/profile/SingletonLock /data/profile/SingletonCookie /data/profile/SingletonSocket

if [ "${VNC_PASSWORD:-changeme}" = "changeme" ]; then
  echo "WARNING: VNC_PASSWORD is still 'changeme'. The browser view shows a signed-in TwinSpires account: set a real password." | tee -a $LOG
fi

# keep NAME COMMAND...: run COMMAND, and start it again whenever it stops.
keep() {
  name=$1; shift
  (
    while true; do
      "$@" >>/tmp/$name.log 2>&1
      echo "$(date '+%F %T') $name stopped (exit $?); starting it again" >>$LOG
      sleep 3
    done
  ) &
}

keep xvfb sh -c 'rm -f /tmp/.X99-lock /tmp/.X11-unix/X99; exec Xvfb :99 -screen 0 1280x800x24 -nolisten tcp'
# wait (up to 10 s) for the screen before starting anything that draws on it
i=0; while [ ! -e /tmp/.X11-unix/X99 ] && [ $i -lt 20 ]; do sleep 0.5; i=$((i+1)); done
keep x11vnc x11vnc -display :99 -forever -shared -localhost -rfbport 5900 -passwd "${VNC_PASSWORD:-changeme}" -quiet
keep websockify websockify --web /usr/share/novnc 6080 localhost:5900

echo "screen and browser view started, launching app"
exec python -u -m uvicorn app.main:app --host 0.0.0.0 --port 8080 --timeout-graceful-shutdown 10

#!/bin/bash
# Build and (re)start the fleet page on this host. Run from a copy of the repository.
# FLEET_HOME (default ~/fleet-console) holds fleet.json and fleet.env (SECRET_KEY, ALLOWED_HOSTS,
# the vehicle tokens and BIND="address address"), data/ for the user database
# and debug/ for registration images (see debug.py in the app).
set -euo pipefail
FLEET_HOME=${FLEET_HOME:-$HOME/fleet-console}
cd "$(dirname "$0")/../.."
BIND=$(sed -n 's/^BIND=//p' "$FLEET_HOME/fleet.env" | tr -d '"')
[ -n "$BIND" ] || { echo "set BIND in fleet.env"; exit 1; }
PORTS=()
for a in $BIND; do
  case $a in 0.0.0.0|::|'[::]') echo "refusing to listen on every interface"; exit 1;; esac
  PORTS+=(-p "$a:8096:8096")
done
mkdir -p "$FLEET_HOME/data" "$FLEET_HOME/debug"
docker build -q -t deepgis-fleet:latest -f services/fleet/Dockerfile .
docker rm -f deepgis-fleet 2>/dev/null || true
docker run -d --name deepgis-fleet --restart unless-stopped --memory 384m --cap-drop ALL \
  --security-opt no-new-privileges --read-only --tmpfs /tmp --user "$(id -u):$(id -g)" \
  --env-file "$FLEET_HOME/fleet.env" -v "$FLEET_HOME/data:/data" \
  -v "$FLEET_HOME/fleet.json:/config/fleet.json:ro" -v "$FLEET_HOME/debug:/debug:ro" "${PORTS[@]}" deepgis-fleet:latest

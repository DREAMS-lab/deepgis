# Fleet control page

Status, latest camera pictures and start/stop controls for the field vehicles, for staff accounts.
The code is a normal DeepGIS app, `deepgis_xr/apps/fleet`; this folder runs it alone on a host that can
reach the vehicles. It has no arming, flight or driving commands.

- `fleet.json`: the vehicles (copy `fleet.example.json`). Keep addresses and tokens out of git.
- `fleet.env`: `SECRET_KEY`, `ALLOWED_HOSTS`, `BIND` and the tokens named by `token_env`; mode 600.
- `./run.sh`: build and restart. Add a user with
  `docker exec -it deepgis-fleet django-admin shell` (set `is_staff`).
- Plain HTTP: bind private addresses only, never a public proxy without DeepGIS's staff login in front.

Vehicles are asked only while a page is open: status every 3 s, a picture at most every 2 s.

`debug/manifest.json` with its JPEGs (format in `deepgis_xr/apps/fleet/debug.py`) shows as a panel under the vehicles;
whatever computes them copies the pictures first and the manifest last.

## In the DeepGIS admin console, later
Add `deepgis_xr.apps.fleet` to `INSTALLED_APPS`, include its `urls` and set `FLEET_CONFIG` and
`FLEET_LOGOUT_URL`. The web host must reach the vehicles, and state is per process, so with several
workers either keep this service and proxy to it, or move `live.py` to the shared `live` cache.

Tests: `docker run --rm -v "$PWD:/src:ro" -w /src/services/fleet python:3.12-slim sh -c "pip install -q -r requirements.txt && python -m unittest discover -s tests"`

## Scene inventory (`/inventory/`)

What people know is where: totes in a field experiment, parts of a sculpture, tools in the lab. Code in
`deepgis_xr/apps/inventory`; state is worked out in `state.py` from an append-only list of events (place, join, part,
alter, remove, check), so any past moment can be asked for and phones or vehicles can log without a connection.

- The scene store (`sg_*`) holds what sensors inferred. This holds what people recorded. Compare them; do not merge them.
- A run can be sealed: only its keeper sees its events until someone else has recorded findings, which then cannot change.
  This guards against peeking through the site, not against someone with access to the database file.
- Positions are metres in the scene's own frame; name the map and its version in `frame`.

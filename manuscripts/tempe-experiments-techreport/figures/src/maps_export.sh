#!/bin/bash
# Read-only export of the tables behind the map figures to /tmp/tempe-maps on this host.
set -eu
OUT=/tmp/tempe-maps
mkdir -p "$OUT"
chmod 700 "$OUT"
C=$(docker ps --format '{{.Names}}' | grep -i observations | head -1)
U=$(docker exec "$C" printenv POSTGRES_USER)
DB=$(docker exec "$C" printenv POSTGRES_DB)
RO='-c default_transaction_read_only=on -c statement_timeout=120000'
q() { docker exec -i -e PGOPTIONS="$RO" "$C" psql -U "$U" -d "$DB" -X -q -v ON_ERROR_STOP=1 > "$OUT/$1"; }

q captures.csv <<'SQL'
COPY (SELECT id, session_id, captured_at, gsd_m, ST_Area(footprint::geography)/10000 AS ha,
             (camera_pose->>'pitch')::float AS pitch,
             (summary->'ingest'->>'n_detections')::int AS n_det,
             (summary->'ingest'->>'n_new_entities')::int AS n_new,
             (summary->'ingest'->>'n_matched')::int AS n_matched,
             (summary->'ingest'->>'n_missed')::int AS n_missed,
             ST_AsText(footprint) AS wkt
      FROM sg_capture WHERE taxonomy='urban_v1' ORDER BY captured_at) TO STDOUT WITH CSV HEADER;
SQL

q entities.csv <<'SQL'
COPY (SELECT id, category, ST_X(ST_PointOnSurface(geom)) AS lon, ST_Y(ST_PointOnSurface(geom)) AS lat,
             area_m2, score, p_exists, n_hits, n_misses, first_seen, last_seen,
             array_to_string(posterior, ' ') AS posterior
      FROM sg_entity WHERE taxonomy='urban_v1' AND retired_at IS NULL) TO STDOUT WITH CSV HEADER;
SQL

q snapshots.csv <<'SQL'
COPY (SELECT s.id, s.entity_id, s.capture_id, s.at, s.category, s.p_exists, s.cause,
             array_to_string(s.posterior, ' ') AS posterior
      FROM sg_belief_snapshot s JOIN sg_entity e ON e.id = s.entity_id
      WHERE e.taxonomy='urban_v1' ORDER BY s.entity_id, s.at, s.id) TO STDOUT WITH CSV HEADER;
SQL

q hits.csv <<'SQL'
COPY (SELECT DISTINCT a.entity_id, d.capture_id
      FROM sg_association a JOIN sg_detection d ON d.id = a.detection_id
      JOIN sg_capture c ON c.id = d.capture_id WHERE c.taxonomy='urban_v1') TO STDOUT WITH CSV HEADER;
SQL

q readings.csv <<'SQL'
-- Local east/north metres about the mean camera position; no geographic coordinates leave the database.
COPY (WITH o AS (SELECT avg(ST_X(camera::geometry)) lon0, avg(ST_Y(camera::geometry)) lat0
                 FROM field_readings WHERE camera IS NOT NULL)
      SELECT r.id, (r.captured AT TIME ZONE 'America/Phoenix')::date AS day, r.captured,
             (ST_X(r.camera::geometry)-o.lon0)*111320*cos(radians(o.lat0)) AS e,
             (ST_Y(r.camera::geometry)-o.lat0)*110540 AS n,
             (ST_X(r.target::geometry)-o.lon0)*111320*cos(radians(o.lat0)) AS te,
             (ST_Y(r.target::geometry)-o.lat0)*110540 AS tn,
             r.heading_deg, r.range_m, r.range_valid, r.speed_mps,
             CASE WHEN jsonb_typeof(r.spectrum->'indices'->'nir_red')='number'
                  THEN (r.spectrum->'indices'->>'nir_red')::float END AS nir_red
      FROM field_readings r, o ORDER BY r.captured) TO STDOUT WITH CSV HEADER;
SQL

wc -l "$OUT"/*.csv
echo "== snapshot causes"
cut -d, -f7 "$OUT/snapshots.csv" | sort | uniq -c

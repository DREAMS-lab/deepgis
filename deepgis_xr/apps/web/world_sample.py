"""GET /api/v1/world-sample/: what DeepGIS holds about the world at one robot pose.

A robot (or its twin) sends where it is and gets back seven fields in one reply: air
temperature, wind speed and direction, ground elevation, soil type, geology and the scene
graph around it. Each field says where it came from and whether it holds a value:

    ok        the field has a value
    no_data   the source answered and has nothing here (``reason`` says why)
    error     the source failed or was too slow; ask again later
    skipped   the caller did not ask for the field

Sources:
    temperature, wind   Open-Meteo, current values of the weather model
    elevation           lidar and drone surveys stored on this server (data/topo), else the
                        public 30 m SRTM model (OpenTopoData)
    soil                USDA SSURGO through Soil Data Access (United States only)
    geology             Macrostrat, the most detailed published map at the point
    scene_graph         the scene store: objects within ``radius_m``, nearest first, and the
                        context / contains links between them

Third parties are asked about a rounded position (``UPSTREAM_DECIMALS``), never the robot's
own: about 1 km for weather and 100 m for soil, geology and the public elevation model. The
stored surveys and the scene store are read at the position given. Answers are cached by
that rounded position, so a robot that asks every few metres costs the sources nothing new.

Callers are signed-in users, or services holding a vehicle pose token (``vehicle=<id>`` names
the vehicle for fleet and field tokens), a robot read token or a scene MCP token.
"""

import json
import logging
import math
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timezone

from django.core.cache import caches
from django.http import JsonResponse
from django.views.decorators.http import require_GET

log = logging.getLogger(__name__)

FIELDS = ("temperature", "wind", "elevation", "soil", "geology", "scene_graph")
M_PER_DEG = 111320.0
# Decimal places of latitude and longitude sent to third parties and used as the cache key
UPSTREAM_DECIMALS = {"weather": 2, "soil": 3, "geology": 3, "elevation": 3}
CACHE_SEC = {"weather": 600, "soil": 30 * 86400, "geology": 30 * 86400, "elevation": 30 * 86400}
ERROR_CACHE_SEC = 60          # a failing source is not asked again for this long
UPSTREAM_TIMEOUT_S = 6.0
REPLY_BUDGET_S = 8.0          # fields still being fetched after this are returned as errors
RADIUS_M = (1.0, 500.0)
DEFAULT_RADIUS_M = 30.0
MAX_NODES = 100
DEFAULT_NODES = 20
USER_AGENT = "deepgis-world-sample"

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_CURRENT = "temperature_2m,relative_humidity_2m,surface_pressure,wind_speed_10m,wind_direction_10m,wind_gusts_10m"
MACROSTRAT_URL = "https://macrostrat.org/api/v2/geologic_units/map"
MACROSTRAT_SCALES = ("large", "medium", "small", "tiny")
SDA_URL = "https://sdmdataaccess.sc.egov.usda.gov/Tabular/post.rest"
SRTM_URL = "https://api.opentopodata.org/v1/srtm30m"

_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="world-sample")


# ---- small helpers -------------------------------------------------------------------------------

def _now():
    return datetime.now(timezone.utc)


def _iso(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_json(url, params=None, form=None, timeout=UPSTREAM_TIMEOUT_S):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    data = urllib.parse.urlencode(form).encode() if form else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _rounded(lat, lon, kind):
    n = UPSTREAM_DECIMALS[kind]
    return round(lat, n), round(lon, n)


def _rounding_m(kind):
    """Largest distance between a position and the rounded one a third party is asked about."""
    return round(M_PER_DEG * 10 ** -UPSTREAM_DECIMALS[kind] * math.sqrt(2) / 2)


def no_data(source, reason, **extra):
    return {"status": "no_data", "source": source, "reason": reason, **extra}


def error(source, reason):
    return {"status": "error", "source": source, "reason": reason}


def _cached(kind, lat, lon, fetch):
    """fetch(lat, lon) at the rounded position, kept per kind; a failure is kept for a minute."""
    rlat, rlon = _rounded(lat, lon, kind)
    cache, key = caches["live"], f"world-sample:{kind}:{rlat}:{rlon}"
    hit = cache.get(key)
    if hit is not None:
        return hit
    try:
        out = fetch(rlat, rlon)
        ttl = CACHE_SEC[kind]
    except Exception as exc:  # a source being down must not fail the whole sample
        log.warning("world-sample %s failed: %s", kind, exc)
        out, ttl = {"failed": f"{type(exc).__name__}: {exc}"[:160]}, ERROR_CACHE_SEC
    out["fetched_at"] = _iso(_now())
    cache.set(key, out, ttl)
    return out


# ---- sources -------------------------------------------------------------------------------------

def fetch_weather(lat, lon):
    j = _get_json(OPEN_METEO_URL, {"latitude": lat, "longitude": lon, "current": OPEN_METEO_CURRENT,
                                   "wind_speed_unit": "ms", "timezone": "UTC"})
    cur = j.get("current") or {}
    return {"time": cur.get("time"), "temperature_c": cur.get("temperature_2m"),
            "relative_humidity_pct": cur.get("relative_humidity_2m"), "pressure_hpa": cur.get("surface_pressure"),
            "wind_speed_mps": cur.get("wind_speed_10m"), "wind_from_deg": cur.get("wind_direction_10m"),
            "wind_gust_mps": cur.get("wind_gusts_10m"), "model_elevation_m": j.get("elevation")}


def fetch_geology(lat, lon):
    res = (_get_json(MACROSTRAT_URL, {"lat": lat, "lng": lon}).get("success") or {})
    data = res.get("data") or []
    unit = next((u for s in MACROSTRAT_SCALES for u in data if u.get("scale") == s), None)
    if unit is None:
        return {"unit": None}
    ref = (res.get("refs") or {}).get(str(unit.get("source_id")))
    liths = [x.get("lith") or x.get("name") for x in unit.get("liths") or [] if isinstance(x, dict)]
    return {"unit": unit.get("name"), "lithology": unit.get("lith") or None, "lithologies": [x for x in liths if x],
            "age": [unit.get("b_int_name"), unit.get("t_int_name")], "age_ma": [unit.get("b_int_age"), unit.get("t_int_age")],
            "description": (unit.get("descrip") or "")[:300] or None, "map_scale": unit.get("scale"),
            "map_id": unit.get("map_id"), "reference": (ref or "")[:240] or None}


def _sda(query):
    table = _get_json(SDA_URL, form={"query": query, "format": "JSON+COLUMNNAME"}).get("Table") or []
    head, rows = (table[0], table[1:]) if table else ([], [])
    return [dict(zip(head, r)) for r in rows]


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch_soil(lat, lon):
    at = f"SELECT * FROM SDA_Get_Mukey_from_intersection_with_WktWgs84('point({lon} {lat})')"
    rows = _sda("SELECT mu.mukey, mu.muname, l.areaname, c.cokey, c.compname, c.comppct_r, c.drainagecl, c.hydgrp, "
                "c.taxclname, c.taxorder FROM mapunit mu JOIN legend l ON l.lkey = mu.lkey "
                "LEFT JOIN component c ON c.mukey = mu.mukey AND c.majcompflag = 'Yes' "
                f"WHERE mu.mukey IN ({at}) ORDER BY c.comppct_r DESC")
    if not rows:
        return {"map_unit": None}
    r = rows[0]
    out = {"map_unit": r.get("muname"), "mukey": r.get("mukey"), "survey_area": r.get("areaname"),
           "component": r.get("compname"), "component_pct": _num(r.get("comppct_r")),
           "taxonomy": r.get("taxclname"), "order": r.get("taxorder"), "drainage": r.get("drainagecl"),
           "hydrologic_group": r.get("hydgrp"), "texture": None}
    if r.get("cokey"):
        top = _sda("SELECT TOP 1 ch.hzdept_r, ch.hzdepb_r, ch.sandtotal_r, ch.silttotal_r, ch.claytotal_r, "
                   "(SELECT TOP 1 texdesc FROM chtexturegrp t WHERE t.chkey = ch.chkey AND t.rvindicator = 'Yes') "
                   f"AS texture FROM chorizon ch WHERE ch.cokey = {int(r['cokey'])} ORDER BY ch.hzdept_r ASC")
        if top:
            h = top[0]
            out.update(texture=h.get("texture"), sand_pct=_num(h.get("sandtotal_r")), silt_pct=_num(h.get("silttotal_r")),
                       clay_pct=_num(h.get("claytotal_r")), horizon_cm=[_num(h.get("hzdept_r")), _num(h.get("hzdepb_r"))])
    return out


def fetch_srtm(lat, lon):
    res = (_get_json(SRTM_URL, {"locations": f"{lat},{lon}"}).get("results") or [{}])[0]
    return {"value_m": res.get("elevation")}


# The stored survey files carry no vertical datum. Checked against the public 30 m model on
# 2026-12-05: the three airborne bare-earth models agree with it within 3 m at the points tried, so
# they are used as elevation above sea level. The 2018 and 2019 drone surface models read 23 to 26 m
# lower at every point tried, so they are reported beside the public model's value, not instead of it.
# A survey added to data/topo later is treated the same way until it has been checked and listed here.
SURVEYS_ABOVE_SEA_LEVEL = frozenset({"CA14_Delano_be", "CA12_Lifton_be", "CA09_Whelley_be"})


def stored_survey_elevation(lat, lon):
    """Height at the point from the surveys in data/topo, or None when none covers it. A survey
    checked to be above sea level comes first, then bare-earth models, the finest, the newest."""
    from osgeo import gdal

    from .views import pilot

    found = []
    for info in pilot.topo_index().values():
        w, s, e, n = info["bounds"]
        if not (w <= lon <= e and s <= lat <= n):
            continue
        x, y = pilot._transform(info, True).TransformPoint(lon, lat)[:2]
        src = gdal.Open(info["path"])
        gt = src.GetGeoTransform()
        col, row = int((x - gt[0]) / gt[1]), int((y - gt[3]) / gt[5])
        if not (0 <= col < src.RasterXSize and 0 <= row < src.RasterYSize):
            continue
        band = src.GetRasterBand(1)
        raw = band.ReadRaster(col, row, 1, 1, buf_type=gdal.GDT_Float32)
        value = float(memoryview(raw).cast("f")[0])
        nodata = band.GetNoDataValue()
        if not math.isfinite(value) or value == pilot.TOPO_NODATA or (nodata is not None and value == nodata):
            continue
        checked = info["id"] in SURVEYS_ABOVE_SEA_LEVEL
        bare = "bare-earth" in info["product"]
        found.append(((not checked, not bare, info["res"], -info["year"]), value, info))
    if not found:
        return None
    _, value, info = min(found, key=lambda f: f[0])
    return {"id": info["id"], "value_m": round(value, 2), "source": f"opentopography:{info['id']}",
            "product": info["product"], "resolution_m": info["res"], "collected": info["collected"],
            "doi": info["doi"]}


# ---- fields --------------------------------------------------------------------------------------

def weather_fields(lat, lon):
    w = _cached("weather", lat, lon, fetch_weather)
    if "failed" in w:
        return error("open-meteo", w["failed"]), error("open-meteo", w["failed"])
    when = w.get("time")
    try:
        observed = datetime.strptime(when, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        observed = None
    common = {"source": "open-meteo", "kind": "weather model, current value",
              "observed_at": _iso(observed) if observed else None,
              "age_s": round((_now() - observed).total_seconds()) if observed else None,
              "position_rounded_m": _rounding_m("weather")}
    if w.get("temperature_c") is None:
        temperature = no_data("open-meteo", "the weather model returned no temperature here")
    else:
        temperature = {"status": "ok", "value_c": w["temperature_c"], "height_m": 2,
                       "relative_humidity_pct": w.get("relative_humidity_pct"),
                       "pressure_hpa": w.get("pressure_hpa"), **common}
    if w.get("wind_speed_mps") is None:
        wind = no_data("open-meteo", "the weather model returned no wind here")
    else:
        wind = {"status": "ok", "speed_mps": w["wind_speed_mps"], "from_deg": w.get("wind_from_deg"),
                "gust_mps": w.get("wind_gust_mps"), "height_m": 10, **common}
    return temperature, wind


def elevation_field(lat, lon):
    try:
        survey = stored_survey_elevation(lat, lon)
    except Exception as exc:
        log.warning("world-sample stored surveys failed: %s", exc)
        survey = None
    if survey and survey["id"] in SURVEYS_ABOVE_SEA_LEVEL:
        survey = {k: v for k, v in survey.items() if k != "id"}
        return {"status": "ok", **survey,
                "datum": "above sea level (not recorded in the file; within 3 m of the public model where checked)"}
    e = _cached("elevation", lat, lon, fetch_srtm)
    if "failed" in e:
        out = error("opentopodata:srtm30m", e["failed"])
    elif e.get("value_m") is None:
        out = no_data("opentopodata:srtm30m", "the elevation model has no value here (open water or outside 60S-60N)")
    else:
        out = {"status": "ok", "value_m": e["value_m"], "source": "opentopodata:srtm30m",
               "product": "SRTM surface model", "resolution_m": 30, "datum": "above sea level (EGM96 geoid)",
               "position_rounded_m": _rounding_m("elevation")}
    if survey:
        survey = {k: v for k, v in survey.items() if k != "id"}
        survey["vertical_reference"] = "not recorded in the file and not checked to be above sea level"
        if out["status"] == "ok":
            survey["minus_public_model_m"] = round(survey["value_m"] - out["value_m"], 1)
        out["survey"] = survey
    return out


def soil_field(lat, lon):
    s = _cached("soil", lat, lon, fetch_soil)
    if "failed" in s:
        return error("usda-ssurgo", s["failed"])
    if not s.get("map_unit"):
        return no_data("usda-ssurgo", "no soil survey covers this point (the survey is of the United States)")
    out = {k: v for k, v in s.items() if k != "fetched_at" and v is not None}
    return {"status": "ok", "type": s.get("texture") or s["map_unit"], **out, "source": "usda-ssurgo",
            "position_rounded_m": _rounding_m("soil")}


def geology_field(lat, lon):
    g = _cached("geology", lat, lon, fetch_geology)
    if "failed" in g:
        return error("macrostrat", g["failed"])
    if not g.get("unit"):
        return no_data("macrostrat", "no published geologic map covers this point")
    out = {k: v for k, v in g.items() if k != "fetched_at" and v not in (None, [])}
    return {"status": "ok", **out, "source": "macrostrat", "position_rounded_m": _rounding_m("geology")}


def _bearing_deg(lat, lon, to_lon, to_lat):
    k = math.cos(math.radians(lat))
    return round(math.degrees(math.atan2((to_lon - lon) * k, to_lat - lat)) % 360.0, 1)


def scene_graph_field(lat, lon, radius_m, max_nodes):
    """Objects of the scene store within radius_m, nearest first, with the links among them."""
    source = "deepgis-scene-store"
    from deepgis_xr.apps.scene_store import assess, fusion, mcp
    from deepgis_xr.apps.scene_store.models import Factor

    if not fusion.enabled():
        return no_data(source, "the scene store is not configured on this server")
    try:
        found = mcp.find_entities({"lat": lat, "lon": lon, "radius_m": radius_m, "limit": max_nodes})
        at_point = assess.assess_point(lon, lat)
    except Exception as exc:
        log.exception("world-sample scene graph failed")
        return error(source, f"{type(exc).__name__}: {exc}"[:160])
    looked = at_point.get("looked_at") or {}
    nodes = []
    for e in found["entities"]:
        centre = e.get("centre")
        nodes.append({"id": e["id"], "category": e["category"], "confidence": e["confidence"],
                      "p_exists": e["p_exists"], "area_m2": e["area_m2"], "centre": centre,
                      "distance_m": e.get("distance_m"),
                      "bearing_deg": _bearing_deg(lat, lon, centre[0], centre[1]) if centre else None,
                      "last_seen": e["last_seen"]})
    if not nodes and not looked.get("n_captures"):
        return no_data(source, "no capture covers this point: nothing has looked here yet",
                       radius_m=found["area"]["radius_m"], looked_at=looked)
    ids = [n["id"] for n in nodes]
    links = []
    if len(ids) > 1:
        rows = Factor.objects.filter(entity_ids__overlap=ids, kind__in=("context", "contains"),
                                     superseded_at__isnull=True).values_list("kind", "entity_ids")
        keep = set(ids)
        links = sorted({(kind, tuple(pair)) for kind, pair in rows if set(pair) <= keep})
        links = [{"kind": kind, "entities": list(pair)} for kind, pair in links]
    fused = at_point.get("fused") or {}
    return {"status": "ok", "source": source, "radius_m": found["area"]["radius_m"],
            "n_in_radius": found["n_matched"], "by_category": found["by_category"], "nodes": nodes, "links": links,
            "link_kinds": {"context": "seen next to each other", "contains": "the first lies inside the second"},
            "at_point": {"category": fused.get("category"), "p": fused.get("p"), "no_object": fused.get("no_object")},
            "looked_at": looked}


# ---- the sample ----------------------------------------------------------------------------------

def sample(lat, lon, *, radius_m=DEFAULT_RADIUS_M, max_nodes=DEFAULT_NODES, fields=FIELDS, budget_s=REPLY_BUDGET_S):
    """{field: value} for the fields asked for; the others are 'skipped'. The third-party sources
    are asked side by side while this thread reads the scene store."""
    jobs = {}
    if "temperature" in fields or "wind" in fields:
        jobs["weather"] = _pool.submit(weather_fields, lat, lon)
    if "elevation" in fields:
        jobs["elevation"] = _pool.submit(elevation_field, lat, lon)
    if "soil" in fields:
        jobs["soil"] = _pool.submit(soil_field, lat, lon)
    if "geology" in fields:
        jobs["geology"] = _pool.submit(geology_field, lat, lon)

    deadline = time.monotonic() + budget_s
    out = {name: {"status": "skipped"} for name in FIELDS}
    if "scene_graph" in fields:
        out["scene_graph"] = scene_graph_field(lat, lon, radius_m, max_nodes)

    done = {}
    for name, job in jobs.items():
        try:
            done[name] = job.result(timeout=max(0.0, deadline - time.monotonic()))
        except FutureTimeout:
            done[name] = error(name, "still being fetched; ask again")
        except Exception as exc:
            log.exception("world-sample %s failed", name)
            done[name] = error(name, f"{type(exc).__name__}: {exc}"[:160])

    if "weather" in done:
        pair = done["weather"] if isinstance(done["weather"], tuple) else (done["weather"], done["weather"])
        if "temperature" in fields:
            out["temperature"] = pair[0]
        if "wind" in fields:
            out["wind"] = pair[1]
    for name in ("elevation", "soil", "geology"):
        if name in done:
            out[name] = done[name]
    return out


# ---- the view ------------------------------------------------------------------------------------

def authorized(request):
    """A signed-in user, or a bearer token DeepGIS already knows: a vehicle's, a robot reader's
    or a scene MCP client's."""
    if getattr(request, "user", None) is not None and request.user.is_authenticated:
        return True
    from deepgis_xr.apps.scene_store import mcp

    from .views import vehicles

    token = vehicles.bearer(request)
    if not token:
        return False
    tokens = vehicles.pose_tokens()
    vid = request.GET.get("vehicle")
    if vehicles.token_vehicle(token, tokens) or vehicles.fleet_vehicle(token, vid):
        return True
    if vehicles.read_token_ok(request) or mcp._token_ok(request):
        return True
    return vehicles.field_vehicle(token, vid, tokens) is not None


def _float(q, key, lo, hi, default=None):
    raw = q.get(key)
    if raw in (None, ""):
        return default
    try:
        v = float(raw)
    except ValueError:
        raise ValueError(f"{key} must be a number")
    if not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
    return v


@require_GET
def world_sample(request):
    if not authorized(request):
        return JsonResponse({"status": "error", "error": "Sign in, or send a vehicle, robot read or scene MCP token"},
                            status=401)
    q = request.GET
    try:
        lat = _float(q, "lat", -89.9, 89.9)
        lon = _float(q, "lon", -180.0, 180.0)
        alt = _float(q, "alt", -500.0, 100000.0)
        radius = _float(q, "radius_m", *RADIUS_M, default=DEFAULT_RADIUS_M)
        max_nodes = int(_float(q, "max_nodes", 1, MAX_NODES, default=DEFAULT_NODES))
        if lat is None or lon is None:
            raise ValueError("lat and lon are required")
        wanted = tuple(f.strip() for f in q.get("fields", "").split(",") if f.strip()) or FIELDS
        unknown = [f for f in wanted if f not in FIELDS]
        if unknown:
            raise ValueError(f"unknown field {unknown[0]}; the fields are {', '.join(FIELDS)}")
    except ValueError as exc:
        return JsonResponse({"status": "error", "error": str(exc)}, status=400)
    t0 = time.monotonic()
    fields = sample(lat, lon, radius_m=radius, max_nodes=max_nodes, fields=wanted)
    pose = {"lat": lat, "lon": lon, "radius_m": radius}
    if alt is not None:
        pose["alt_m"] = alt
    return JsonResponse({"status": "ok", "at": _iso(_now()), "pose": pose, "fields": fields,
                         "took_ms": round((time.monotonic() - t0) * 1000)})

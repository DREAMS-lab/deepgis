"""
Lunar crater catalogues for the Moon viewer (craters.py): the craters layer and
the check of SAM 3 crater outlines against the catalogues. Both are public,
read-only and keep nothing.
"""

import json
import math

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .. import craters

CACHE_SEC = 86400
MAX_RADIUS_M = 1500000
MAX_FOOTPRINT_POINTS = 16


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


@require_GET
def pilot_craters(request):
    """GET ?lat=&lon=&radius_m=[&min_km=] -> catalogued craters centred in that circle, largest first."""
    try:
        lat, lon = float(request.GET["lat"]), float(request.GET["lon"])
        radius_m = float(request.GET["radius_m"])
        min_km = float(request.GET.get("min_km") or 0)
    except (KeyError, ValueError):
        return JsonResponse({"error": "lat, lon and radius_m are required"}, status=400)
    if not all(map(math.isfinite, (lat, lon, radius_m, min_km))) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return JsonResponse({"error": "lat or lon is out of range"}, status=400)
    radius_m = min(max(radius_m, 100.0), MAX_RADIUS_M)
    resp = JsonResponse(craters.near(lat, lon, radius_m / 1000, min_km=min(max(min_km, 0.0), 2000.0)))
    resp["Cache-Control"] = f"public, max-age={CACHE_SEC}"
    return resp


@csrf_exempt
@require_POST
def pilot_crater_score(request):
    """POST {footprint: [[lon, lat], ...], detections: [{lon, lat, diameter_km}]} -> recall,
    precision and the found, missed and unmatched craters (craters.score)."""
    try:
        data = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    ring = data.get("footprint") if isinstance(data, dict) else None
    dets = data.get("detections") if isinstance(data, dict) else None
    if (not isinstance(ring, list) or not 3 <= len(ring) <= MAX_FOOTPRINT_POINTS
            or not all(isinstance(p, list) and len(p) == 2 and all(map(_finite, p))
                       and -180 <= p[0] <= 180 and -90 <= p[1] <= 90 for p in ring)):
        return JsonResponse({"error": "footprint must be 3 to 16 [lon, lat] points"}, status=400)
    if not isinstance(dets, list) or len(dets) > craters.MAX_DETECTIONS:
        return JsonResponse({"error": f"detections must be a list of at most {craters.MAX_DETECTIONS}"}, status=400)
    try:
        result = craters.score([d for d in dets if isinstance(d, dict)], ring)
    except ValueError as e:
        return JsonResponse({"error": f"The view cannot be scored: {e}"}, status=400)
    return JsonResponse(result)

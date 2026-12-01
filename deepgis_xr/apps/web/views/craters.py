"""
Lunar crater catalogues for the Moon viewer (craters.py): the craters layer and
the check of crater outlines against the catalogues. Both are public; a check
by a signed-in user that names its model is kept as an accuracy record
(evaluations.py), and /craters/scores/ pools those records per model.
"""

import json
import math

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .. import craters, evaluations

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
    """POST {footprint: [[lon, lat], ...], detections: [{lon, lat, diameter_km}], model?, metres_per_pixel?}
    -> recall, precision and the found, missed and unmatched craters (craters.score). With a model id
    and a signed-in user the view is recorded, and `history` pools that model's records so far."""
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
    model = data.get("model")
    if model is not None and not (isinstance(model, str) and evaluations.MODEL_ID.match(model)):
        return JsonResponse({"error": "model must be a registry id such as sam3"}, status=400)
    mpp = data.get("metres_per_pixel")
    mpp = float(mpp) if _finite(mpp) and 0 < mpp < 1e6 else None
    try:
        result = craters.score([d for d in dets if isinstance(d, dict)], ring)
    except ValueError as e:
        return JsonResponse({"error": f"The view cannot be scored: {e}"}, status=400)
    if model:
        result["recorded"] = False
        if request.user.is_authenticated and (result["catalogued"] or result["detections"]):
            evaluations.record(model, result, ring, metres_per_pixel=mpp, user=request.user)
            result["recorded"] = True
        result["history"] = evaluations.summary(model_id=model)
    return JsonResponse(result)


@require_GET
def pilot_crater_scores(request):
    """GET [?model=&source=viewer|benchmark] -> each model's recall and precision pooled over its records."""
    model = request.GET.get("model") or None
    source = request.GET.get("source") or None
    if model and not evaluations.MODEL_ID.match(model):
        return JsonResponse({"error": "bad model id"}, status=400)
    if source and source not in dict(evaluations.ModelEvaluation.SOURCES):
        return JsonResponse({"error": "source must be viewer or benchmark"}, status=400)
    return JsonResponse({"benchmark": evaluations.CRATER_BENCHMARK,
                         "models": evaluations.summary(model_id=model, source=source)})

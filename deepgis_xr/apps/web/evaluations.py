"""
Accuracy records: each scored view is a ModelEvaluation of a ModelVersion, so a
model's recall and precision accumulate over every check and benchmark run.
"""

import re

from django.db.models import Count, Sum

from deepgis_xr.apps.core.models import ModelEvaluation, ModelVersion

CRATER_BENCHMARK = "moon_crater_catalogues"
MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,99}$")

# Registry ids of the models we know, and how they are run. Others are recorded
# as Mask R-CNN checkpoints of the maskrcnn-rocks registry.
KNOWN = {
    "sam3": ("SAM 3, concept segmentation on the ultralytics service", "sam3"),
}


def model_version(model_id):
    """The ModelVersion row for a registry id ('sam3' or a maskrcnn-rocks checkpoint id), made on first use."""
    description, base = KNOWN.get(model_id, ("Mask R-CNN checkpoint served by maskrcnn-rocks", "maskrcnn_resnet50_fpn"))
    mv, _ = ModelVersion.objects.get_or_create(
        name=model_id, version="registry",
        defaults={"description": description, "base_model": base, "model_path": f"registry:{model_id}",
                  "status": "deployed"})
    return mv


def record(model_id, score, footprint, *, benchmark=CRATER_BENCHMARK, source="viewer", body="moon",
           metres_per_pixel=None, user=None, details=None):
    """Store one scored view (a craters.score result) for this model."""
    extra = {"complete_km": score.get("complete_km"), "bins": score.get("bins", []),
             "match_rule": score.get("match_rule"), "unscored_detections": score.get("unscored_detections")}
    extra.update(details or {})
    return ModelEvaluation.objects.create(
        model_version=model_version(model_id), benchmark=benchmark, source=source, body=body,
        footprint=footprint, metres_per_pixel=metres_per_pixel,
        reference_count=score["catalogued"], reference_found=score["found"],
        detection_count=score["detections"], detection_matched=score["matched"],
        recall=score.get("recall"), precision=score.get("precision"), details=extra,
        created_by=user if user is not None and user.is_authenticated else None)


def summary(benchmark=CRATER_BENCHMARK, model_id=None, source=None):
    """Pooled counts and rates per model version: [{model, views, recall, precision, ...}], best F1 first."""
    qs = ModelEvaluation.objects.filter(benchmark=benchmark)
    if model_id:
        qs = qs.filter(model_version__name=model_id)
    if source:
        qs = qs.filter(source=source)
    rows = qs.values("model_version__name", "source").annotate(
        views=Count("id"), ref=Sum("reference_count"), found=Sum("reference_found"),
        dets=Sum("detection_count"), matched=Sum("detection_matched"))
    out = []
    for r in rows:
        recall = round(r["found"] / r["ref"], 3) if r["ref"] else None
        precision = round(r["matched"] / r["dets"], 3) if r["dets"] else None
        f1 = round(2 * recall * precision / (recall + precision), 3) if recall and precision else None
        out.append({"model": r["model_version__name"], "source": r["source"], "views": r["views"],
                    "catalogued": r["ref"], "found": r["found"], "detections": r["dets"], "matched": r["matched"],
                    "recall": recall, "precision": precision, "f1": f1})
    out.sort(key=lambda r: -(r["f1"] or 0))
    return out

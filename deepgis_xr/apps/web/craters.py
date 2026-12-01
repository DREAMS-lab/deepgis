"""
Lunar crater catalogues: the Moon viewer's craters layer (views/craters.py,
PLANET_LAYERS.craters in hud/actions.js) and the check of crater detections
against them (find_objects on the Moon).

Two published catalogues, centre and rim diameter only (staticfiles/web/geo/craters/README.md):
- LOLA large lunar craters (Head et al. 2010): every crater 20 km and larger, whole Moon.
- LROC craters 5 to 20 km (Povilaitis et al. 2017): the 60 S to 60 N part only; the
  two polar parts of that database are not loaded.
So the record is complete down to 5 km within 60 degrees of the equator and down to
20 km poleward of that. Coordinates are planetocentric degrees, east positive, on
the 1737.4 km sphere; IAU names come from the gazetteer the viewer already uses.
"""

import csv
import json
import math
from functools import lru_cache
from pathlib import Path

import numpy as np
from django.conf import settings
from shapely.geometry import Point, Polygon

MOON_RADIUS_KM = 1737.4
GEO_DIR = Path(settings.BASE_DIR) / "staticfiles" / "web" / "geo"
SOURCES = {
    "lola": {"file": "moon_lola_large_craters.csv", "min_km": 20.0,
             "citation": "LOLA large lunar crater catalogue, craters 20 km and larger: Head et al. (2010), "
                         "Science 329, 1504-1507, doi:10.1126/science.1195050"},
    "lroc": {"file": "moon_lroc_5to20km_craters.csv", "min_km": 5.0,
             "citation": "LROC crater database, craters 5 to 20 km between 60 S and 60 N: Povilaitis et al. (2017), "
                         "Planetary and Space Science, doi:10.1016/j.pss.2017.05.006"},
}
LROC_MAX_ABS_LAT = 60.0
# A gazetteer crater names a catalogued one when their centres are this share of the
# diameter apart at most and the diameters agree within this ratio
NAME_CENTRE_FRACTION = 0.25
NAME_DIAMETER_RATIO = 1.3
# A detection matches a catalogued crater when its centre is within this share of the
# crater's radius and the two diameters agree within this ratio
MATCH_CENTRE_FRACTION = 0.5
MATCH_DIAMETER_RATIO = 1.5
MAX_NEAR = 400
MAX_DETECTIONS = 2000
MAX_LISTED = 300
SCORE_BINS_KM = ((5, 10), (10, 20), (20, 50), (50, None))


def _unit(lon_deg, lat_deg):
    lon, lat = np.radians(lon_deg), np.radians(lat_deg)
    return np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], axis=-1)


def _km(xyz, ref):
    """Great-circle distances in km from the unit vector(s) xyz to ref."""
    return MOON_RADIUS_KM * np.arccos(np.clip(xyz @ ref, -1.0, 1.0))


@lru_cache(maxsize=1)
def catalog():
    lon, lat, diam, src = [], [], [], []
    for key, s in SOURCES.items():
        with open(GEO_DIR / "craters" / s["file"], newline="") as fh:
            rows = csv.reader(fh)
            next(rows)
            for row in rows:
                if len(row) >= 3:
                    lon.append(float(row[0]))
                    lat.append(float(row[1]))
                    diam.append(float(row[2]))
                    src.append(key)
    cat = {"lon": np.array(lon), "lat": np.array(lat), "d": np.array(diam), "src": np.array(src)}
    cat["xyz"] = _unit(cat["lon"], cat["lat"])
    cat["name"] = _names(cat)
    return cat


def _names(cat):
    names = np.full(len(cat["d"]), "", dtype=object)
    try:
        features = json.loads((GEO_DIR / "nomenclature" / "moon.json").read_text(encoding="utf-8"))["features"]
    except (OSError, ValueError, KeyError):
        return names
    best = {}
    for name, lat, lon, diam, kind in features:
        if not str(kind).startswith("Crater") or not diam or diam <= 0:
            continue
        dist = _km(cat["xyz"], _unit(lon, lat))
        ratio = np.maximum(cat["d"] / diam, diam / cat["d"])
        ok = np.flatnonzero((dist <= NAME_CENTRE_FRACTION * diam) & (ratio <= NAME_DIAMETER_RATIO))
        if ok.size:
            i = int(ok[np.argmin(dist[ok])])
            if i not in best or dist[i] < best[i][0]:
                best[i] = (float(dist[i]), name)
    for i, (_, name) in best.items():
        names[i] = name
    return names


def complete_km(max_abs_lat):
    """Smallest diameter the catalogues hold every crater of, for an area reaching this latitude."""
    return SOURCES["lroc"]["min_km"] if max_abs_lat <= LROC_MAX_ABS_LAT else SOURCES["lola"]["min_km"]


def _crater(cat, i, **extra):
    return {"lon": round(float(cat["lon"][i]), 4), "lat": round(float(cat["lat"][i]), 4),
            "diameter_km": round(float(cat["d"][i]), 2), "source": str(cat["src"][i]),
            "name": cat["name"][i], **extra}


def near(lat, lon, radius_km, min_km=0.0, limit=MAX_NEAR):
    """Catalogued craters centred within radius_km of the point, largest first."""
    cat = catalog()
    dist = _km(cat["xyz"], _unit(lon, lat))
    idx = np.flatnonzero((dist <= radius_km) & (cat["d"] >= min_km))
    idx = idx[np.argsort(-cat["d"][idx], kind="stable")]
    reach = abs(lat) + math.degrees(radius_km / MOON_RADIUS_KM)
    return {
        "total": int(idx.size),
        "by_source": {k: int((cat["src"][idx] == k).sum()) for k in SOURCES},
        "complete_km": max(complete_km(reach), min_km),
        "craters": [_crater(cat, i, distance_km=round(float(dist[i]), 2)) for i in idx[:limit]],
        "sources": [s["citation"] for s in SOURCES.values()],
    }


class Footprint:
    """A view footprint on the Moon in a gnomonic plane about its centre, where the
    footprint's edges (great-circle arcs) are straight lines; km near the centre."""

    def __init__(self, ring):
        xyz = _unit(np.array([p[0] for p in ring]), np.array([p[1] for p in ring]))
        c = xyz.sum(axis=0)
        self.c = c / np.linalg.norm(c)
        east = np.cross([0.0, 0.0, 1.0], self.c)
        if np.linalg.norm(east) < 1e-9:
            east = np.array([0.0, 1.0, 0.0])
        self.e = east / np.linalg.norm(east)
        self.n = np.cross(self.c, self.e)
        if (xyz @ self.c).min() < 0.5:
            raise ValueError("footprint is too large")
        self.poly = Polygon(self.project(xyz))
        if not self.poly.is_valid or self.poly.area <= 0:
            raise ValueError("footprint is not a simple polygon")

    def project(self, xyz):
        cos = xyz @ self.c
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.stack([xyz @ self.e / cos, xyz @ self.n / cos], axis=-1) * MOON_RADIUS_KM

    def inside(self, xyz, radius_km):
        """For each point, whether a circle of that radius around it lies within the footprint."""
        cos = xyz @ self.c
        pts = self.project(xyz)
        out = np.zeros(len(pts), dtype=bool)
        for i, ((x, y), r, k) in enumerate(zip(pts, radius_km, cos)):
            if k > 0.5:
                p = Point(x, y)
                out[i] = self.poly.contains(p) and self.poly.exterior.distance(p) >= r
        return out

    def area_km2(self):
        return float(self.poly.area)


def _match(det_xyz, det_d, cat_xyz, cat_d):
    """One-to-one pairs (detection, crater), closest centres first relative to the crater size."""
    if not len(det_d) or not len(cat_d):
        return []
    dist = MOON_RADIUS_KM * np.arccos(np.clip(det_xyz @ cat_xyz.T, -1.0, 1.0))
    rel = dist / (cat_d[None, :] / 2)
    ratio = np.maximum(det_d[:, None] / cat_d[None, :], cat_d[None, :] / det_d[:, None])
    ok = (rel <= MATCH_CENTRE_FRACTION) & (ratio <= MATCH_DIAMETER_RATIO)
    di, ci = np.nonzero(ok)
    pairs, used_d, used_c = [], set(), set()
    for k in np.argsort(rel[di, ci], kind="stable"):
        a, b = int(di[k]), int(ci[k])
        if a not in used_d and b not in used_c:
            used_d.add(a)
            used_c.add(b)
            pairs.append((a, b, float(dist[a, b])))
    return pairs


def _rate(hit, n):
    return round(hit / n, 3) if n else None


def score(detections, ring):
    """Score crater detections inside a view footprint against the catalogues.

    detections: [{lon, lat, diameter_km}]; ring: the footprint, [[lon, lat], ...].
    Only craters the catalogues are complete for count: catalogued craters and
    detections of at least complete_km whose whole rim lies in the footprint.
    """
    fp = Footprint(ring)
    floor = complete_km(max(abs(p[1]) for p in ring))
    cat = catalog()
    near_idx = np.flatnonzero(cat["xyz"] @ fp.c > math.cos(min(math.pi, fp.poly.length / MOON_RADIUS_KM)))
    c_xyz, c_d = cat["xyz"][near_idx], cat["d"][near_idx]
    c_scored = (c_d >= floor) & fp.inside(c_xyz, c_d / 2)

    dets = [d for d in detections[:MAX_DETECTIONS]
            if all(isinstance(d.get(k), (int, float)) and math.isfinite(d[k]) for k in ("lon", "lat", "diameter_km"))
            and d["diameter_km"] > 0 and -90 <= d["lat"] <= 90 and -180 <= d["lon"] <= 180]
    d_xyz = _unit(np.array([d["lon"] for d in dets], dtype=float), np.array([d["lat"] for d in dets], dtype=float))
    d_d = np.array([d["diameter_km"] for d in dets], dtype=float)
    d_scored = (d_d >= floor) & fp.inside(d_xyz.reshape(-1, 3), d_d / 2) if dets else np.zeros(0, dtype=bool)

    pairs = _match(d_xyz.reshape(-1, 3), d_d, c_xyz, c_d)
    det_hit = {a: (b, km) for a, b, km in pairs}
    cat_hit = {b: a for a, b, _ in pairs}
    found = [b for b in np.flatnonzero(c_scored) if b in cat_hit]
    true_dets = [a for a in np.flatnonzero(d_scored) if a in det_hit]

    bins = []
    for lo, hi in SCORE_BINS_KM:
        if hi is not None and hi <= floor:
            continue
        in_c = c_scored & (c_d >= lo) & (c_d < hi if hi else True)
        in_d = d_scored & (d_d >= lo) & (d_d < hi if hi else True)
        n_c, n_d = int(in_c.sum()), int(in_d.sum())
        hit_c = sum(1 for b in np.flatnonzero(in_c) if b in cat_hit)
        hit_d = sum(1 for a in np.flatnonzero(in_d) if a in det_hit)
        if n_c or n_d:
            bins.append({"min_km": max(lo, floor), "max_km": hi, "catalogued": n_c, "found": hit_c,
                         "detections": n_d, "matched": hit_d})

    offsets = [det_hit[a][1] / (c_d[det_hit[a][0]] / 2) for a in true_dets]
    ratios = [d_d[a] / c_d[det_hit[a][0]] for a in true_dets]
    missed = [b for b in np.flatnonzero(c_scored) if b not in cat_hit]
    missed.sort(key=lambda b: -c_d[b])
    false = [a for a in np.flatnonzero(d_scored) if a not in det_hit]
    n_c, n_d = int(c_scored.sum()), int(d_scored.sum())
    precision, recall = _rate(len(true_dets), n_d), _rate(len(found), n_c)
    return {
        "complete_km": floor,
        "area_km2": round(fp.area_km2(), 1),
        "catalogued": n_c,
        "found": len(found),
        "detections": n_d,
        "matched": len(true_dets),
        "unscored_detections": len(dets) - n_d,
        "recall": recall,
        "precision": precision,
        "f1": round(2 * precision * recall / (precision + recall), 3) if precision and recall else None,
        "median_centre_offset": round(float(np.median(offsets)), 3) if offsets else None,
        "median_diameter_ratio": round(float(np.median(ratios)), 3) if ratios else None,
        "bins": bins,
        "found_craters": [_crater(cat, near_idx[b]) for b in found[:MAX_LISTED]],
        "missed_craters": [_crater(cat, near_idx[b]) for b in missed[:MAX_LISTED]],
        "false_detections": [{"lon": round(dets[a]["lon"], 4), "lat": round(dets[a]["lat"], 4),
                              "diameter_km": round(dets[a]["diameter_km"], 2)} for a in false[:MAX_LISTED]],
        "match_rule": {"centre_fraction_of_radius": MATCH_CENTRE_FRACTION, "diameter_ratio": MATCH_DIAMETER_RATIO},
        "sources": [s["citation"] for s in SOURCES.values()],
    }

"""MCP server over the scene-graph store and the lab twins (streamable HTTP, stateless, JSON replies).

    POST /api/v1/mcp     JSON-RPC 2.0: initialize, ping, tools/list, tools/call
    Authorization: Bearer <token>, whose sha256 is listed in SCENE_MCP_TOKENS ("hex,hex")
    or in SCENE_MCP_OPERATOR_TOKENS. Only operator tokens see and may call sim_control, the
    one tool that changes anything (it starts, stops or resets a lab twin's simulator).

The tools wrap the same queries as /webclient/sampler/world/*. Areas are a point and a radius
instead of a bbox, and entities come back as centre points unless outlines are asked for, so
a whole block fits in a model's context.
"""

import hashlib
import hmac
import json
import logging
import math
from datetime import timedelta, timezone as dt_timezone

import numpy as np
from django.conf import settings
from django.contrib.gis.db.models.functions import PointOnSurface
from django.contrib.gis.geos import Polygon
from django.db import connections
from django.db.models import Count, Max, Min
from django.http import HttpResponse, JsonResponse
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt

from deepgis_xr.apps.core.models import Simulation
from deepgis_xr.apps.web import twin_control
from deepgis_xr.apps.web.models import FieldReading

from . import assess, fusion, imagery_watch, layers, priors, sampler, traits, views
from .models import BeliefSnapshot, Capture, Detection, Entity, Factor, Feedback, FieldLink, LayerSample

log = logging.getLogger(__name__)

PROTOCOL_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
SERVER_INFO = {'name': 'deepgis-scene-graph', 'title': 'DeepGIS scene graphs', 'version': '1.0.0'}
ALLOWED_ORIGINS = {'https://deepgis.org', 'https://www.deepgis.org'}
M_PER_DEG = 111320.0
MAX_TEXT = 400_000

INSTRUCTIONS = (
    "DeepGIS world model: objects (entities) fused over time from scene graphs, each built by "
    "segmenting a top-down map capture (SAM 3 and other models) into urban categories. "
    "Find where data exists with world_stats or list_scene_graphs (no location = newest anywhere). "
    "world_summary describes an area, find_entities lists its objects, get_entity explains one "
    "object's evidence, world_changes compares dates, get_scene_graph returns one capture's nodes "
    "and links, trait_map gives per-category statistics and a Gaussian-process map of sizes, "
    "assess_point answers what is at one point and on how much evidence. "
    "field_readings summarises the ground robot's survey (counts and spectra, never where it was), "
    "entity_looks lists the captures that covered one object and whether each found it, "
    "belief_history is that object's stored belief after each capture, and entity_beliefs pages "
    "through every live object's belief. Capture footprints are list_scene_graphs with "
    "include_footprints. Each capture carries its reward: the bits it added, split by whether its "
    "pixels were new to the store. next_view says where a sampling policy would look next and "
    "sampler_pulls what earlier proposals expected and returned. Captures of the same "
    "imagery are one look and count once, however many there are (get_entity's support). "
    "confidence = probability of the category; p_exists = probability the object was "
    "there when last seen (pass at= to find_entities, or read get_entity's now, for the belief "
    "decayed to a date). first_seen and last_seen are imagery dates: each capture records the "
    "imagery it showed and when that was acquired (observed_at), separately from when the view "
    "was taken (captured_at). get_entity's layers hold what Sentinel-2 passes, NAIP aerial "
    "photographs and a lidar survey measured over the object (NDVI series, height): a record "
    "with its own dates, not part of the beliefs. Below the low-confidence threshold the category is 'unknown' and candidates hold "
    "the best guesses. Coordinates are WGS84 [lon, lat] degrees, areas square metres, times UTC. "
    "list_sims and sim_status report the lab's simulation twins (desktop up or down, simulator "
    "running, held, frozen or stopped, and any control job); an operator token also has "
    "sim_control, which describes an action unless confirm is true and then queues it."
)


class ToolError(Exception):
    pass


# ---- arguments ---------------------------------------------------------------------------------

def _float(args, key, default=None, lo=None, hi=None):
    v = args.get(key, default)
    if v is None:
        raise ToolError(f'{key} is required')
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ToolError(f'{key} must be a number')
    if not math.isfinite(v) or (lo is not None and v < lo) or (hi is not None and v > hi):
        raise ToolError(f'{key} must be between {lo} and {hi}')
    return v


def _int(args, key, default, hi):
    return int(min(max(_float(args, key, default), 1), hi))


def _bool(args, key):
    return args.get(key) in (True, 1, 'true', 'True', '1')


def _text(args, key):
    v = args.get(key)
    return str(v).strip() or None if v is not None else None


def _time(args, key):
    raw = _text(args, key)
    if raw is None:
        return None
    t = parse_datetime(raw) or views._day(raw)
    if t is None:
        raise ToolError(f'{key} must be an ISO 8601 time or YYYY[-MM[-DD]]')
    return t if t.tzinfo else t.replace(tzinfo=dt_timezone.utc)


def _area(args, max_deg, default_m):
    """(bbox, area) for the square reaching radius_m each way from lat/lon, kept inside the
    store's ``max_deg`` square-degree limit."""
    lat = _float(args, 'lat', lo=-89.9, hi=89.9)
    lon = _float(args, 'lon', lo=-180, hi=180)
    k = math.cos(math.radians(lat))
    r_max = math.floor(max_deg * M_PER_DEG * math.sqrt(k) / 2 * 0.999)
    r = min(_float(args, 'radius_m', default_m, lo=1), r_max)
    dlat, dlon = r / M_PER_DEG, r / (M_PER_DEG * k)
    area = {'lat': lat, 'lon': lon, 'radius_m': round(r)}
    if r == r_max:
        area['note'] = f'radius limited to {r_max} m here'
    return (lon - dlon, lat - dlat, lon + dlon, lat + dlat), area


# ---- shaping -----------------------------------------------------------------------------------

def _centre(ring):
    if not ring:
        return None
    pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    return [round(sum(p[0] for p in pts) / len(pts), 6), round(sum(p[1] for p in pts) / len(pts), 6)]


def _dist_m(a, b):
    k = math.cos(math.radians((a[1] + b[1]) / 2))
    return math.hypot((a[0] - b[0]) * k, a[1] - b[1]) * M_PER_DEG


def _entity(d, origin=None, polygon=False):
    """An entity_to_dict row without the posterior vector and outline."""
    tax = fusion.taxonomy_by_name(d['taxonomy'])
    ranked = sorted(enumerate(d['posterior']), key=lambda kv: -kv[1])[:3]
    centre = _centre(d['geo_polygon'])
    out = {'id': d['id'], 'category': d['category'], 'confidence': d['score'],
           'candidates': [{'category': tax.name_of(i), 'p': p} for i, p in ranked],
           'p_exists': d['p_exists'], 'area_m2': d['area_m2'], 'centre': centre,
           'first_seen': d['first_seen'], 'last_seen': d['last_seen'],
           'n_hits': d['n_hits'], 'n_misses': d['n_misses'], 'sources': d['sources']}
    if origin and centre:
        out['distance_m'] = round(_dist_m(origin, centre), 1)
    if d.get('retired'):
        out['retired'] = d['retired']
    if polygon:
        out['polygon'] = d['geo_polygon']
    return out


def _counts(rows, key='category'):
    c = {}
    for r in rows:
        c[r[key]] = c.get(r[key], 0) + 1
    return dict(sorted(c.items(), key=lambda kv: -kv[1]))


# ---- tools -------------------------------------------------------------------------------------

def world_stats(args):
    ents = Entity.objects.filter(retired_at__isnull=True)
    span = Capture.objects.aggregate(n=Count('id'), first=Min('captured_at'), last=Max('captured_at'))
    taxonomies = {}
    for name in Capture.objects.values_list('taxonomy', flat=True).distinct():
        try:
            taxonomies[name] = list(fusion.taxonomy_by_name(name).categories)
        except Exception:
            taxonomies[name] = None
    return {
        'n_captures': span['n'],
        'first_capture': span['first'].isoformat() if span['first'] else None,
        'last_capture': span['last'].isoformat() if span['last'] else None,
        'n_entities': ents.count(),
        'entities_by_category': dict(sorted(ents.values_list('category').annotate(n=Count('id')).order_by(),
                                            key=lambda kv: -kv[1])),
        'n_feedback': Feedback.objects.filter(superseded_at__isnull=True).count(),
        'taxonomies': taxonomies,
        'low_confidence': priors.LOW_CONFIDENCE,
        'imagery': fusion.imagery_dates(Capture.objects.all()),
        'detection_models': views.detection_models(),
        'layers': layers.layer_stats(),
        'imagery_checks': imagery_watch.summary(),
    }


def list_scene_graphs(args):
    if args.get('lat') is None and args.get('lon') is None:
        bbox, area = None, None
    else:
        bbox, area = _area(args, views.MAX_CAPTURE_BBOX_DEG, 5000)
    out = views.captures_in(bbox, taxonomy=_text(args, 'taxonomy'), limit=_int(args, 'limit', 10, 100))
    footprints = _bool(args, 'include_footprints')
    for c in out['captures']:
        c['centre'] = _centre(c['footprint'])
        if not footprints:
            c.pop('footprint')
    return {'area': area, **out}


def get_scene_graph(args):
    session_id = _text(args, 'session_id')
    if not session_id:
        raise ToolError('session_id is required (see list_scene_graphs)')
    cap = Capture.objects.filter(session_id=session_id).first()
    if cap is None:
        raise ToolError(f'no stored scene graph {session_id}')
    d = views.capture_detail(cap)
    category = _text(args, 'category')
    dets = [x for x in d['detections'] if not category or category in (x['category'], x['best_guess'])]
    keep = dets[:_int(args, 'max_nodes', 150, views.MAX_CAPTURE_DETECTIONS)]
    polygons = _bool(args, 'include_polygons')
    nodes = []
    for x in keep:
        n = {'id': x['id'], 'entity_id': x['entity_id'], 'category': x['category'], 'best_guess': x['best_guess'],
             'confidence': x['score'], 'area_m2': x['area_m2'], 'centre': _centre(x['geo_polygon'])}
        if polygons:
            n['polygon'] = x['geo_polygon']
        nodes.append(n)
    ids = {n['entity_id'] for n in nodes if n['entity_id']}
    links = [link for link in d['links'] if set(link['entities']) <= ids]
    return {'capture': d['capture'], 'n_nodes': len(dets), 'n_returned': len(nodes),
            'by_category': _counts(dets), 'n_gated': d['n_gated'], 'n_retired': d['n_retired'],
            'nodes': nodes, 'n_links': len(d['links']), 'links': links,
            'link_kinds': {'context': 'two entities seen next to each other',
                           'contains': 'the first entity lies inside the second'}}


def get_entity(args):
    entity_id = int(_float(args, 'entity_id', lo=1))
    e = Entity.objects.filter(id=entity_id).first()
    if e is None:
        raise ToolError(f'no entity {entity_id}')
    d = views.entity_detail(e, include_field=True)
    n = _int(args, 'max_sightings', 20, 500)
    return {'entity': _entity(d['entity'], polygon=_bool(args, 'include_polygon')),
            'now': d.get('now'),
            'n_sightings': len(d['detections']), 'sightings': d['detections'][::-1][:n],
            'n_history': len(d['history']), 'history': d['history'][-10:],
            'feedback': d['feedback'], 'field_readings': d.get('field'),
            'factor_counts': d['factor_counts'], 'support': d['support'], 'layers': d['layers']}


def assess_point(args):
    lat = _float(args, 'lat', lo=-89.9, hi=89.9)
    lon = _float(args, 'lon', lo=-180, hi=180)
    sigma = _float(args, 'sigma_m', lo=assess.MIN_SIGMA_M, hi=assess.MAX_SIGMA_M) \
        if args.get('sigma_m') is not None else None
    taxonomy = _text(args, 'taxonomy') or 'urban_v1'
    try:
        fusion.taxonomy_by_name(taxonomy)
    except Exception:
        raise ToolError(f'unknown taxonomy {taxonomy}')
    return assess.assess_point(lon, lat, at=_time(args, 'at'), taxonomy=taxonomy, sigma_m=sigma)


def world_summary(args):
    bbox, area = _area(args, views.MAX_BBOX_DEG, 300)
    return {'area': area, **fusion.world_summary(bbox, taxonomy=_text(args, 'taxonomy'))}


SORTS = {
    'distance': lambda e: e.get('distance_m', 0),
    'confidence': lambda e: -e['confidence'],
    'uncertain': lambda e: e['confidence'],
    'area': lambda e: -(e['area_m2'] or 0),
    'recent': lambda e: e['last_seen'],
}


def find_entities(args):
    bbox, area = _area(args, views.MAX_BBOX_DEG, 200)
    sort = _text(args, 'sort') or 'distance'
    if sort not in SORTS:
        raise ToolError(f'sort must be one of {", ".join(SORTS)}')
    at = _time(args, 'at')
    rows, _ = fusion.entities_in_bbox(bbox, at=at, taxonomy=_text(args, 'taxonomy'),
                                      min_p_exists=_float(args, 'min_p_exists', 0, 0, 1),
                                      min_score=_float(args, 'min_confidence', 0, 0, 1))
    category = _text(args, 'category')
    origin = [area['lon'], area['lat']]
    polygons = _bool(args, 'include_polygons')
    ents = [_entity(d, origin, polygons) for d in rows if not category or d['category'] == category]
    ents.sort(key=SORTS[sort], reverse=sort == 'recent')
    limit = _int(args, 'limit', 50, 500)
    return {'area': area, 'at': at.isoformat() if at else None, 'n_matched': len(ents),
            'n_returned': min(limit, len(ents)), 'store_limit_reached': len(rows) >= 2000,
            'by_category': _counts(ents), 'entities': ents[:limit]}


def world_changes(args):
    bbox, area = _area(args, views.MAX_BBOX_DEG, 300)
    since = views._day(_text(args, 'since') or '')
    until = views._day(_text(args, 'until') or '') if _text(args, 'until') else None
    if since is None or (_text(args, 'until') and until is None):
        raise ToolError('since (and until, if given) must be YYYY, YYYY-MM or YYYY-MM-DD')
    if until is not None and until <= since:
        raise ToolError('until must be after since')
    limit = _int(args, 'limit', 25, 200)
    basis = _text(args, 'basis') or 'imagery'
    if basis not in ('imagery', 'view'):
        raise ToolError('basis must be imagery or view')
    out = fusion.world_changes(bbox, since, until, taxonomy=_text(args, 'taxonomy'), limit=limit, basis=basis)
    origin = [area['lon'], area['lat']]
    for k in ('appeared', 'gone'):
        out[k]['entities'] = [_entity(d, origin) for d in out[k]['entities']]
    return {'area': area, **out}


def area_histogram(args):
    bbox, area = _area(args, views.MAX_BBOX_DEG, 300)
    rows = Entity.objects.filter(geom__intersects=Polygon.from_bbox(bbox), retired_at__isnull=True,
                                 p_exists__gte=_float(args, 'min_p_exists', 0, 0, 1))
    if _text(args, 'taxonomy'):
        rows = rows.filter(taxonomy=_text(args, 'taxonomy'))
    if _text(args, 'category'):
        rows = rows.filter(category=_text(args, 'category'))
    max_m2 = _float(args, 'max_m2', lo=0.01) if args.get('max_m2') is not None else None
    return {'area': area, 'category': _text(args, 'category'),
            **fusion.area_histogram(rows.values_list('area_m2', flat=True), max_m2=max_m2)}


NOTE_GROUPS = (('hedge or shrub', ('hedge', 'shrub')), ('paved', ('paved', 'pavement')),
               ('wall or fence', ('wall', 'fence')), ('roof or house', ('roof', 'house')),
               ('tree', ('tree',)), ('grass', ('grass',)), ('vehicle', ('vehicle', 'car')),
               ('pool', ('pool',)), ('road', ('road',)))

DAY_SQL = """
SELECT (captured AT TIME ZONE 'America/Phoenix')::date,
       count(*), count(camera), count(target), count(*) FILTER (WHERE range_valid),
       count(*) FILTER (WHERE jsonb_typeof(spectrum->'indices'->'nir_red') = 'number'),
       count(*) FILTER (WHERE jsonb_typeof(spectrum->'indices'->'nir_red') = 'number'
                        AND (spectrum->'indices'->>'nir_red')::float > %s),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (spectrum->'indices'->>'nir_red')::float)
         FILTER (WHERE jsonb_typeof(spectrum->'indices'->'nir_red') = 'number'),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (spectrum->>'integration_ms')::float)
         FILTER (WHERE jsonb_typeof(spectrum->'integration_ms') = 'number'),
       count(*) FILTER (WHERE jsonb_typeof(spectrum->'clipped_pct') = 'number'
                        AND (spectrum->>'clipped_pct')::float > 0)
  FROM field_readings
 WHERE (%s IS NULL OR captured >= %s) AND (%s IS NULL OR captured < %s)
 GROUP BY 1 ORDER BY 1
"""
SOURCE_SQL = """
SELECT coalesce(spectrum->'acquisition'->>'source', ''), count(*)
  FROM field_readings
 WHERE (%s IS NULL OR captured >= %s) AND (%s IS NULL OR captured < %s)
 GROUP BY 1 ORDER BY 2 DESC
"""


def _round(v, n=3):
    return None if v is None else round(float(v), n)


def _reading_window(args):
    """(since, until) as aware datetimes, until exclusive. Both optional."""
    since, until = _time(args, 'since'), _time(args, 'until')
    if until and len(_text(args, 'until') or '') == 10:
        until += timedelta(days=1)
    if since and until and until <= since:
        raise ToolError('until must be after since')
    return since, until


def _median(values, n=3):
    values = [float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(v)]
    return _round(float(np.median(values)), n) if values else None


def _rank_correlation(pairs):
    """Spearman's rank correlation of (a, b) pairs, ties sharing a rank; None under five pairs."""
    if len(pairs) < 5:
        return None

    def ranks(values):
        values = np.asarray(values, dtype=float)
        order = np.argsort(values, kind='stable')
        out = np.empty(len(values))
        out[order] = np.arange(len(values), dtype=float)
        for v in np.unique(values):
            same = values == v
            out[same] = out[same].mean()
        return out

    a, b = ranks([p[0] for p in pairs]), ranks([p[1] for p in pairs])
    if a.std() == 0 or b.std() == 0:
        return None
    return _round(float(np.corrcoef(a, b)[0, 1]))


def _field_views(links):
    """How the registered readings relate to the map: by view, by the surface the keyframe
    shows, that surface against the map's category, and the rover's greenness against the
    overhead sensors' over the same objects."""
    rows = list(links.values_list('entity_id', 'entity__category', 'usable', 'signal'))
    views, patches, surfaces, table, per_entity = {}, {}, {}, {}, {}
    for entity_id, category, usable, signal in rows:
        signal = signal if isinstance(signal, dict) else {}
        view = signal.get('view', 'not set')
        views[view] = views.get(view, 0) + 1
        patch = signal.get('patch', 'keyframe not segmented')
        patches[patch] = patches.get(patch, 0) + 1
        surface = signal.get('surface')
        if surface:
            s = surfaces.setdefault(surface, {'n': 0, 'n_usable_light': 0, 'nir_red': [], 'ndvi': [], 'bands': {},
                                              'reflectance': {}})
            s['n'] += 1
            if (signal.get('sun_deg', 0) >= priors.FIELD_MIN_SUN_DEG
                    and signal.get('sun_sep_deg', 180) >= priors.FIELD_MIN_SUN_SEP_DEG
                    and signal.get('patch', 'one surface') == 'one surface'):
                # a spectrum describes the surface only in daylight, with the sun out of the frame
                # and no sky in the patch, whatever view the rover had of the map's object
                s['n_usable_light'] += 1
                s['nir_red'].append(signal.get('nir_red'))
                s['ndvi'].append(signal.get('ndvi'))
                for kind in ('bands', 'reflectance'):
                    for name, v in (signal.get(kind) or {}).items():
                        s[kind].setdefault(name, []).append(v)
            if view in ('top', 'side'):
                table.setdefault(surface, {})
                table[surface][category] = table[surface].get(category, 0) + 1
        if usable:
            e = per_entity.setdefault(entity_id, {'nir_red': [], 'ndvi': []})
            e['nir_red'].append(signal.get('nir_red'))
            e['ndvi'].append(signal.get('ndvi'))
    by_surface = {}
    for name, s in sorted(surfaces.items(), key=lambda kv: -kv[1]['n']):
        row = {'n': s['n'], 'n_usable_light': s['n_usable_light'], 'nir_red_median': _median(s['nir_red']),
               'band_over_red_median': {b: _median(v) for b, v in sorted(s['bands'].items())}}
        if any(v is not None for v in s['ndvi']):
            row['ndvi_median'] = _median(s['ndvi'])
            row['reflectance_median'] = {b: _median(v) for b, v in sorted(s['reflectance'].items())}
        by_surface[name] = row
    overhead = {}
    samples = (LayerSample.objects.filter(entity_id__in=list(per_entity), scene__layer='ndvi')
               .order_by('scene__observed_at').values_list('entity_id', 'scene__source', 'value'))
    for entity_id, source, value in samples:  # the latest of each source is the one kept
        overhead.setdefault(source, {})[entity_id] = value
    agreement = {'n_entities': len(per_entity),
                 'rover': 'median per object of the readings usable as evidence: nir_red, a ratio of raw '
                          'counts; ndvi where a reference panel was read'}
    for source, values in sorted(overhead.items()):
        for measure in ('nir_red', 'ndvi'):
            pairs = [(m, values[i]) for i, e in per_entity.items() if i in values
                     for m in [_median(e[measure], 6)] if m is not None]
            if pairs:
                agreement[f'{measure}_vs_{source}'] = {'n_entities': len(pairs), 'rank_correlation': _rank_correlation(pairs)}
    return {
        'registered_by_view': dict(sorted(views.items(), key=lambda kv: -kv[1])),
        'views': 'top: beam ended on open ground, the surface the map shows. side: on the flank of something '
                 'the lidar shows standing there. under: on ground beneath a canopy or cover. face: on a '
                 'fence, wall or other thing the map does not show from above. conflict: keyframe and hit '
                 'height disagree. unknown: no hit height and no keyframe label. Only top, side and unknown vote.',
        'registered_by_patch': dict(sorted(patches.items(), key=lambda kv: -kv[1])),
        'patches': "what the keyframe shows inside the spectrometer's patch: one surface, several (mixed), or "
                   'one with sky in it. Only the spectrum of one surface votes.',
        'by_surface': by_surface,
        'surface_by_map_category': {s: dict(sorted(c.items(), key=lambda kv: -kv[1])) for s, c in sorted(table.items())},
        'rover_vs_overhead': agreement,
    }


def field_readings(args):
    """The ground survey as counts. Camera and target coordinates are never selected."""
    since, until = _reading_window(args)
    bounds = (since, since, until, until)
    with connections[FieldReading.objects.db].cursor() as cur:
        cur.execute(DAY_SQL, [priors.FIELD_GREEN_INDEX, *bounds])
        days = cur.fetchall()
        cur.execute(SOURCE_SQL, bounds)
        sources = cur.fetchall()
    by_day = []
    for day, n, n_pos, n_target, n_range, n_index, n_green, nir, integ, n_clip in days:
        by_day.append({
            'day': day.isoformat(), 'n': n, 'n_with_position': n_pos, 'n_with_target': n_target,
            'n_with_range': n_range, 'n_with_index': n_index,
            'green_share': _round(n_green / n_index) if n_index else None,
            'nir_red_median': _round(nir), 'integration_ms_median': _round(integ, 0),
            'clipping_share': _round(n_clip / n_index) if n_index else None,
        })
    notes = {name: 0 for name, _ in NOTE_GROUPS}
    n_notes = 0
    qs = FieldReading.objects.all()
    if since:
        qs = qs.filter(captured__gte=since)
    if until:
        qs = qs.filter(captured__lt=until)
    for analysis in qs.values_list('analysis', flat=True).iterator(chunk_size=500):
        text = analysis.get('image') if isinstance(analysis, dict) else None
        if not isinstance(text, str) or not text.strip():
            continue
        n_notes += 1
        low = text.lower()
        for name, words in NOTE_GROUPS:
            if any(w in low for w in words):
                notes[name] += 1
    links = FieldLink.objects.all()
    if since:
        links = links.filter(observed_at__gte=since)
    if until:
        links = links.filter(observed_at__lt=until)
    linked = {}
    for category, n in links.values_list('entity__category').annotate(n=Count('id')).order_by():
        linked[category] = n
    totals = {k: sum(d[k] for d in by_day) for k in ('n', 'n_with_position', 'n_with_target', 'n_with_range',
                                                     'n_with_index')}
    return {
        **_field_views(links),
        'n_readings': totals.get('n', 0), 'n_with_position': totals.get('n_with_position', 0),
        'n_with_target': totals.get('n_with_target', 0), 'n_with_range': totals.get('n_with_range', 0),
        'n_with_index': totals.get('n_with_index', 0), 'n_image_notes': n_notes,
        'n_registered': sum(linked.values()),
        'green_rule': f'nir_red > {priors.FIELD_GREEN_INDEX}',
        'by_day': by_day, 'acquisition': {name or 'unknown': n for name, n in sources},
        'image_notes': notes, 'registered_by_category': dict(sorted(linked.items(), key=lambda kv: -kv[1])),
        'positions': 'not returned; camera and target coordinates stay in the readings table',
    }


def entity_looks(args):
    """Every capture whose footprint covers an object, and whether that capture found it."""
    e = Entity.objects.filter(id=int(_float(args, 'entity_id', lo=1))).first()
    if e is None:
        raise ToolError(f"no entity {args.get('entity_id')}")
    caps = list(Capture.objects.filter(taxonomy=e.taxonomy, footprint__covers=e.geom.envelope)
                .order_by('captured_at'))
    found = set(Detection.objects.filter(association__entity=e, capture__in=caps)
                .values_list('capture_id', flat=True))
    missed = set(Factor.objects.filter(kind='miss', entity_ids__contains=[e.id], superseded_at__isnull=True,
                                       capture__in=caps).values_list('capture_id', flat=True))
    rows = []
    for c in caps:
        pixels = (e.area_m2 / c.gsd_m ** 2) if e.area_m2 and c.gsd_m else None
        rows.append({
            'session_id': c.session_id, 'captured_at': c.captured_at.isoformat(),
            'imagery': views._imagery_dict(c), 'gsd_m': round(c.gsd_m, 3) if c.gsd_m else None,
            'pixels': round(pixels) if pixels is not None else None,
            'resolvable': pixels is not None and pixels >= priors.MISS_MIN_PIXELS,
            'found': c.id in found, 'missed': c.id in missed,
        })
    return {'entity_id': e.id, 'category': e.category, 'n_captures': len(rows),
            'n_found': sum(r['found'] for r in rows), 'n_missed': sum(r['missed'] for r in rows),
            'captures': rows}


def belief_history(args):
    """The stored belief after each thing that changed it, oldest first, one page at a time."""
    e = Entity.objects.filter(id=int(_float(args, 'entity_id', lo=1))).first()
    if e is None:
        raise ToolError(f"no entity {args.get('entity_id')}")
    qs = BeliefSnapshot.objects.filter(entity=e).select_related('capture').order_by('at', 'id')
    n = qs.count()
    after = int(_float(args, 'after_id', 0, lo=0))
    if after:
        qs = qs.filter(id__gt=after)
    limit = _int(args, 'limit', 50, 200)
    rows = list(qs[:limit])
    more = bool(rows) and BeliefSnapshot.objects.filter(entity=e, id__gt=rows[-1].id).exists()
    return {'entity_id': e.id, 'n': n, 'n_returned': len(rows),
            'next_after_id': rows[-1].id if more else None,
            'history': [{'id': s.id, 'at': s.at.isoformat(), 'category': s.category,
                         'p_exists': round(s.p_exists, 4), 'score': round(max(s.posterior), 4),
                         'cause': s.cause, 'session_id': s.capture.session_id if s.capture_id else None}
                        for s in rows]}


def entity_beliefs(args):
    """Live objects and their beliefs, in id order, so a whole taxonomy can be read a page at a time."""
    taxonomy = _text(args, 'taxonomy')
    after = int(_float(args, 'after_id', 0, lo=0))
    limit = _int(args, 'limit', 200, 500)
    qs = Entity.objects.filter(retired_at__isnull=True)
    if taxonomy:
        try:
            fusion.taxonomy_by_name(taxonomy)
        except Exception:
            raise ToolError(f'unknown taxonomy {taxonomy}')
        qs = qs.filter(taxonomy=taxonomy)
    n = qs.count()
    rows = list(qs.filter(id__gt=after).annotate(pt=PointOnSurface('geom')).order_by('id').defer('geom')[:limit])
    ents = []
    for e in rows:
        pt = e.pt
        post = e.posterior or []
        ranked = sorted(enumerate(post), key=lambda kv: -kv[1])[:3]
        tax = fusion.taxonomy_by_name(e.taxonomy)
        ents.append({
            'id': e.id, 'taxonomy': e.taxonomy, 'category': e.category, 'confidence': round(e.score, 4),
            'candidates': [{'category': tax.name_of(i), 'p': round(float(p), 4)} for i, p in ranked],
            'p_exists': round(e.p_exists, 4),
            'area_m2': round(e.area_m2, 2) if e.area_m2 is not None else None,
            'centre': [round(pt.x, 6), round(pt.y, 6)] if pt else None,
            'n_hits': e.n_hits, 'n_misses': e.n_misses,
            'first_seen': e.first_seen.isoformat(), 'last_seen': e.last_seen.isoformat(),
        })
    return {'taxonomy': taxonomy, 'n_entities': n, 'n_returned': len(ents),
            'next_after_id': ents[-1]['id'] if len(ents) == limit else None, 'entities': ents}


def trait_map(args):
    bbox, area = _area(args, views.MAX_BBOX_DEG, 250)
    trait = _text(args, 'trait') or 'area'
    if trait not in traits.TRAITS:
        raise ToolError(f'trait must be one of {", ".join(traits.TRAITS)}')
    cells = _int(args, 'grid_cells', 24, 48) if args.get('grid_cells') is not None else None
    out = traits.trait_map(bbox, trait=trait, category=_text(args, 'category') or '',
                           taxonomy=_text(args, 'taxonomy') or 'urban_v1',
                           min_p_exists=_float(args, 'min_p_exists', 0.5, 0, 1),
                           grid_cells=cells or traits.GRID_CELLS, with_grid=cells is not None)
    for c in out['categories']:
        c['hist'] = {'bins': c['hist']['bins'], 'log': c['hist']['log']}
    return {'area': area, **out}


def next_view(args):
    """Where a sampling policy would look next, without storing a proposal."""
    bbox = None
    if args.get('lat') is not None or args.get('lon') is not None:
        bbox = list(_area(args, sampler.MAX_BBOX_DEG, 2000)[0])
    taxonomy = _text(args, 'taxonomy') or 'urban_v1'
    try:
        out = sampler.propose(taxonomy, policy=_text(args, 'policy') or 'thompson', bbox=bbox, record=False)
    except ValueError as exc:
        raise ToolError(str(exc))
    out['model'] = sampler.model_summary(taxonomy)
    return out


def sampler_pulls(args):
    return sampler.pulls(_text(args, 'taxonomy') or 'urban_v1', run=_text(args, 'run'),
                         limit=_int(args, 'limit', 50, 500))


# ---- lab twins (Sims list) ---------------------------------------------------------------------

SIM_EFFECTS = {
    'start': 'start the container if it has exited, then the simulator',
    'stop': 'stop the simulator; the desktop stays up and the simulator stays down until started',
    'reset': 'stop and start the simulator: vehicles back at their spawn points, PX4 rebooted',
    'recover': 'restart the container and its sidecars, then the simulator',
}


def _lab_sims():
    return list(Simulation.objects.filter(kind='lab').order_by('position', 'name'))


def _sim_row(sim, states):
    state = states.get(sim.slug) or {}
    return {'slug': sim.slug, 'world': sim.world, 'body': sim.body, 'robots': sim.robots if isinstance(sim.robots, list) else [],
            'desktop': 'up' if sim.status == 'up' else ('down' if sim.status == 'down' else 'unknown'),
            'sim': state.get('sim', 'unknown'), 'detail': state.get('detail', ''),
            'actions': state.get('actions', []), 'job': state.get('job')}


def _lab_sim(args):
    slug = _text(args, 'slug')
    sim = Simulation.objects.filter(slug=slug, kind='lab').first() if slug else None
    if sim is None:
        raise ToolError(f"no lab twin {slug!r}; list_sims names them")
    return sim


def list_sims(args):
    states = twin_control.lab_states()
    return {'control': 'available' if states else 'unavailable',
            'sims': [_sim_row(sim, states) for sim in _lab_sims()]}


def sim_status(args):
    sim = _lab_sim(args)
    out = _sim_row(sim, twin_control.lab_states())
    job_id = _text(args, 'job_id')
    if job_id:
        try:
            job = twin_control.job(job_id)
        except twin_control.ControlError as exc:
            raise ToolError(str(exc))
        if job is None or job['slug'] != sim.slug:
            raise ToolError(f'no job {job_id!r} for {sim.slug}')
        out['job'] = job
    return out


def sim_control(args, client):
    sim = _lab_sim(args)
    action = _text(args, 'action')
    reason = _text(args, 'reason')
    if action not in SIM_EFFECTS:
        raise ToolError('action must be start, stop, reset, or recover')
    if not reason:
        raise ToolError('reason is required; it goes in the audit log')
    current = _sim_row(sim, twin_control.lab_states())
    if action not in current['actions']:
        raise ToolError(f"{action} is not available for {sim.slug} (allowed: {', '.join(current['actions']) or 'none'})")
    if not _bool(args, 'confirm'):
        return {'dry_run': True, 'slug': sim.slug, 'action': action, 'effect': SIM_EFFECTS[action],
                'current': {k: current[k] for k in ('sim', 'detail', 'job')},
                'next': 'call again with confirm: true to run it'}
    try:
        job = twin_control.act(sim.slug, action, by=f'mcp:{client}', reason=reason)
    except twin_control.ControlError as exc:
        raise ToolError(str(exc))
    return {'slug': sim.slug, 'action': action, 'job': job,
            'next': 'poll sim_status with this job_id until the job is done or failed'}


# ---- tool list ---------------------------------------------------------------------------------

def _num(desc):
    return {'type': 'number', 'description': desc}


def _str(desc):
    return {'type': 'string', 'description': desc}


def _flag(desc):
    return {'type': 'boolean', 'description': desc}


LAT = _num('Latitude, WGS84 degrees')
LON = _num('Longitude, WGS84 degrees')
TAXONOMY = _str("Category set, e.g. 'urban_v1' (default: all)")
RADIUS = 'Metres from the point to each side of the square searched'

TOOLS = [
    ('world_stats', 'World model totals',
     'Totals for the whole store: captures, live entities per category, the category sets, the '
     'low-confidence threshold below which an entity is called unknown, the imagery the captures '
     'showed with its acquisition dates, and the fitted chance that a later look finds an object '
     'again (detection_models: per doubling of pixels, per doubling coarser or finer than the '
     'first sighting, and per category, in log-odds). layers lists the remote-sensing record per '
     'source (scenes, dates, samples, entities sampled); imagery_checks says how recently the '
     "basemap's dates were looked up again and which captures show imagery the provider has since "
     'replaced (to_recapture).',
     {}, [], world_stats),
    ('list_scene_graphs', 'List stored scene graphs',
     'Stored scene graphs (one per map capture), newest first, with the time of the view (captured_at), '
     'the imagery shown and its acquisition dates (imagery, observed_at), category counts, centre, '
     'ground resolution (gsd_m) and the smallest object a miss can count for (min_object_m2). reward is '
     'what the capture told the store in bits of category entropy removed, by why each object was in '
     'it: on new_ground, newly_resolvable (too small at every earlier zoom), re_found (on pixels an '
     'earlier capture resolved and found nothing in), a relook at a finer or the same zoom, or '
     'missed. bits_new leaves out what a second try at already-read pixels gave (bits_reread); '
     'ground_ha splits the footprint the same way. Without '
     'lat/lon, lists the newest anywhere: use this to find where data exists.',
     {'lat': LAT, 'lon': LON, 'radius_m': _num(f'{RADIUS} (default 5000, at most ~25 km)'),
      'taxonomy': TAXONOMY, 'limit': _num('At most this many (default 10, max 100)'),
      'include_footprints': _flag('Include each capture footprint polygon')},
     [], list_scene_graphs),
    ('get_scene_graph', 'Get one scene graph',
     "One capture's graph: nodes (detections, highest confidence first, each with the world entity it "
     "was merged into) and links between those entities ('context' = seen together, 'contains' = "
     'first inside second).',
     {'session_id': _str('Capture id from list_scene_graphs'),
      'category': _str('Only nodes of this category or best guess'),
      'max_nodes': _num('At most this many nodes (default 150)'),
      'include_polygons': _flag('Include node outlines as [lon, lat] rings')},
     ['session_id'], get_scene_graph),
    ('world_summary', 'Summarise an area',
     'What the world model holds around a point: counts per category, confidence spread, and what the '
     'unknown objects most likely are.',
     {'lat': LAT, 'lon': LON, 'radius_m': _num(f'{RADIUS} (default 300, at most ~2,500; less at high latitudes)'),
      'taxonomy': TAXONOMY},
     ['lat', 'lon'], world_summary),
    ('find_entities', 'Find objects in an area',
     'Objects around a point with category, confidence, top three candidates, p_exists, area, centre, '
     'distance and sighting counts. Beliefs are as last seen; at= gives them for a date instead '
     '(evidence imaged up to then, decayed to then; today answers "is it still there").',
     {'lat': LAT, 'lon': LON, 'radius_m': _num(f'{RADIUS} (default 200, at most ~2,500; less at high latitudes)'),
      'category': _str("Only this category (e.g. 'pool', 'building', 'unknown')"),
      'min_confidence': _num('Minimum category probability, 0-1'),
      'min_p_exists': _num('Minimum probability the object still exists, 0-1'),
      'at': _str('Beliefs for this date (ISO 8601 or YYYY-MM-DD); default: as last seen'),
      'sort': {'type': 'string', 'enum': list(SORTS), 'description': 'Order (default distance)'},
      'limit': _num('At most this many (default 50, max 500)'),
      'taxonomy': TAXONOMY, 'include_polygons': _flag('Include outlines as [lon, lat] rings')},
     ['lat', 'lon'], find_entities),
    ('get_entity', 'Explain one object',
     "One object's full record: candidates, every sighting (imagery date, when it was viewed, capture, "
     'label, score, area, image ground resolution), the belief as last seen and decayed to now, '
     'belief history, feedback, field readings a ground robot aimed at it, and factor counts. '
     'support lists the looks the belief rests on, one per image: how many captures showed it, '
     'how often the object was found and missed, and what that image says on its own (exists.p, '
     'category). Captures of one image share its mistakes and count once: one_look_p_exists is '
     'the range a single image can give, and only another image, a correction or a field reading '
     'moves the belief beyond it. '
     'layers is the remote-sensing record over the object, one row per source: number of samples, '
     'first and last date, latest value, the value around the imagery date (at_last_seen), min / '
     'median / max, a series (monthly medians [month, value, n] when long) and purity, the share '
     'of the sampled signal that comes from inside the outline (the rest is its surroundings). '
     'Sentinel-2 NDVI is from surface reflectance; NAIP NDVI is from uncalibrated photograph '
     'numbers; lidar height is metres above ground (value = median, p90 = top). Objects too '
     'small for a sensor have no row for it. None of this is in the beliefs.',
     {'entity_id': _num('Entity id'), 'max_sightings': _num('Newest sightings to include (default 20)'),
      'include_polygon': _flag('Include the outline')},
     ['entity_id'], get_entity),
    ('assess_point', 'What is at a point',
     'The fused assessment at one point: what is there and on how much evidence. Stored objects '
     'that cover the point are composed front to back, smallest on top: each counts by weight (the '
     "share of the point's position uncertainty inside its outline) times p_exists, giving its "
     'share of the answer. fused is the resulting category distribution (candidates) and '
     'no_object, the chance that no stored object accounts for the point; fused.category is null '
     'when that is the likeliest. looked_at says how many captures and distinct images cover the '
     'point, so "nothing found" can be told from "never looked". Each object lists its support '
     '(independent looks, times found and missed, corrections). remote_sensing holds the latest '
     'satellite, aerial and lidar values over the object with the largest share; they are a '
     'record, not part of the beliefs. Beliefs are as last seen unless at is given.',
     {'lat': LAT, 'lon': LON,
      'at': _str('Beliefs for this date (ISO 8601 or YYYY-MM-DD); today answers what is likely still there'),
      'sigma_m': _num('How well the point is located, metres 1-sigma (default 2.5, the imagery registration)'),
      'taxonomy': _str("Category set (default 'urban_v1')")},
     ['lat', 'lon'], assess_point),
    ('world_changes', 'What changed in an area',
     'Objects first seen between two dates, and objects missed then that are believed gone. The dates '
     'are imagery acquisition dates by default, so two looks at the same imagery are not a change; '
     "imagery lists what the captures showed and note says when no change on the ground can be read. "
     "basis='view' compares by when the views were taken instead (detector runs). Misses only count "
     'where the capture could resolve the object, weighted by the fitted chance of finding it.',
     {'lat': LAT, 'lon': LON, 'radius_m': _num(f'{RADIUS} (default 300, at most ~2,500; less at high latitudes)'),
      'since': _str('YYYY, YYYY-MM or YYYY-MM-DD (UTC)'), 'until': _str('Same format; default now'),
      'basis': {'type': 'string', 'enum': ['imagery', 'view'], 'description': 'Which clock the dates are on (default imagery)'},
      'limit': _num('Objects listed per side (default 25, max 200)'), 'taxonomy': TAXONOMY},
     ['lat', 'lon', 'since'], world_changes),
    ('area_histogram', 'Object sizes in an area',
     'Histogram of object areas (median over sightings) around a point, with min / p10 / median / mean / '
     'p90 / max.',
     {'lat': LAT, 'lon': LON, 'radius_m': _num(f'{RADIUS} (default 300, at most ~2,500; less at high latitudes)'),
      'category': _str('Only this category'), 'min_p_exists': _num('Minimum p_exists, 0-1'),
      'max_m2': _num('Upper edge of the last bin (default: 99th percentile)'), 'taxonomy': TAXONOMY},
     ['lat', 'lon'], area_histogram),
    ('trait_map', 'Map a trait with a Gaussian process',
     'Statistics of one trait (area, confidence or p_exists) for every category around a point (n, mean, sd, '
     'cv, quantiles; for area also the log10 mean and sd, as areas are near log-normal), and a Gaussian '
     'process fitted to one category over space (exact GP on the GPU, Matern 5/2 + noise, log10 area or '
     'logit): lengthscale_m (how far sizes stay alike), signal_sd vs noise_sd (spatial pattern vs '
     'object-to-object scatter), and on request a grid of the predicted median, its sd and the share '
     'of prior variance explained (0 = no data nearby).',
     {'lat': LAT, 'lon': LON, 'radius_m': _num(f'{RADIUS} (default 250, at most ~2,500; less at high latitudes)'),
      'category': _str("Category to map (e.g. 'house'); default all named categories"),
      'trait': {'type': 'string', 'enum': list(traits.TRAITS), 'description': 'Trait (default area)'},
      'min_p_exists': _num('Minimum p_exists, 0-1 (default 0.5)'),
      'grid_cells': _num('Include the map as a grid this many cells across (max 48; default: no grid)'),
      'taxonomy': _str("Category set (default 'urban_v1')")},
     ['lat', 'lon'], trait_map),
    ('field_readings', 'Summarise the ground survey',
     'What the ground robot recorded, as counts: readings per local day, how many have a position, a '
     'spectrum, a laser range or a laser target, the median NIR/red index, the share that reads as green '
     'vegetation, the median integration time and the share with clipping, where the exposure settings '
     'came from, and how often fixed words appear in the image notes. registered_by_category counts the '
     'readings the store has linked to a world object and registered_by_view how the rover saw it (the '
     'same surface from above, its flank, under a cover, a fence or wall), registered_by_patch whether the '
     "spectrometer's patch held one surface. by_surface groups those readings "
     'by what the keyframe shows under the spectrometer (grass, pavement, hedge, ...): the median NIR/red '
     'index, each band over red (blue, green, three red-edge bands and near infrared, the bands of NAIP '
     'and Sentinel-2), and reflectance and NDVI where a reference panel was read. surface_by_map_category '
     "sets the keyframe's surface against the map's category for the same object, and rover_vs_overhead "
     "is the rank correlation of the rover's greenness with NAIP's and Sentinel-2's NDVI over the objects "
     'both measured. No coordinate, heading or image is returned.',
     {'since': _str('Readings from this time on (ISO 8601 or YYYY-MM-DD)'),
      'until': _str('Readings up to the end of this date')},
     [], field_readings),
    ('entity_looks', 'Which captures covered an object',
     'Every capture whose footprint covers an object, whether the object was large enough to resolve '
     'there, whether the capture found it, and whether the store counted a miss. This is the list behind '
     "an object's found and missed counts.",
     {'entity_id': _num('Entity id')}, ['entity_id'], entity_looks),
    ('belief_history', 'Belief after each change',
     "An object's stored belief after each capture or correction, oldest first: category, confidence, "
     'p_exists, what caused the row, and the capture. Pass after_id from next_after_id for the next page.',
     {'entity_id': _num('Entity id'), 'after_id': _num('Return rows after this snapshot id'),
      'limit': _num('At most this many (default 50, max 200)')},
     ['entity_id'], belief_history),
    ('entity_beliefs', 'Page through every object',
     'Live objects and their beliefs in id order: category, top candidates, p_exists, area, centre, '
     'hits and misses. A page is at most 500, and next_after_id asks for the next one, so a whole '
     'taxonomy can be read. Capture footprints are list_scene_graphs with include_footprints.',
     {'taxonomy': TAXONOMY, 'after_id': _num('Return objects with a higher id'),
      'limit': _num('At most this many (default 200, max 500)')},
     [], entity_beliefs),
    ('next_view', 'Where to look next',
     'The view a sampling policy would capture next: a 100 m cell and a zoom band (gsd_m), with the '
     'category information it expects that earlier captures could not have given (predicted.bits_new), '
     "the shares of its footprint on ground never covered, covered only at a coarser zoom, and already "
     'read at this zoom (predicted.share), and how captures near it did against expectation '
     '(predicted.place). model holds the fitted yield of a capture per zoom band and ground class. '
     'thompson draws from the posterior, so repeated calls differ; greedy takes the best expected '
     'view; uniform is a random cell and band. Nothing is stored. Without lat/lon the area is the '
     'box around the stored captures.',
     {'policy': {'type': 'string', 'enum': list(sampler.POLICIES), 'description': 'Default thompson'},
      'lat': LAT, 'lon': LON, 'radius_m': _num(f'{RADIUS} (default 2000, at most ~6 km)'),
      'taxonomy': _str("Category set (default 'urban_v1')")},
     [], next_view),
    ('sampler_pulls', 'Proposed views and what they returned',
     'Views the sampling policies proposed, newest first, each with what it expected (predicted) and '
     "what its capture returned (realised, from the capture's reward). by_policy compares the "
     'policies: mean predicted and realised bits_new per capture, the error between them, and the '
     'share of first sightings that were on new ground or were re-found on pixels already read.',
     {'run': _str('Only the proposals of this experiment label'), 'taxonomy': _str("Category set (default 'urban_v1')"),
      'limit': _num('At most this many (default 50, max 500)')},
     [], sampler_pulls),
]
TOOL_FNS = {name: fn for name, *_, fn in TOOLS}
TOOL_LIST = [{'name': name, 'title': title, 'description': desc,
              'inputSchema': {'type': 'object', 'properties': props, 'required': req},
              'annotations': {'readOnlyHint': True, 'openWorldHint': False}}
             for name, title, desc, props, req, _ in TOOLS]

SIM_SLUG = _str('Lab twin, e.g. locutus (list_sims names them)')
SIM_TOOLS = [
    ('list_sims', 'Lab simulation twins',
     "The lab's simulation twins in the order of the Sims lists: world, body (earth or moon: which viewer lists it), robots, "
     'whether the desktop is up, the simulator state (running; held = stopped and kept down until '
     'started; frozen = a PX4 clock stopped; partial; stopped; container stopped), the actions '
     'it allows and any control job in progress. control is unavailable when the twin control '
     'service cannot be reached; the simulator fields are then unknown.',
     {}, [], list_sims),
    ('sim_status', 'One lab twin',
     "One twin's row from list_sims; with job_id, that control job's state and the tail of its output.",
     {'slug': SIM_SLUG, 'job_id': _str('A job id that sim_control returned')}, ['slug'], sim_status),
]
OPERATOR_TOOLS = [
    ('sim_control', 'Start, stop or reset a lab twin',
     "Start, stop, reset or recover a lab twin's simulator. start starts the container if it has "
     'exited and then the simulator; stop stops only the simulator (the desktop stays up and it '
     'stays down until started); reset stops and starts it, putting the vehicles back at their '
     'spawn points; recover restarts the container and is offered for few twins. Without '
     'confirm it only says what would happen and the current state. With confirm: true it '
     'queues a job (one per twin at a time) and returns its id; poll sim_status with job_id. '
     'Every request is logged with this client and the reason.',
     {'slug': SIM_SLUG, 'action': {'type': 'string', 'enum': list(SIM_EFFECTS)},
      'reason': _str('Why, for the audit log'), 'confirm': _flag('Run it (default false: describe only)')},
     ['slug', 'action', 'reason'], sim_control),
]
SIM_FNS = {name: fn for name, *_, fn in SIM_TOOLS}
OPERATOR_FNS = {name: fn for name, *_, fn in OPERATOR_TOOLS}
SIM_LIST = [{'name': name, 'title': title, 'description': desc,
             'inputSchema': {'type': 'object', 'properties': props, 'required': req},
             'annotations': {'readOnlyHint': True, 'openWorldHint': False}}
            for name, title, desc, props, req, _ in SIM_TOOLS]
OPERATOR_LIST = [{'name': name, 'title': title, 'description': desc,
                  'inputSchema': {'type': 'object', 'properties': props, 'required': req},
                  'annotations': {'readOnlyHint': False, 'destructiveHint': True,
                                  'idempotentHint': False, 'openWorldHint': True}}
                 for name, title, desc, props, req, _ in OPERATOR_TOOLS]


# ---- JSON-RPC ----------------------------------------------------------------------------------

def _ok(mid, result):
    return {'jsonrpc': '2.0', 'id': mid, 'result': result}


def _err(mid, code, message):
    return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': code, 'message': message}}


def _tool_error(message):
    return {'content': [{'type': 'text', 'text': message}], 'isError': True}


def _reply(out):
    text = json.dumps(out, separators=(',', ':'), default=str)
    if len(text) > MAX_TEXT:
        return _tool_error(f'the answer is {len(text) // 1000} kB; ask for fewer items or a smaller radius')
    return {'content': [{'type': 'text', 'text': text}], 'isError': False}


def _call_sim(name, args, auth):
    args = args if isinstance(args, dict) else {}
    try:
        if name in OPERATOR_FNS:
            return _reply(OPERATOR_FNS[name](args, auth['client']))
        return _reply(SIM_FNS[name](args))
    except ToolError as exc:
        return _tool_error(str(exc))
    except Exception:
        log.exception('mcp tool %s failed', name)
        return _tool_error('internal error; see the deepgis-xr log')


def _call(name, args):
    if not fusion.enabled():
        return _tool_error('the observations database is not configured')
    try:
        out = TOOL_FNS[name](args if isinstance(args, dict) else {})
    except ToolError as exc:
        return _tool_error(str(exc))
    except Exception:
        log.exception('mcp tool %s failed', name)
        return _tool_error('internal error; see the deepgis-xr log')
    return _reply(out)


def _handle(m, auth=None):
    auth = auth or {'scope': 'read', 'client': 'unknown'}
    operator = auth['scope'] == 'operator'
    if isinstance(m, dict) and 'method' not in m and ('result' in m or 'error' in m):
        return None
    if not isinstance(m, dict) or m.get('jsonrpc') != '2.0' or not isinstance(m.get('method'), str):
        return _err(m.get('id') if isinstance(m, dict) else None, -32600, 'invalid request')
    if 'id' not in m:
        return None
    mid, method = m['id'], m['method']
    params = m.get('params') if isinstance(m.get('params'), dict) else {}
    if method == 'initialize':
        asked = params.get('protocolVersion')
        return _ok(mid, {'protocolVersion': asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                         'capabilities': {'tools': {'listChanged': False}},
                         'serverInfo': SERVER_INFO, 'instructions': INSTRUCTIONS})
    if method == 'ping':
        return _ok(mid, {})
    if method == 'tools/list':
        return _ok(mid, {'tools': TOOL_LIST + SIM_LIST + (OPERATOR_LIST if operator else [])})
    if method == 'tools/call':
        name = params.get('name')
        if name in SIM_FNS or (operator and name in OPERATOR_FNS):
            log.info('mcp %s by %s %s', name, auth['client'], json.dumps(params.get('arguments'), default=str)[:300])
            return _ok(mid, _call_sim(name, params.get('arguments') or {}, auth))
        if name not in TOOL_FNS:
            return _err(mid, -32602, f'unknown tool: {name}')
        log.info('mcp %s %s', name, json.dumps(params.get('arguments'), default=str)[:300])
        return _ok(mid, _call(name, params.get('arguments') or {}))
    return _err(mid, -32601, f'method not found: {method}')


def _digests(value):
    return [d.strip() for d in (value or '').split(',') if d.strip()]


def _token_auth(request):
    """{'scope': 'read' | 'operator', 'client': first 8 hex of the token's sha256}, or None."""
    auth = request.headers.get('Authorization', '')
    token = auth[7:].strip() if auth[:7].lower() == 'bearer ' else ''
    if not token:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    client = digest[:8]
    if any(hmac.compare_digest(d, digest) for d in _digests(getattr(settings, 'SCENE_MCP_OPERATOR_TOKENS', ''))):
        return {'scope': 'operator', 'client': client}
    if any(hmac.compare_digest(d, digest) for d in _digests(settings.SCENE_MCP_TOKENS)):
        return {'scope': 'read', 'client': client}
    return None


def _token_ok(request):
    return _token_auth(request) is not None


@csrf_exempt
def mcp_view(request):
    if request.method != 'POST':
        r = HttpResponse(status=405)
        r['Allow'] = 'POST'
        return r
    origin = request.headers.get('Origin')
    if origin and origin not in ALLOWED_ORIGINS:
        return JsonResponse(_err(None, -32000, 'origin not allowed'), status=403)
    auth = _token_auth(request)
    if auth is None:
        return JsonResponse(_err(None, -32001, 'a valid bearer token is required'), status=401)
    try:
        msg = json.loads(request.body)
    except ValueError:
        return JsonResponse(_err(None, -32700, 'parse error'), status=400)
    batch = isinstance(msg, list)
    replies = [r for r in (_handle(m, auth) for m in (msg if batch else [msg])) if r is not None]
    if not replies:
        return HttpResponse(status=202)
    return JsonResponse(replies if batch else replies[0], safe=False)

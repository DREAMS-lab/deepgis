"""Debug images made elsewhere (cross-robot registration), read from settings.FLEET_DEBUG_DIR.

The producer writes manifest.json last: {title, subtitle, captured (unix s), metrics [[name, text]],
images [{id, title, caption}], poses}; image <id> is <id>.jpg beside it. Nothing is computed here.
poses (optional) places the vehicles' cameras in metres: {reference, spread_m, note, assets [{id, name, x (right),
z (ahead), up, heading_deg (clockwise from above), hfov_deg}], points [[x, z, changed 0/1]]}.
"""
import json
import math
import re
from pathlib import Path

from django.conf import settings

IMAGE_ID = re.compile(r'[a-z0-9_-]{1,40}')
MAX_MANIFEST = 64 * 1024


def _num(v, limit=1e5):
    v = float(v)
    if not math.isfinite(v) or abs(v) > limit:
        raise ValueError('number out of range')
    return v


def _poses(d):
    if not d:
        return None
    return {'reference': str(d['reference']), 'spread_m': _num(d.get('spread_m', 0)), 'note': str(d.get('note', '')),
            'assets': [{'id': str(a['id']), 'name': str(a['name']),
                        **{k: _num(a[k]) for k in ('x', 'z', 'up', 'heading_deg', 'hfov_deg')}} for a in d['assets'][:20]],
            'points': [[_num(x), _num(z), int(bool(c))] for x, z, c in d.get('points', [])[:500]]}


def manifest():
    folder = getattr(settings, 'FLEET_DEBUG_DIR', '')
    if not folder:
        return None
    try:
        with open(Path(folder, 'manifest.json'), 'rb') as f:
            raw = f.read(MAX_MANIFEST + 1)
        d = json.loads(raw) if len(raw) <= MAX_MANIFEST else None
        captured = float(d['captured'])
        if not math.isfinite(captured):
            return None
        return {'title': str(d['title']), 'subtitle': str(d.get('subtitle', '')), 'captured': captured,
                'metrics': [[str(a), str(b)] for a, b in d.get('metrics', [])],
                'images': [{k: str(i.get(k, '')) for k in ('id', 'title', 'caption')} for i in d['images']
                           if IMAGE_ID.fullmatch(str(i.get('id', '')))],
                'poses': _poses(d.get('poses'))}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def image(image_id):
    """JPEG bytes of an image the manifest lists, else None."""
    m = manifest()
    if m is None or image_id not in [i['id'] for i in m['images']]:
        return None
    try:
        data = Path(settings.FLEET_DEBUG_DIR, image_id + '.jpg').read_bytes()
    except OSError:
        return None
    return data if data.startswith(b'\xff\xd8\xff') else None

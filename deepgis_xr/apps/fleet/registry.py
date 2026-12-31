"""The fleet's vehicles, read from the JSON file settings.FLEET_CONFIG (see services/fleet/fleet.example.json).

Ids follow the DeepGIS robots registry (views/robots.py): lowercase, hyphenated, one per robot.
Addresses stay in that file, outside git. A vehicle's token is named there by environment variable.
"""
import json
import os
import re
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

VEHICLE_ID = re.compile(r'[a-z0-9-]{1,40}')
_cache = {}


def load(path):
    with open(path) as f:
        rows = json.load(f)['vehicles']
    out = {}
    for row in rows:
        vid = row.get('id', '')
        if not VEHICLE_ID.fullmatch(vid) or vid in out:
            raise ImproperlyConfigured(f'bad or repeated vehicle id {vid!r}')
        for key in ('url', 'video_url'):
            if key in row and urlsplit(row[key]).scheme not in ('http', 'https'):
                raise ImproperlyConfigured(f'{vid}: {key} must be an http(s) address')
        if 'url' not in row or 'adapter' not in row:
            raise ImproperlyConfigured(f'{vid}: url and adapter are required')
        out[vid] = {'name': vid, 'platform': 'other', **row,
                    'token': os.environ.get(row.get('token_env', ''), '')}
    return out


def vehicles():
    path = settings.FLEET_CONFIG
    if path not in _cache:
        _cache[path] = load(path)
    return _cache[path]

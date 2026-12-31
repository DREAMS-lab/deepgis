"""One adapter per kind of on-board control station.

status(vehicle) returns the common form the page shows; act(vehicle, action, value) runs one of the
actions listed in ACTIONS. There is deliberately no arming, mode or motion command here.
"""
import http.cookiejar
import json
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

TIMEOUT = 6
ACTION_TIMEOUT = 50  # stopping a recorder closes its bag first
MAX_JSON = 2_000_000
MAX_JPEG = 3_000_000
LEVELS = {'green': 'ok', 'yellow': 'warn', 'amber': 'warn', 'red': 'bad'}


class VehicleError(Exception):
    """A message fit to show to the operator."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never carry a token to another address


def _call(url, data=None, headers=None, timeout=TIMEOUT, limit=MAX_JSON, jar=None):
    handlers = [_NoRedirect, urllib.request.ProxyHandler({})]
    if jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(jar))
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as r:
            body = r.read(limit + 1)
    except urllib.error.HTTPError as e:
        try:
            text = json.loads(e.read(4096)).get('message', '')
        except (ValueError, AttributeError, OSError):
            text = ''
        raise VehicleError(str(text)[:300] or f'vehicle answered HTTP {e.code}') from e
    except OSError as e:
        raise VehicleError('no answer from the vehicle') from e
    if len(body) > limit:
        raise VehicleError('answer too large')
    return body


def _json(*args, **kwargs):
    try:
        out = json.loads(_call(*args, **kwargs))
    except ValueError as e:
        raise VehicleError('unreadable answer from the vehicle') from e
    if not isinstance(out, dict):
        raise VehicleError('unreadable answer from the vehicle')
    return out


def _item(label, level, text):
    return {'label': label, 'level': level, 'text': text}


class Rover:
    """Earth Rover vehicle control station (Django, DREAMS earth-rover repo)."""
    ACTIONS = {
        'mode': ('standby', 'sensors', 'field'),
        'record': ('start', 'stop'),
    }

    @staticmethod
    def status(v):
        base = v['url'].rstrip('/') + '/api/'
        health = _json(base + 'health/')
        mode = _json(base + 'rover-mode/')
        rec = _json(base + 'recording/status/')
        topics = {t.get('key'): t for t in health.get('topics') or []}
        items = [_item(t.get('label', k), LEVELS.get(t.get('state'), 'off'), t.get('text', ''))
                 for k, t in topics.items()]
        system = health.get('system') or {}
        return {
            'level': LEVELS.get(health.get('overall'), 'off'),
            'mode': mode.get('mode'), 'busy': bool(mode.get('changing')), 'note': mode.get('note') or '',
            'recording': bool(rec.get('recording')), 'armed': None,
            'free_gb': rec.get('free_gb'), 'cpu_pct': system.get('cpu_pct'), 'temp_c': system.get('temp_c'),
            'items': items,
            'alerts': [a.get('text', '') if isinstance(a, dict) else str(a) for a in health.get('alerts') or []][:12],
            'cameras': [{'id': c['id'], 'name': c['name'],
                         'live': (topics.get(c.get('health')) or {}).get('state') in ('green', 'yellow', 'amber')}
                        for c in v.get('cameras', [])],
        }

    @staticmethod
    def frame(v, cam):
        return _call(f"{v['video_url'].rstrip('/')}/snapshot?topic={quote(cam['topic'])}&width=800&height=600",
                     limit=MAX_JPEG, timeout=8)

    @staticmethod
    def act(v, action, value):
        base = v['url'].rstrip('/')
        jar = http.cookiejar.CookieJar()
        _call(base + '/', jar=jar)  # its CSRF cookie
        token = next((c.value for c in jar if c.name == 'csrftoken'), '')
        path = f'/api/rover-mode/set/?{urlencode({"mode": value})}' if action == 'mode' else f'/api/recording/{value}/'
        out = _json(base + path, data=b'', headers={'X-CSRFToken': token}, timeout=ACTION_TIMEOUT, jar=jar)
        if out.get('status') != 'ok':
            raise VehicleError(str(out.get('message', 'refused'))[:300])
        return f'mode change to {value} started' if action == 'mode' else f'recording {value}: ok'


class Uas:
    """UAS control station on the drone's computer (uas-vcs); a bearer token is sent if one is configured."""
    ACTIONS = {
        'sensors': ('start', 'stop'),
        'record': ('start', 'stop'),
    }

    @staticmethod
    def _headers(v):
        return {'X-UAS': '1', **({'Authorization': 'Bearer ' + v['token']} if v['token'] else {})}

    @classmethod
    def status(cls, v):
        s = _json(v['url'].rstrip('/') + '/api/status', headers=cls._headers(v))
        units, fcu, topics = s.get('units') or {}, s.get('fcu') or {}, s.get('topics') or {}
        sensors = units.get('sensors') == 'active'
        recording = units.get('record') in ('active', 'activating')
        left = topics.get('/stereo/left/camera_info') or 0
        events = s.get('mev_s')
        batt = s.get('battery') or {}
        connected = bool(fcu.get('connected'))
        link_on = fcu.get('link') == 'active'
        items = [
            _item('Flight controller', 'ok' if connected else 'bad' if link_on else 'off',
                  f"{fcu.get('mode')}, {fcu.get('landed', 'unknown')}" if connected
                  else 'no heartbeat' if link_on else 'link stopped'),
            _item('Left camera', 'ok' if left > 0 else 'bad' if sensors else 'off',
                  f'{left} Hz' if left > 0 else 'no images' if sensors else 'sensors stopped'),
            _item('Event camera', 'ok' if events is not None else 'warn' if sensors else 'off',
                  f'{events} M events/s' if events is not None else 'no rate reported' if sensors
                  else 'sensors stopped'),
            _item('Battery', 'ok' if batt.get('volts') else 'off',
                  f"{batt['volts']} V" if batt.get('volts') else 'no reading'),
        ]
        levels = [i['level'] for i in items]
        system = s.get('system') or {}
        return {
            'level': next((x for x in ('bad', 'warn', 'ok') if x in levels), 'off'),
            'mode': 'sensors on' if sensors else 'idle', 'busy': False, 'note': '',
            'recording': recording, 'armed': fcu.get('armed') if connected else None,
            'free_gb': system.get('free_gb'), 'cpu_pct': None, 'temp_c': None,
            'items': items, 'alerts': [str(t)[:200] for t in (s.get('statustext') or [])][-5:],
            'cameras': [{'id': c['id'], 'name': c['name'], 'live': sensors} for c in v.get('cameras', [])],
        }

    @classmethod
    def frame(cls, v, cam):
        return _call(f"{v['url'].rstrip('/')}/snapshot/{quote(cam['topic'], safe='')}.jpg", headers=cls._headers(v),
                     limit=MAX_JPEG, timeout=8)

    @classmethod
    def act(cls, v, action, value):
        body = json.dumps({'unit': action, 'op': value, 'name': 'fleet'}).encode()
        out = _json(v['url'].rstrip('/') + '/api/action', data=body, timeout=ACTION_TIMEOUT,
                    headers={**cls._headers(v), 'Content-Type': 'application/json'})
        if not out.get('ok'):
            raise VehicleError(str(out.get('message', 'refused'))[:300])
        return str(out.get('message', 'ok'))[:300]


ADAPTERS = {'rover-vcs': Rover, 'uas-vcs': Uas}

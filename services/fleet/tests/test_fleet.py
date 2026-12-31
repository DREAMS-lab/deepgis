import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'services/fleet'))
for name, path in (('deepgis_xr', ROOT / 'deepgis_xr'), ('deepgis_xr.apps', ROOT / 'deepgis_xr/apps')):
    module = ModuleType(name)  # without running deepgis_xr/__init__.py, which needs celery
    module.__path__ = [str(path)]
    sys.modules[name] = module
tmp = tempfile.mkdtemp()
os.environ.update(SECRET_KEY='test', ALLOWED_HOSTS='testserver', FLEET_DATA=tmp, FLEET_CONFIG=tmp + '/fleet.json',
                  FLEET_DEBUG_DIR=tmp + '/debug',
                  DJANGO_SETTINGS_MODULE='fleet_site.settings', T_TOKEN='good-token')

seen = []
JPEG = b'\xff\xd8\xff' + b'x' * 50


class Fake(BaseHTTPRequestHandler):
    """Both control stations on one port."""
    def log_message(self, *a):
        pass

    def reply(self, code, body, headers=()):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split('?')[0]
        seen.append(('GET', self.path))
        if p == '/api/status' or p == '/snapshot/left.jpg':
            if self.headers.get('Authorization') != 'Bearer good-token':
                return self.reply(401, b'log in first')
            if p != '/api/status':
                return self.reply(200, JPEG)
            return self.reply(200, {'units': {'sensors': 'active'}, 'fcu': {'link': 'inactive', 'connected': False},
                                    'topics': {'/stereo/left/camera_info': 15.0}, 'mev_s': 1.2, 'system': {'free_gb': 9}})
        self.reply(*{
            '/': (200, b'', [('Set-Cookie', 'csrftoken=abc; Path=/')]),
            '/api/health/': (200, {'overall': 'red', 'system': {}, 'alerts': ['cable <b>out</b>'],
                                   'topics': [{'key': 'right', 'label': 'Right', 'state': 'green', 'text': '15'}]}),
            '/api/rover-mode/': (200, {'mode': 'field', 'changing': False}),
            '/api/recording/status/': (200, {'recording': True, 'free_gb': 5}),
        }.get(p, (404, b'')))

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        seen.append(('POST', self.path, body))
        if self.path == '/api/action':
            return self.reply(409, {'ok': False, 'message': 'wait 5 s'})
        ok = self.headers.get('X-CSRFToken') == 'abc' and 'csrftoken=abc' in self.headers.get('Cookie', '')
        self.reply(200 if ok else 403, {'status': 'ok' if ok else 'error'})


srv = ThreadingHTTPServer(('127.0.0.1', 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = f'http://127.0.0.1:{srv.server_port}'
Path(tmp, 'fleet.json').write_text(json.dumps({'vehicles': [
    {'id': 'r', 'adapter': 'rover-vcs', 'url': URL, 'video_url': URL,
     'cameras': [{'id': 'right', 'name': 'R', 'topic': '/x', 'health': 'right'}]},
    {'id': 'd', 'adapter': 'uas-vcs', 'url': URL, 'token_env': 'T_TOKEN',
     'cameras': [{'id': 'left', 'name': 'L', 'topic': 'left'}]},
    {'id': 'bad-token', 'adapter': 'uas-vcs', 'url': URL},
    {'id': 'gone', 'adapter': 'rover-vcs', 'url': 'http://127.0.0.1:9', 'video_url': URL}]}))

import django  # noqa: E402
django.setup()
from django.contrib.auth.models import User  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.test import Client  # noqa: E402
call_command('migrate', verbosity=0)
User.objects.create_user('op', password='pw-op-12', is_staff=True)
User.objects.create_user('visitor', password='pw-v-12')


def client(name=None, **kw):
    c = Client(**kw)
    if name:
        c.force_login(User.objects.get(username=name))
    return c


def act(c, vid, action, value, **kw):
    return c.post(f'/fleet/api/vehicles/{vid}/action/', json.dumps({'action': action, 'value': value}),
                  content_type='application/json', **kw)


class FleetTest(unittest.TestCase):
    def setUp(self):
        seen.clear()

    def test_access(self):
        for name, code in ((None, 401), ('visitor', 403)):
            c = client(name)
            self.assertEqual(c.get('/fleet/api/vehicles/live/').status_code, code)
            self.assertEqual(c.get('/fleet/api/vehicles/r/frame/right.jpg').status_code, code)
            self.assertEqual(act(c, 'r', 'record', 'stop').status_code, code)
        self.assertEqual(client().get('/fleet/').status_code, 302)
        self.assertEqual(client('visitor').get('/fleet/').status_code, 403)
        self.assertEqual(seen, [])
        self.assertContains200(client('op').get('/fleet/'))

    def assertContains200(self, r):
        self.assertEqual(r.status_code, 200)
        self.assertIn(b'Fleet control', r.content)

    def test_csrf_needed(self):
        self.assertEqual(act(client('op', enforce_csrf_checks=True), 'r', 'record', 'stop').status_code, 403)
        self.assertEqual(seen, [])

    def test_live(self):
        c = client('op')
        for _ in range(40):
            rows = {v['id']: v for v in c.get('/fleet/api/vehicles/live/').json()['vehicles']}
            if all(v['link'] != 'checking' for v in rows.values()):
                break
            time.sleep(.1)
        rows = {v['id']: v for v in c.get('/fleet/api/vehicles/live/').json()['vehicles']}
        self.assertEqual({k: v['link'] for k, v in rows.items()},
                         {'r': 'online', 'd': 'online', 'bad-token': 'offline', 'gone': 'offline'})
        self.assertTrue(rows['r']['status']['recording'] and rows['r']['status']['cameras'][0]['live'])
        self.assertEqual(rows['r']['status']['level'], 'bad')
        self.assertEqual(rows['d']['status']['level'], 'ok')
        self.assertNotIn('good-token', json.dumps(rows))

    def test_actions(self):
        c = client('op')
        self.assertEqual(act(c, 'r', 'mode', 'standby').status_code, 200)
        self.assertIn(('POST', '/api/rover-mode/set/?mode=standby', b''), seen)
        r = act(c, 'd', 'sensors', 'stop')
        self.assertEqual((r.status_code, r.json()['error']), (502, 'wait 5 s'))
        seen.clear()
        for bad in (('r', 'mode', 'off'), ('d', 'fcu', 'start'), ('r', 'arm', 'x'), ('d', ['x'], 'y'), ('r', 'mode', None)):
            self.assertEqual(act(c, *bad).status_code, 400, bad)
        self.assertEqual(act(c, 'nope', 'record', 'stop').status_code, 404)
        self.assertEqual(seen, [])

    def test_frame_shared(self):
        c = client('op')
        for _ in range(3):
            self.assertEqual(c.get('/fleet/api/vehicles/d/frame/left.jpg').content, JPEG)
        self.assertEqual(len(seen), 1)
        self.assertEqual(c.get('/fleet/api/vehicles/r/frame/right.jpg').status_code, 502)
        self.assertEqual(c.get('/fleet/api/vehicles/r/frame/other.jpg').status_code, 404)

    def test_debug(self):
        c, folder = client('op'), Path(tmp, 'debug')
        self.assertIsNone(c.get('/fleet/api/debug/').json()['debug'])
        folder.mkdir()
        (folder / 'a.jpg').write_bytes(JPEG)
        (folder / 'secret.jpg').write_bytes(JPEG)
        (folder / 'manifest.json').write_text(json.dumps({'title': 'T', 'captured': 5, 'metrics': [['m', 1]],
                                                          'images': [{'id': 'a'}, {'id': '../a'}, {'id': 'gone'}]}))
        d = c.get('/fleet/api/debug/').json()['debug']
        self.assertEqual([i['id'] for i in d['images']], ['a', 'gone'])
        self.assertEqual([c.get(f'/fleet/api/debug/{i}.jpg').status_code for i in ('a', 'gone', 'secret', '..%2Fa')], [200, 404, 404, 404])
        self.assertEqual(client().get('/fleet/api/debug/').status_code, 401)
        self.assertEqual(client('visitor').get('/fleet/api/debug/a.jpg').status_code, 403)
        self.assertIsNone(d['poses'])
        a = {'id': 'r', 'name': 'R', 'x': 1, 'z': 2, 'up': 0, 'heading_deg': 5, 'hfov_deg': 60}
        for x, ok in ((1, True), (float('nan'), False), ('q', False)):
            (folder / 'manifest.json').write_text(json.dumps({'title': 'T', 'captured': 5, 'images': [], 'poses': {
                'reference': 'r', 'assets': [{**a, 'x': x}], 'points': [[0, 1, 1]]}}))
            d = c.get('/fleet/api/debug/').json()['debug']
            self.assertEqual(d is not None, ok)
        (folder / 'manifest.json').write_text('[]')
        self.assertIsNone(c.get('/fleet/api/debug/').json()['debug'])

    def test_login_limit(self):
        c = client()
        codes = [c.post('/login/', {'username': 'op', 'password': 'no'}).status_code for _ in range(9)]
        self.assertEqual(codes, [200] * 8 + [429])
        from fleet_site import login
        login.failures.clear()
        self.assertEqual(c.post('/login/', {'username': 'op', 'password': 'pw-op-12'}).status_code, 302)


if __name__ == '__main__':
    unittest.main()

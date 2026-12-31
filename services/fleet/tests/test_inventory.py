import json
import random
import uuid
from datetime import timedelta

import test_fleet  # noqa: F401  sets up the settings and the partial deepgis_xr package
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from deepgis_xr.apps.inventory import state
from deepgis_xr.apps.inventory.models import Event, Run


def ev(at, item, action, **k):
    return {'id': k.pop('id', f'{at}-{item}-{action}'), 'at': at, 'item': item, 'action': action, **k}


class StateTest(TestCase):
    TOTES = [ev(1, 'a', 'place', scene='yard', x=0, y=0, attrs={'lid': 'red'}), ev(1, 'b', 'place', scene='yard', x=5, y=1), ev(2, 'c', 'place', scene='yard', x=2, y=2),
             ev(3, 'a', 'place', scene='yard', x=.5, y=0), ev(4, 'b', 'remove'), ev(5, 'c', 'alter', attrs={'lid': 'yellow'}), ev(6, 'a', 'check')]

    def at(self, events, t=None, scene='yard'):
        return state.in_scene(state.fold(events, t), scene)

    def test_changes(self):
        got = state.changes(self.at(self.TOTES, 1), self.at(self.TOTES))
        self.assertEqual([(c['item'], c['kind']) for c in got], [('a', 'moved'), ('b', 'removed'), ('c', 'added')])
        self.assertEqual(got[0]['distance_m'], .5)
        self.assertEqual(state.changes(self.at(self.TOTES, 4), self.at(self.TOTES)), [{'item': 'c', 'kind': 'altered', 'pose': self.at(self.TOTES)['c']['pose'], 'attrs': {'lid': [None, 'yellow']}}])
        self.assertEqual(self.at(self.TOTES)['a']['attrs'], {'lid': 'red'})
        self.assertEqual((self.at(self.TOTES)['a']['since'], self.at(self.TOTES)['a']['confirmed']), (3, 6))

    def test_order_repeats_and_late_reports_do_not_matter(self):
        want = self.at(self.TOTES)
        for seed in range(50):
            e = self.TOTES * 2
            random.Random(seed).shuffle(e)
            self.assertEqual(self.at(e), want)

    def test_correction(self):
        e = self.TOTES + [ev(4, 'c', 'remove', id='right', replaces='4-b-remove')]
        self.assertEqual(sorted(self.at(e, 4)), ['a', 'b'])

    def test_sculpture_parts_follow_the_whole(self):
        e = [ev(1, 'whole', 'place', scene='site', x=10, y=0, yaw=90), ev(2, 'wing', 'join', parent='whole', x=1, y=0, z=2), ev(3, 'feather', 'join', parent='wing', x=0, y=1)]
        p = self.at(e, scene='site')['feather']['pose']
        self.assertAlmostEqual(p['x'], 9); self.assertAlmostEqual(p['y'], 1); self.assertAlmostEqual(p['z'], 2)
        moved = e + [ev(4, 'whole', 'place', scene='gallery', x=0, y=0)]
        self.assertEqual((sorted(self.at(moved, scene='gallery')), self.at(moved, scene='site')), (['feather', 'whole', 'wing'], {}))
        apart = moved + [ev(5, 'wing', 'part'), ev(6, 'whole', 'remove')]
        self.assertEqual(sorted(self.at(apart, scene='gallery')), ['feather', 'wing'])
        self.assertAlmostEqual(self.at(apart, scene='gallery')['wing']['pose']['x'], 1)

    def test_a_loop_from_two_late_reports_is_harmless(self):
        e = [ev(1, 'a', 'place', scene='s', x=0, y=0), ev(2, 'b', 'join', parent='a'), ev(3, 'a', 'join', parent='b')]
        self.assertEqual(sorted(self.at(e, scene='s')), ['a', 'b'])


class ApiTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        U = get_user_model()
        cls.keeper, cls.analyst = (U.objects.create_user(n, password='x', is_staff=True) for n in ('keeper', 'analyst'))
        cls.guest = U.objects.create_user('guest', password='x')

    def go(self, user, path, data=None):
        self.client.force_login(user)
        r = self.client.get('/inventory/api/' + path) if data is None else self.client.post('/inventory/api/' + path, json.dumps(data), content_type='application/json')
        return r.status_code, r.json()

    def setUp(self):
        self.go(self.keeper, 'scenes/', {'slug': 'yard', 'name': 'Yard', 'purpose': 'experiment', 'frame': 'yard v3'})
        for s in 'ab':
            self.assertEqual(self.go(self.keeper, 'items/', {'slug': s, 'name': 'Tote ' + s, 'size_mm': [600, 400, 300]})[0], 200)
        self.t0 = timezone.now() - timedelta(minutes=30)

    def log(self, minute, item, action, user=None, **k):
        return self.go(user or self.keeper, 'events/', {'item': item, 'action': action, 'at': (self.t0 + timedelta(minutes=minute)).isoformat(), **({'scene': 'yard'} if action == 'place' else {}), **k})

    def test_migrations_are_complete(self):
        call_command('makemigrations', 'inventory', check=True, dry_run=True, verbosity=0)

    def test_staff_only(self):
        self.client.logout()
        self.assertEqual(self.client.get('/inventory/api/').status_code, 401)
        self.assertEqual(self.client.get('/inventory/').status_code, 302)
        self.assertEqual(self.go(self.guest, '')[0], 403)
        self.assertEqual(self.log(0, 'a', 'place', self.guest, x=0, y=0)[0], 403)
        self.client.force_login(self.guest); self.assertEqual(self.client.get('/inventory/').status_code, 403)
        self.client.force_login(self.keeper); self.assertContains(self.client.get('/inventory/'), 'Scene inventory')

    def test_log_state_and_changes(self):
        self.assertEqual(self.log(0, 'a', 'place', x=1, y=2)[0], 200)
        self.assertEqual(self.log(5, 'a', 'place', x=1, y=4)[0], 200)
        q = (self.t0 + timedelta(minutes=1)).isoformat().replace('+', '%2B')
        self.assertEqual(self.go(self.analyst, f'scenes/yard/state/?at={q}')[1]['items']['a']['pose']['y'], 2)
        c = self.go(self.analyst, f'scenes/yard/changes/?from={q}')[1]['changes']
        self.assertEqual([(x['kind'], x['distance_m']) for x in c], [('moved', 2.0)])
        self.assertEqual(self.go(self.keeper, '')[1]['items'][0]['scene'], 'yard')

    def test_every_kind_of_event_is_listed_with_its_scene(self):
        self.log(0, 'a', 'place', x=0, y=0); self.log(1, 'b', 'join', parent='a'); self.log(2, 'b', 'alter', attrs={'lid': 'red'}); self.log(3, 'b', 'part'); self.log(4, 'b', 'remove')
        self.assertEqual([e['action'] for e in self.go(self.analyst, 'scenes/yard/events/')[1]['events']], ['remove', 'part', 'alter', 'join', 'place'])
        self.assertEqual(list(self.go(self.analyst, 'scenes/yard/state/')[1]['items']), ['a'])

    def test_sending_twice(self):
        i = str(uuid.uuid4())
        self.log(0, 'a', 'place', x=1, y=2, id=i)
        self.assertTrue(self.log(0, 'a', 'place', x=1, y=2, id=i)[1]['repeat'])
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(self.log(0, 'a', 'place', self.analyst, x=1, y=2, id=i)[0], 409)

    def test_events_cannot_be_edited(self):
        self.log(0, 'a', 'place', x=1, y=2)
        e = Event.objects.get(); e.x = 5
        self.assertRaises(ValidationError, e.save); self.assertRaises(ValidationError, e.delete)

    def test_bad_input(self):
        for k in ({'x': 1}, {'x': 'one', 'y': 2}, {'x': True, 'y': 2}, {'x': 1, 'y': 1e9}, {'x': 1, 'y': 2, 'at': 'noon'}, {'x': 1, 'y': 2, 'at': '2026-12-31T13:00:00'}, {'x': 1, 'y': 2, 'at': '2026-13-40T13:00:00Z'},
                  {'x': 1, 'y': 2, 'at': '2099-01-01T00:00:00Z'}, {'x': 1, 'y': 2, 'id': 'zz'}, {'x': 1, 'y': 2, 'attrs': [1]}):
            self.assertEqual(self.log(0, 'a', 'place', **k)[0], 400, k)
        for args in ((0, 'a', 'alter'), (0, 'a', 'remove'), (0, 'a', 'part'), (0, 'a', 'fly')):
            self.assertEqual(self.log(*args)[0], 400, args)
        self.assertEqual(self.log(0, 'nothing', 'place', x=1, y=1)[0], 404)
        self.assertEqual(self.go(self.keeper, 'items/', {'slug': 'a', 'name': 'again'})[0], 409)
        self.assertEqual(self.go(self.keeper, 'items/', {'slug': 'a b', 'name': 'x'})[0], 400)
        self.log(0, 'a', 'place', x=0, y=0); self.log(1, 'b', 'join', parent='a')
        self.assertEqual(self.log(2, 'a', 'join', parent='b')[0], 400)
        self.assertEqual(self.log(2, 'a', 'join', parent='a')[0], 400)
        self.client.force_login(self.keeper)
        self.assertEqual(self.client.post('/inventory/api/events/', 'junk', content_type='application/json').status_code, 400)

    def test_blind_run(self):
        self.log(0, 'a', 'place', x=0, y=0)
        self.assertEqual(self.go(self.keeper, 'runs/', {'slug': 'r1', 'scene': 'yard', 'sealed': True})[0], 200)
        self.log(5, 'a', 'place', x=2, y=0, run='r1'); secret = self.log(6, 'b', 'place', x=9, y=9, run='r1', note='secret')[1]['id']
        self.log(7, 'a', 'alter', attrs={'lid': 'secret'}); self.log(8, 'b', 'place', x=9, y=8)   # run not named: still sealed
        self.assertEqual(Event.objects.filter(run=None).count(), 1)
        self.assertEqual(self.go(self.keeper, 'scenes/yard/state/')[1]['items']['a']['pose']['x'], 2)
        s = self.go(self.analyst, 'scenes/yard/state/')[1]
        self.assertEqual((s['items']['a']['pose']['x'], 'b' in s['items'], s['sealed_run']), (0, False, True))
        for path in ('', 'scenes/yard/events/', 'scenes/yard/state/', 'scenes/yard/changes/?from=2000-01-01T00:00:00Z'):
            text = json.dumps(self.go(self.analyst, path)[1]); self.assertNotIn('secret', text); self.assertNotIn(secret, text); self.assertNotIn('9.0', text)
        self.assertIsNone(next(i for i in self.go(self.analyst, '')[1]['items'] if i['slug'] == 'b')['scene'])
        self.assertEqual(self.log(7, 'a', 'check', self.analyst, run='r1')[0], 403)
        self.assertEqual(self.log(7, 'a', 'place', self.analyst, x=0, y=0, replaces=secret)[0], 404)
        self.assertEqual(self.go(self.keeper, 'runs/r1/open/', {})[0], 409)                 # findings first
        self.assertEqual(self.go(self.keeper, 'runs/r1/findings/', {'findings': []})[0], 403)  # not by the keeper
        self.assertEqual(self.go(self.analyst, 'runs/r1/findings/', {'findings': [{'kind': 'moved'}]})[0], 200)
        self.assertEqual(self.go(self.analyst, 'runs/r1/findings/', {'findings': []})[0], 409)  # final
        self.assertEqual(self.log(8, 'a', 'check', run='r1')[0], 409)                         # and so is the log
        self.assertEqual(self.go(self.analyst, 'runs/r1/open/', {})[0], 403)
        self.assertEqual(self.go(self.keeper, 'runs/r1/open/', {})[0], 200)
        self.assertEqual(self.go(self.analyst, 'scenes/yard/state/')[1]['items']['a']['pose']['x'], 2)
        self.assertIsNotNone(Run.objects.get().opened_at)

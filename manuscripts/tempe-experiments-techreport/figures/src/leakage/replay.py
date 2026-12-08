"""Null-change replay: beliefs after each Tempe capture, from the captures so far, under two rules.

Read-only: run_local_bp(write=False). Every urban_v1 capture shows one Bing acquisition, so the
world cannot have changed between them. Field readings and corrections are left out (they are
real new observations); only factors from captures 1..k count at step k.
"""
import time
from collections import defaultdict

import django
django.setup()
import numpy as np
from django.contrib.gis.db.models.functions import PointOnSurface

from deepgis_xr.apps.scene_store import fusion
from deepgis_xr.apps.scene_store.models import Capture, Entity, Factor

OUT = '/tmp/topo_work/replay.npz'
ALLOWED = set()
_orig = fusion._active_factors


def _restricted(entity_ids, at, known=None):
    return _orig(entity_ids, at, known).filter(capture_id__in=list(ALLOWED))


fusion._active_factors = _restricted

caps = list(Capture.objects.filter(taxonomy='urban_v1').order_by('captured_at', 'id'))
live = {e.id: e for e in Entity.objects.filter(taxonomy='urban_v1', retired_at__isnull=True)
        .annotate(pt=PointOnSurface('geom'))}
eids = np.array(sorted(live))
pos = {eid: i for i, eid in enumerate(eids)}
n_cat = len(next(iter(live.values())).posterior)
K = len(caps)
print(f'{K} captures, {len(eids)} live entities, {n_cat} categories')

# per step, per rule: p_exists and posterior for every entity (nan = not yet in the twin)
PX = {r: np.full((K, len(eids)), np.nan, np.float32) for r in ('product', 'looks')}
POST = {r: np.full((K, len(eids), n_cat), np.nan, np.float32) for r in ('product', 'looks')}
touch = np.zeros((K, len(eids)), np.int8)  # 1 hit, 2 miss, 3 only a pairwise neighbour
cur = {r: {} for r in PX}
t0 = time.time()
for k, c in enumerate(caps):
    ALLOWED.add(c.id)
    ids = set()
    for kind, ents in Factor.objects.filter(capture_id=c.id, superseded_at__isnull=True) \
            .values_list('kind', 'entity_ids'):
        for e in ents:
            if e in pos:
                ids.add(e)
                code = 1 if kind == 'hit' else 2 if kind == 'miss' else 3
                j = pos[e]
                if touch[k, j] == 0 or code < touch[k, j]:
                    touch[k, j] = code
    ids = sorted(ids)
    for rule in PX:
        for i in range(0, len(ids), 1500):
            out = fusion.run_local_bp(ids[i:i + 1500], write=False, pool_looks=(rule == 'looks'))
            for eid, b in out.get('beliefs', {}).items():
                cur[rule][eid] = (b['p_exists'], b['posterior'])
        for eid, (p, post) in cur[rule].items():
            PX[rule][k, pos[eid]] = p
            POST[rule][k, pos[eid]] = post
    print(f'step {k+1:2d} cap {c.id} gsd {c.gsd_m} touched {len(ids):5d} '
          f'in twin {len(cur["looks"]):5d}  {time.time()-t0:6.0f} s', flush=True)

cap_wkt = np.array([c.footprint.wkt for c in caps])
np.savez_compressed(
    OUT, eids=eids, px_product=PX['product'], px_looks=PX['looks'],
    post_product=POST['product'], post_looks=POST['looks'], touch=touch,
    lon=np.array([live[e].pt.x for e in eids]), lat=np.array([live[e].pt.y for e in eids]),
    area=np.array([live[e].area_m2 or np.nan for e in eids]),
    cat=np.array([live[e].category for e in eids]),
    cap_id=np.array([c.id for c in caps]), cap_gsd=np.array([c.gsd_m or np.nan for c in caps]),
    cap_wkt=cap_wkt)
print('wrote', OUT)

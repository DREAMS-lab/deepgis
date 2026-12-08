"""Leakage benchmark from the null-change replay (reads /tmp/topo_work/replay.npz).

Every capture shows one acquisition, so the true change is zero. A belief change is attributed to
  new ground       first sighting where no earlier capture covered the object
  newly resolvable first sighting on covered ground that was under 64 px at every earlier zoom
  re-found         first sighting on ground where an earlier capture resolved it (>= 64 px)
  finer re-look    hit or miss on a known object at a zoom finer (x0.8) than any before
  same re-look     hit or miss on a known object at the same or a coarser zoom
  context          moved only through a pairwise factor
The first two bring pixels the store had not read; the other four read pixels it had.
"""
import json
import math

import numpy as np
import shapely
from shapely import wkt as _wkt

D = '/tmp/topo_work'
z = np.load(f'{D}/replay.npz', allow_pickle=False)
K, N = z['px_looks'].shape
lon, lat, area = z['lon'], z['lat'], z['area']
gsd = z['cap_gsd']
polys = [_wkt.loads(w) for w in z['cap_wkt']]
touch = z['touch']
RULES = ('product', 'looks')
PX = {r: z[f'px_{r}'].astype(float) for r in RULES}
POST = {r: z[f'post_{r}'].astype(float) for r in RULES}
MINPX = 64

# which earlier captures cover each object, and the finest zoom so far
cov = np.array([shapely.contains_xy(p, lon, lat) for p in polys])          # K x N
gsd_k = np.where(np.isnan(gsd), np.inf, gsd)


def logit(p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def entropy(P):
    with np.errstate(divide='ignore', invalid='ignore'):
        return -np.nansum(np.where(P > 0, P * np.log2(P), 0.0), axis=-1)


CLASSES = ['new ground', 'newly resolvable', 're-found', 'finer re-look', 'same re-look', 'context']
LEGIT = {'new ground', 'newly resolvable', 'finer re-look'}
cls = np.full((K, N), -1, np.int8)
prior_looks = np.zeros((K, N), np.int16)       # earlier hit/miss touches of the object
best_seen = np.full(N, np.inf)                 # finest zoom of an earlier hit/miss
best_cov = np.full(N, np.inf)                  # finest zoom of an earlier capture covering it
n_looks = np.zeros(N, np.int16)
exists = np.zeros(N, bool)
for k in range(K):
    t = touch[k]
    for j in np.where(t > 0)[0]:
        if not exists[j]:
            if not np.isfinite(best_cov[j]):
                c = 0
            else:
                px = area[j] / best_cov[j] ** 2 if np.isfinite(area[j]) else 0
                c = 2 if px >= MINPX else 1
        elif t[j] == 3:
            c = 5
        else:
            c = 3 if gsd_k[k] < 0.8 * best_seen[j] else 4
        cls[k, j] = c
        prior_looks[k, j] = n_looks[j]
    hm = (t == 1) | (t == 2)
    best_seen[hm] = np.minimum(best_seen[hm], gsd_k[k])
    n_looks[hm] += 1
    exists |= t > 0
    best_cov[cov[k]] = np.minimum(best_cov[cov[k]], gsd_k[k])

out = {'n_steps': int(K), 'n_entities': int(N),
       'class_counts': {CLASSES[c]: int((cls == c).sum()) for c in range(6)}}
print('touches by class', out['class_counts'])

# Robustness of "re-found": the object's point at least 20 m inside an earlier footprint that
# resolved it, and its size in pixels at the finest earlier zoom.
inner = np.array([shapely.contains_xy(p.buffer(-20 / 111000), lon, lat) for p in polys])
rf_k, rf_j = np.where(cls == 2)
deep = 0
for k, j in zip(rf_k, rf_j):
    g = [gsd_k[q] for q in range(k) if inner[q, j]]
    if g and np.isfinite(area[j]) and area[j] / min(g) ** 2 >= MINPX:
        deep += 1
bc = np.full(N, np.inf)
pxs = []
for k in range(K):
    for j in np.where(cls[k] == 2)[0]:
        pxs.append(area[j] / bc[j] ** 2)
    bc[cov[k]] = np.minimum(bc[cov[k]], gsd_k[k])
pxs = np.array(pxs)
edges = [64, 256, 1024, 4096, 16384]
out['refound'] = {'n': int(len(rf_k)), 'n_20m_inside': int(deep),
                  'by_pixels_at_finest_earlier_zoom': {
                      lab: int(((pxs >= lo) & (pxs < hi)).sum()) for lab, lo, hi in
                      (('64-256', 64, 256), ('256-1k', 256, 1024), ('1k-4k', 1024, 4096),
                       ('4k-16k', 4096, 16384), ('16k+', 16384, np.inf))}}
print('re-found', out['refound'])

# ------------------------------------------------ per re-look: how far one belief moves
rel = {}
for r in RULES:
    P, Q = PX[r], POST[r]
    rows = []
    for k in range(1, K):
        for c in (3, 4):
            j = np.where(cls[k] == c)[0]
            if not len(j):
                continue
            dl = np.abs(logit(P[k, j]) - logit(P[k - 1, j]))
            tv = 0.5 * np.abs(Q[k, j] - Q[k - 1, j]).sum(1)
            for a, b, n in zip(dl, tv, prior_looks[k, j]):
                rows.append((c, int(n), float(a), float(b)))
    rows = np.array(rows)
    res = {}
    for c in (3, 4):
        for nb, (lo, hi) in (('1', (1, 1)), ('2', (2, 2)), ('3', (3, 3)), ('4+', (4, 999))):
            m = (rows[:, 0] == c) & (rows[:, 1] >= lo) & (rows[:, 1] <= hi)
            if m.sum():
                res[f'{CLASSES[c]} | prior looks {nb}'] = {
                    'n': int(m.sum()), 'median_dlogit': round(float(np.median(rows[m, 2])), 3),
                    'q90_dlogit': round(float(np.quantile(rows[m, 2], .9)), 3),
                    'median_tv': round(float(np.median(rows[m, 3])), 4)}
    rel[r] = res
    pf = P[-1][np.isfinite(P[-1])]
    out[f'final_{r}'] = {'p_exists_above_0.99': int((pf > 0.99).sum()), 'believed_absent': int((pf < 0.5).sum()),
                         'p_exists_q05_q50_q95': np.quantile(pf, [.05, .5, .95]).round(3).tolist()}
out['per_relook'] = rel
for r in RULES:
    print(r, out[f'final_{r}'])
    for k_, v in rel[r].items():
        print(f'   {k_:34s} {v}')

# existence flips caused by re-looks at pixels already read
for r in RULES:
    P = PX[r]
    flips = 0
    for k in range(1, K):
        j = np.where(cls[k] == 4)[0]
        a, b = P[k - 1, j], P[k, j]
        flips += int(((a >= 0.5) != (b >= 0.5)).sum())
    out[f'same_relook_existence_flips_{r}'] = flips
    print(r, 'existence flips on same re-looks', flips)

# ------------------------------------------------ fixed carrier: 100 m grid, Laplacian eigenbasis
LON0, LON1, LAT0, LAT1 = -111.9630, -111.9077, 33.3709, 33.4345
MX = 111320 * math.cos(math.radians((LAT0 + LAT1) / 2)); MY = 110920.0
CELL = 100.0
nx = int(math.ceil((LON1 - LON0) * MX / CELL)); ny = int(math.ceil((LAT1 - LAT0) * MY / CELL))
V = nx * ny
ix = np.clip(((lon - LON0) * MX / CELL).astype(int), 0, nx - 1)
iy = np.clip(((lat - LAT0) * MY / CELL).astype(int), 0, ny - 1)
cell = iy * nx + ix
A = np.zeros((V, V))
for y in range(ny):
    for x in range(nx):
        v = y * nx + x
        if x + 1 < nx:
            A[v, v + 1] = A[v + 1, v] = 1
        if y + 1 < ny:
            A[v, v + nx] = A[v + nx, v] = 1
L = np.diag(A.sum(1)) - A
lam, Phi = np.linalg.eigh(L)
print(f'grid {nx} x {ny} = {V} vertices; lambda_1 = {lam[1]:.5f}, lambda_max = {lam[-1]:.3f}')
LOW = int(0.05 * V)                     # the lowest 5% of modes: structure longer than ~ 450 m


def field(vals):
    return np.bincount(cell, weights=np.nan_to_num(vals), minlength=V)


spec = {}
for r in RULES:
    P = PX[r]; H = entropy(POST[r])
    e_cls = np.zeros((2, 6)); e_low = np.zeros((2, 6))
    tot = np.zeros(2); tot_low = np.zeros(2)
    for k in range(K):
        prev_p = P[k - 1] if k else np.full(N, np.nan)
        prev_h = H[k - 1] if k else np.zeros(N)
        dp = np.nan_to_num(P[k]) - np.nan_to_num(prev_p)
        dh = np.where(np.isfinite(P[k]), H[k], 0) - np.where(np.isfinite(prev_p), prev_h, 0)
        for s, d in enumerate((dp, dh)):
            whole = Phi.T @ field(d)
            tot[s] += (whole ** 2).sum(); tot_low[s] += (whole[:LOW] ** 2).sum()
            for c in range(6):
                m = cls[k] == c
                if m.any():
                    cc = Phi.T @ field(np.where(m, d, 0))
                    e_cls[s, c] += (cc ** 2).sum(); e_low[s, c] += (cc[:LOW] ** 2).sum()
    spec[r] = {}
    for s, name in enumerate(('expected count', 'entropy mass')):
        sh = e_cls[s] / e_cls[s].sum()
        spec[r][name] = {
            'share_of_change_energy': {CLASSES[c]: round(float(sh[c]), 3) for c in range(6)},
            'leak_share': round(float(sum(sh[c] for c in range(6) if CLASSES[c] not in LEGIT)), 3),
            'low_mode_share': {CLASSES[c]: round(float(e_low[s, c] / e_cls[s, c]), 3) if e_cls[s, c] else None
                               for c in range(6)},
            'low_mode_share_all': round(float(tot_low[s] / tot[s]), 3)}
        print(r, name, spec[r][name])
out['spectral'] = spec
out['grid'] = {'nx': nx, 'ny': ny, 'cell_m': CELL, 'low_modes': LOW}

# ------------------------------------------------ Algorithm 1 leakage surrogate as a Q14 test
# P8 constants of the paper: sigma^2 = 1, mu^2 = 2, h0 = 1, so w = 1 gives h* = 0.1547.
def fixed_point(w, iters=200):
    h = np.full_like(w, 0.15)
    for _ in range(iters):
        h = 0.5 * h + 0.5 * np.exp(-1 - w / (1 + h))
    return h


KT = 128
q14 = {}
for r in RULES:
    P = PX[r]
    Dt, leak = [], []
    for k in range(K):
        c = Phi.T @ field(P[k])
        w = c[:KT] ** 2
        w = w / w.mean() if w.mean() > 0 else w
        h = fixed_point(w)
        Dt.append(float((-1 / h + w / (1 + h) ** 2).sum()))
        prev = np.nan_to_num(P[k - 1]) if k else np.zeros(N)
        d = np.nan_to_num(P[k]) - prev
        e = np.array([(field(np.where(cls[k] == c_, d, 0)) ** 2).sum() for c_ in range(6)])
        leak.append(float(sum(e[c_] for c_ in range(6) if CLASSES[c_] not in LEGIT) / max(e.sum(), 1e-12)))
    Dt = np.array(Dt); leak = np.array(leak)
    lab = leak > 0.5
    dD = np.abs(np.diff(Dt, prepend=Dt[0]))

    def auc(score):
        pos, neg = score[lab], score[~lab]
        if not len(pos) or not len(neg):
            return None
        return round(float(np.mean([(p > n) + 0.5 * (p == n) for p in pos for n in neg])), 3)
    q14[r] = {'steps_leak_dominated': int(lab.sum()), 'auc_Dt': auc(Dt), 'auc_abs_dDt': auc(dD),
              'Dt_range': [round(float(Dt.min()), 1), round(float(Dt.max()), 1)],
              'leak_share_per_step_q25_q50_q75': np.quantile(leak, [.25, .5, .75]).round(3).tolist()}
    print(r, 'Q14', q14[r])
out['q14'] = q14

# per-step series for the figure
series = {}
for r in RULES:
    P = PX[r]
    series[r] = {'n_above_099': [int((P[k] > 0.99).sum()) for k in range(K)],
                 'n_absent': [int((P[k] < 0.5).sum()) for k in range(K)],
                 'n_in_twin': [int(np.isfinite(P[k]).sum()) for k in range(K)]}
out['series'] = series
json.dump(out, open(f'{D}/leak.json', 'w'), indent=1)
print('wrote leak.json')

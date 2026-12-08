#!/usr/bin/env python3
"""Map figures for the Tempe experiments report. Reads the CSV exports in /tmp/tempe-maps."""
import csv, json, math, os, sys
from collections import defaultdict
import numpy as np
import shapely
from shapely import wkt as _wkt
from scipy.ndimage import uniform_filter
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.colors import ListedColormap, BoundaryNorm, LogNorm, Normalize
from matplotlib.patches import Rectangle

D = '/tmp/tempe-maps'
F = D + '/figures'
os.makedirs(F, exist_ok=True)
csv.field_size_limit(10 ** 9)
plt.rcParams.update({'font.family': 'serif', 'font.serif': ['DejaVu Serif'], 'font.size': 7,
                     'axes.titlesize': 7.5, 'axes.labelsize': 7, 'xtick.labelsize': 6.5,
                     'ytick.labelsize': 6.5, 'axes.linewidth': 0.5, 'pdf.fonttype': 42,
                     'xtick.major.width': 0.4, 'ytick.major.width': 0.4,
                     'xtick.major.size': 2, 'ytick.major.size': 2})
NODATA = '#dcdcdc'


def rows(name):
    with open(f'{D}/{name}', newline='') as f:
        return list(csv.DictReader(f))


def fnum(v):
    return float(v) if v not in ('', None) else float('nan')


def entropy_bits(P):
    P = P / P.sum(axis=-1, keepdims=True)
    with np.errstate(divide='ignore', invalid='ignore'):
        t = np.where(P > 0, P * np.log2(P), 0.0)
    return -t.sum(axis=-1)


# ---------------------------------------------------------------- grid
LON0, LON1, LAT0, LAT1 = -111.9630, -111.9077, 33.3709, 33.4345
MX = 111320 * math.cos(math.radians((LAT0 + LAT1) / 2))
MY = 110920.0
W = (LON1 - LON0) * MX
HT = (LAT1 - LAT0) * MY
CELL, SUB = 100.0, 4
nx, ny = int(math.ceil(W / CELL)), int(math.ceil(HT / CELL))
EXT = [0, nx * CELL / 1000, 0, ny * CELL / 1000]
CELL_HA = CELL * CELL / 1e4
print(f'grid {nx} x {ny} cells of {CELL:.0f} m; extent {W:.0f} x {HT:.0f} m')

# ---------------------------------------------------------------- captures
caps = rows('captures.csv')
for c in caps:
    c['poly'] = _wkt.loads(c['wkt'])
    c['gsd'] = fnum(c['gsd_m'])
    c['ha'] = fnum(c['ha'])
    c['id'] = int(c['id'])
    for k in ('n_det', 'n_new', 'n_matched', 'n_missed'):
        c[k] = fnum(c[k])
caps = [c for c in caps if not math.isnan(c['gsd'])]
BAND_EDGES = [0.15, 0.25, 0.40, 0.70]
BAND_LAB = ['<0.15', '0.15-0.25', '0.25-0.40', '0.40-0.70', '>=0.70']
NB = 5


def band_of(g):
    return int(np.searchsorted(BAND_EDGES, g, side='right'))


for c in caps:
    c['band'] = band_of(c['gsd'])
npx = np.median([c['ha'] * 1e4 / c['gsd'] ** 2 for c in caps])
print(f'{len(caps)} captures with GSD; median image size {npx/1e6:.2f} Mpx')

xf = (np.arange(nx * SUB) + 0.5) * CELL / SUB
yf = (np.arange(ny * SUB) + 0.5) * CELL / SUB
XF, YF = np.meshgrid(LON0 + xf / MX, LAT0 + yf / MY)


def to_cells(a, fn):
    return fn(a.reshape(ny, SUB, nx, SUB), axis=(1, 3))


looks = np.zeros((ny, nx), int)          # captures covering at least half the cell
best_gsd = np.full((ny, nx), np.inf)
any_cov = np.zeros((ny, nx))             # fraction of the cell covered by any capture
anyf = np.zeros(XF.shape, bool)
for c in caps:
    m = shapely.contains_xy(c['poly'], XF, YF)
    anyf |= m
    frac = to_cells(m.astype(float), np.mean)
    half = frac >= 0.5
    c['ncells'] = int(half.sum())
    looks += half
    best_gsd = np.where(half, np.minimum(best_gsd, c['gsd']), best_gsd)
any_cov = to_cells(anyf.astype(float), np.mean)
covered = looks > 0
best_band = np.where(covered, np.searchsorted(BAND_EDGES, best_gsd, side='right'), -1)
print(f'cells covered (>= half by one capture): {covered.sum()} of {nx*ny} '
      f'({100*covered.mean():.1f}%), = {covered.sum()*CELL_HA:.0f} ha; any coverage area '
      f'{any_cov.sum()*CELL_HA:.0f} ha')
print('captures that cover no cell by half:', [(round(c['gsd'], 3), round(c['ha'], 1)) for c in caps if c['ncells'] == 0])
print('looks histogram (cells):', {int(k): int((looks == k).sum()) for k in np.unique(looks)})
print('best band (cells):', {BAND_LAB[b]: int((best_band == b).sum()) for b in range(NB)})

# ---------------------------------------------------------------- entities
ents = rows('entities.csv')
N = len(ents)
lon = np.array([fnum(e['lon']) for e in ents])
lat = np.array([fnum(e['lat']) for e in ents])
area = np.array([fnum(e['area_m2']) for e in ents])
pex = np.array([fnum(e['p_exists']) for e in ents])
nh = np.array([int(e['n_hits']) for e in ents])
nm = np.array([int(e['n_misses']) for e in ents])
cat = np.array([e['category'] for e in ents])
P = np.array([[float(v) for v in e['posterior'].split()] for e in ents])
H = entropy_bits(P)
HMAX = math.log2(P.shape[1])
ix = np.clip(((lon - LON0) * MX / CELL).astype(int), 0, nx - 1)
iy = np.clip(((lat - LAT0) * MY / CELL).astype(int), 0, ny - 1)
flat = iy * nx + ix


def cellsum(w=None, mask=None):
    f = flat if mask is None else flat[mask]
    ww = None if w is None else (w if mask is None else w[mask])
    return np.bincount(f, weights=ww, minlength=nx * ny).reshape(ny, nx).astype(float)


n_ent = cellsum()
print(f'{N} entities; posterior dim {P.shape[1]}; H mean {H.mean():.2f} bits (max {HMAX:.2f}); '
      f'unknown {np.mean(cat=="unknown")*100:.1f}%; seen once {np.mean((nh==1)&(nm==0))*100:.1f}%; '
      f'entities in uncovered-by-half cells {int(n_ent[~covered].sum())}')
print('entropy by category:')
cats, cnts = np.unique(cat, return_counts=True)
order = np.argsort(-cnts)
for k in order:
    m = cat == cats[k]
    print(f'  {cats[k]:14s} n={cnts[k]:5d} H={H[m].mean():.2f} pmax={P[m].max(1).mean():.2f} p_exists={pex[m].mean():.2f}')
Hb = lambda p: entropy_bits(np.stack([p, 1 - p], axis=-1))
HX = Hb(np.clip(pex, 1e-9, 1 - 1e-9))
print(f'existence entropy mean {HX.mean():.2f} bits; p_exists quantiles {np.quantile(pex,[.1,.5,.9]).round(2)}')

MIN_N = 3
ok = (n_ent >= MIN_N) & covered
with np.errstate(divide='ignore', invalid='ignore'):
    density = np.where(covered, n_ent / CELL_HA, np.nan)
    unk_share = np.where(ok, cellsum(mask=(cat == 'unknown')) / n_ent, np.nan)
    H_mean = np.where(ok, cellsum(H) / n_ent, np.nan)
    H_mass = np.where(covered, cellsum(H) / CELL_HA, np.nan)
    HX_mean = np.where(ok, cellsum(HX) / n_ent, np.nan)
    once = np.where(ok, cellsum(mask=((nh == 1) & (nm == 0))) / n_ent, np.nan)
for nme, a in (('density/ha', density), ('unknown share', unk_share), ('H mean', H_mean),
               ('H mass bits/ha', H_mass), ('exist H mean', HX_mean), ('seen once', once)):
    v = a[np.isfinite(a)]
    print(f'  cell {nme:16s} n={v.size:5d} q10={np.quantile(v,.1):.2f} med={np.median(v):.2f} '
          f'q90={np.quantile(v,.9):.2f} max={v.max():.2f}')
print(f'cells with >= {MIN_N} entities: {int(ok.sum())}; covered cells with none: {int((covered & (n_ent==0)).sum())}')
# concentration of uncertainty
hm = np.sort(np.nan_to_num(H_mass[covered]))[::-1]
print(f'top 10% of covered cells hold {100*hm[:max(1,len(hm)//10)].sum()/hm.sum():.0f}% of entropy mass; '
      f'top 25% hold {100*hm[:len(hm)//4].sum()/hm.sum():.0f}%')
# coverage depth vs uncertainty
for b in range(NB):
    m = (best_band == b)
    if m.sum():
        mm = m & ok
        print(f'  best band {BAND_LAB[b]:10s} cells={int(m.sum()):4d} ent/ha={np.nanmean(density[m]):6.1f} '
              f'unknown={np.nanmean(unk_share[mm]) if mm.sum() else float("nan"):.2f} '
              f'Hmean={np.nanmean(H_mean[mm]) if mm.sum() else float("nan"):.2f} '
              f'Hmass={np.nanmean(H_mass[m]):.1f}')
for k in (1, 2, 3):
    m = (looks == k) if k < 3 else (looks >= 3)
    mm = m & ok
    if mm.sum():
        print(f'  looks {"3+" if k==3 else k}: cells={int(m.sum())} unknown={np.nanmean(unk_share[mm]):.2f} Hmean={np.nanmean(H_mean[mm]):.2f}')

# ---------------------------------------------------------------- belief history: realised gain per capture
snaps = rows('snapshots.csv')
hits = {(int(r['entity_id']), int(r['capture_id'])) for r in rows('hits.csv')}
g_new = defaultdict(float); n_new = defaultdict(int)
g_rev = defaultdict(float); n_rev = defaultdict(int); n_miss = defaultdict(int)
Hfirst = defaultdict(list)
num = den = 0.0
cap_band = {c['id']: c['band'] for c in caps}
knum = np.zeros(NB); kden = np.zeros(NB); kn = np.zeros(NB, int)
miss_dh = []
prev_e, hprev = None, None
for s in snaps:
    e = int(s['entity_id'])
    h = float(entropy_bits(np.array([float(v) for v in s['posterior'].split()])))
    if s['cause'] == 'capture' and s['capture_id']:
        cid = int(s['capture_id'])
        if e != prev_e:
            g_new[cid] += HMAX - h; n_new[cid] += 1; Hfirst[cid].append(h)
        elif (e, cid) in hits:
            g_rev[cid] += hprev - h; n_rev[cid] += 1
            num += hprev - h; den += hprev
            if cid in cap_band:
                b = cap_band[cid]; knum[b] += hprev - h; kden[b] += hprev; kn[b] += 1
        else:
            n_miss[cid] += 1; miss_dh.append(hprev - h)
    prev_e, hprev = e, h
KAPPA = num / den if den else 0.0
print(f'realised: new entities {sum(n_new.values())}, re-hits {sum(n_rev.values())}, misses {sum(n_miss.values())}; '
      f'mean entropy removed by a re-hit: {100*KAPPA:.1f}% of prior entropy '
      f'({num/max(1,sum(n_rev.values())):.3f} bits per re-hit)')
print('entropy removed by a re-hit, by band of the re-hitting capture:',
      {BAND_LAB[b]: (int(kn[b]), round(float(knum[b] / kden[b]), 3) if kden[b] else None) for b in range(NB)})
print(f'category entropy change on a miss: mean {np.mean(miss_dh):.4f} bits (n={len(miss_dh)})')
nd = np.array([c['n_det'] for c in caps])
print(f'detections per capture: median {np.median(nd):.0f}, IQR {np.quantile(nd,.25):.0f}-{np.quantile(nd,.75):.0f}, '
      f'min {nd.min():.0f}, max {nd.max():.0f}; corr with log GSD {np.corrcoef(np.log(np.array([c["gsd"] for c in caps])), nd)[0,1]:.2f}')
for c in caps:
    c['gain_new'] = g_new[c['id']]; c['gain_rev'] = g_rev[c['id']]
    c['gain'] = c['gain_new'] + c['gain_rev']
    c['k_new'] = n_new[c['id']]; c['k_rev'] = n_rev[c['id']]; c['k_miss'] = n_miss[c['id']]

print('per band: n caps | median gsd | ha total | det/ha | new/ha | det/capture | gain bits/capture mean (sd) | gain/ha | H at first sighting')
band = []
Ntot = len(caps)
for b in range(NB):
    cc = [c for c in caps if c['band'] == b]
    if not cc:
        band.append(None); continue
    ha = sum(c['ha'] for c in cc)
    det = np.nansum([c['n_det'] for c in cc])
    new = sum(c['k_new'] for c in cc)
    gains = np.array([c['gain'] for c in cc])
    hf = np.concatenate([Hfirst[c['id']] for c in cc if Hfirst[c['id']]]) if any(Hfirst[c['id']] for c in cc) else np.array([np.nan])
    d = dict(n=len(cc), gsd=float(np.median([c['gsd'] for c in cc])), ha=ha, det_ha=det / ha, new_ha=new / ha,
             det_cap=det / len(cc), gain=float(gains.mean()), gain_sd=float(gains.std(ddof=1)) if len(cc) > 1 else float('nan'),
             gain_ha=float(gains.sum() / ha), hfirst=float(np.nanmean(hf)), new_cap=new / len(cc))
    band.append(d)
gmax = max(c['gain'] for c in caps)
rs = np.random.default_rng(7)
draws = np.stack([rs.normal(d['gain'], d['gain_sd'] / math.sqrt(d['n']), 200000) for d in band], 1)
pbest = np.bincount(draws.argmax(1), minlength=NB) / draws.shape[0]
for b, d in enumerate(band):
    if d is None:
        continue
    d['pbest'] = float(pbest[b])
    d['ucb'] = d['gain'] / gmax + math.sqrt(2 * math.log(Ntot) / d['n'])
    print(f"  {BAND_LAB[b]:10s} P(best mean) = {d['pbest']:.3f}; UCB bits = {d['gain'] + gmax*math.sqrt(2*math.log(Ntot)/d['n']):.0f}")
print(f'reward scale (largest single-capture gain) {gmax:.0f} bits; N = {Ntot}')
for b, d in enumerate(band):
    print(f"  {BAND_LAB[b]:10s} n={d['n']:2d} gsd={d['gsd']:.3f} ha={d['ha']:7.1f} det/ha={d['det_ha']:6.2f} new/ha={d['new_ha']:6.2f} "
          f"det/cap={d['det_cap']:6.1f} new/cap={d['new_cap']:6.1f} gain={d['gain']:7.1f} ({d['gain_sd']:.1f}) gain/ha={d['gain_ha']:6.2f} "
          f"Hfirst={d['hfirst']:.2f} ucb={d['ucb']:.2f}")
print('per capture: t | gsd | ha | det | new | rehit | miss | gain_new | gain_rev')
for c in caps:
    print(f"  {c['captured_at'][5:16]} {c['gsd']:.3f} {c['ha']:6.1f} {c['n_det']:4.0f} {c['k_new']:4d} {c['k_rev']:4d} {c['k_miss']:4d} "
          f"{c['gain_new']:7.1f} {c['gain_rev']:6.1f}")

# ---------------------------------------------------------------- acquisition value per (cell, zoom band)
PX_EDGES = [64, 256, 1024, 4096, 16384]
PX_RATE = np.array([0.0, 0.095, 0.286, 0.457, 0.750, 0.842])   # measured re-find rate by mask size (Fig. 1a)


def refind(px):
    return PX_RATE[np.searchsorted(PX_EDGES, px, side='right')]


G = np.array([d['gsd'] if d else np.nan for d in band])
RHO = np.array([d['det_ha'] if d else 0.0 for d in band])
GNEW = np.array([HMAX - d['hfirst'] if d else 0.0 for d in band])
SIDE = np.sqrt(npx) * G                     # footprint side in metres for a square image
print('band footprints (m):', SIDE.round(0), ' = hectares', (SIDE ** 2 / 1e4).round(1))


def value_maps(Hcur, zbest, cov, parts=False):
    """Expected category information (bits) from one capture centred on each cell, per zoom band."""
    V = np.zeros((NB, ny, nx)); VR = np.zeros((NB, ny, nx)); VN = np.zeros((NB, ny, nx))
    for z in range(NB):
        if not np.isfinite(G[z]):
            continue
        rev = KAPPA * np.bincount(flat, weights=Hcur * refind(area / G[z] ** 2), minlength=nx * ny).reshape(ny, nx)
        rho_prev = np.where(cov, RHO[np.clip(zbest, 0, NB - 1)], 0.0)
        new = CELL_HA * np.maximum(0.0, RHO[z] - rho_prev) * GNEW[z]
        w = SIDE[z] / CELL
        k = max(1, int(round(w)))
        sc = k * k * (w / k) ** 2
        VR[z] = uniform_filter(rev, size=k, mode='constant', cval=0.0) * sc     # nothing known outside the grid
        VN[z] = uniform_filter(new, size=k, mode='nearest') * sc                 # outside the grid is unexplored too
        V[z] = VR[z] + VN[z]
    return (V, VR, VN) if parts else V


V0, VR0, VN0 = value_maps(H.copy(), np.where(covered, best_band, 0), covered, parts=True)
Vbest = V0.max(axis=0)
Zbest = V0.argmax(axis=0)
VRbest = VR0.max(axis=0); VNbest = VN0.max(axis=0)
print('value map: best-arm bits/capture quantiles', np.quantile(Vbest, [.1, .5, .9, 1]).round(0))
print('best arm share of cells:', {BAND_LAB[b]: round(float((Zbest == b).mean()), 3) for b in range(NB)})
print('best arm share, covered cells:', {BAND_LAB[b]: round(float((Zbest[covered] == b).mean()), 3) for b in range(NB)})
print('max value per band:', V0.reshape(NB, -1).max(1).round(0))
print('revisit value: max per band', VR0.reshape(NB, -1).max(1).round(0), '; best-band quantiles over covered cells',
      np.quantile(VRbest[covered], [.5, .9, .99, 1]).round(0), '; band of the max revisit cell', BAND_LAB[int(VR0.reshape(NB, -1).max(1).argmax())])
print('discovery value: per band on unexplored ground', (SIDE ** 2 / 1e4 * RHO * GNEW).round(0), '; best-band quantiles',
      np.quantile(VNbest, [.1, .5, .9, 1]).round(0))
fine_seen = covered & (best_band <= 1)
print(f'cells seen at 0.25 m or finer: {int(fine_seen.sum())} of {nx*ny}; captures of {SIDE[1]**2/1e4:.1f} ha to tile the rest: '
      f'{(nx*ny - fine_seen.sum())*CELL_HA/(SIDE[1]**2/1e4):.0f}; share of cells where revisit beats discovery: '
      f'{float((VRbest > VNbest).mean()):.3f}; among covered {float((VRbest > VNbest)[covered].mean()):.3f}')

# greedy batch of the next captures with expected updates
Hcur = H.copy(); zb = np.where(covered, best_band, 0); cov = covered.copy()
plan = []
cx = (np.arange(nx) + 0.5) * CELL; cy = (np.arange(ny) + 0.5) * CELL
ex = (lon - LON0) * MX; ey = (lat - LAT0) * MY
for step in range(12):
    V = value_maps(Hcur, zb, cov)
    z, j, i = np.unravel_index(V.argmax(), V.shape)
    s = SIDE[z]
    x0, y0 = cx[i] - s / 2, cy[j] - s / 2
    plan.append((step + 1, int(z), x0, y0, s, float(V[z, j, i])))
    inside = (ex >= x0) & (ex < x0 + s) & (ey >= y0) & (ey < y0 + s)
    Hcur[inside] *= (1 - KAPPA * refind(area[inside] / G[z] ** 2))
    cm = (cx[None, :] >= x0) & (cx[None, :] < x0 + s) & (cy[:, None] >= y0) & (cy[:, None] < y0 + s)
    zb = np.where(cm, np.where(cov, np.minimum(zb, z), z), zb)
    cov = cov | cm
print('greedy plan (step, band, x0 km, y0 km, side m, expected bits):')
for p in plan:
    print(f'  {p[0]:2d} {BAND_LAB[p[1]]:10s} {p[2]/1000:5.2f} {p[3]/1000:5.2f} {p[4]:6.0f} {p[5]:8.0f}')
tot_bits = float(H.sum())
print(f'total category entropy in store {tot_bits:.0f} bits; plan expected gain {sum(p[5] for p in plan):.0f} bits')

# ================================================================ plotting helpers
def base(ax, title, ylab=False):
    ax.set_facecolor(NODATA)
    ax.set_title(title, pad=3)
    ax.set_xlabel('east (km)', labelpad=1)
    if ylab:
        ax.set_ylabel('north (km)', labelpad=1)
    else:
        ax.set_yticklabels([])
    ax.set_xticks([0, 1, 2, 3, 4, 5]); ax.set_yticks(range(0, 8))
    ax.set_xlim(EXT[0], EXT[1]); ax.set_ylim(EXT[2], EXT[3])
    ax.set_aspect('equal')


def show(ax, a, cmap, norm=None, vmin=None, vmax=None):
    return ax.imshow(np.ma.masked_invalid(a), origin='lower', extent=EXT, cmap=cmap, norm=norm,
                     vmin=vmin, vmax=vmax, interpolation='nearest')


def cbar(fig, im, ax, label, ticks=None, ticklabels=None, extend='neither'):
    cb = fig.colorbar(im, ax=ax, orientation='horizontal', fraction=0.045, pad=0.085, aspect=28, extend=extend)
    cb.set_label(label, labelpad=1)
    cb.outline.set_linewidth(0.4)
    if ticks is not None:
        cb.set_ticks(ticks)
    if ticklabels is not None:
        cb.set_ticklabels(ticklabels)
    cb.ax.tick_params(length=1.5, width=0.4)
    if ticklabels is not None and max(len(t) for t in ticklabels) > 4:
        cb.ax.tick_params(labelsize=5.4)       # the five GSD band labels are wide
    return cb


def save(fig, name):
    fig.savefig(f'{F}/{name}.pdf', bbox_inches='tight', pad_inches=0.02)
    fig.savefig(f'{F}/{name}.png', dpi=170, bbox_inches='tight', pad_inches=0.02)
    plt.close(fig)
    print('wrote', name)


def discrete(colors):
    cm = ListedColormap(colors)
    return cm, BoundaryNorm(np.arange(len(colors) + 1) - 0.5, len(colors))


BAND_COL = ['#440154', '#3b528b', '#21918c', '#5ec962', '#fde725']
BAND_TEX = ['<0.15', '0.15–0.25', '0.25–0.40', '0.40–0.70', '≥0.70']
FW = 7.16

# ---------------------------------------------------------------- Fig: coverage
fig, axs = plt.subplots(1, 3, figsize=(FW, 3.95), constrained_layout=True)
lk = np.where(covered, np.minimum(looks, 5) - 1, np.nan)
cm, nm_ = discrete(['#c6dbef', '#6baed6', '#3182bd', '#08519c', '#08306b'])
base(axs[0], '(a) Looks: captures covering the cell', True)
im = show(axs[0], lk, cm, nm_)
cbar(fig, im, axs[0], 'number of SAM 3 captures', ticks=range(5), ticklabels=['1', '2', '3', '4', '5+'])
cm, nm_ = discrete(BAND_COL)
base(axs[1], '(b) Finest ground sample distance')
im = show(axs[1], np.where(covered, best_band, np.nan), cm, nm_)
cbar(fig, im, axs[1], 'finest GSD so far (m per pixel)', ticks=range(5), ticklabels=BAND_TEX)
base(axs[2], '(c) Objects in the world model')
dd = np.where(n_ent > 0, density, np.nan)
im = show(axs[2], dd, 'magma_r', LogNorm(1, 100))
axs[2].imshow(np.where(covered & (n_ent == 0), 1.0, np.nan), origin='lower', extent=EXT,
              cmap=ListedColormap(['#ffffff']), interpolation='nearest')
cbar(fig, im, axs[2], 'entities per hectare', extend='max')
save(fig, 'map_coverage')

# ---------------------------------------------------------------- Fig: uncertainty
fig, axs = plt.subplots(1, 3, figsize=(FW, 3.95), constrained_layout=True)
base(axs[0], '(a) Share of objects with no category', True)
im = show(axs[0], unk_share, 'cividis', vmin=0, vmax=1)
cbar(fig, im, axs[0], 'share of entities labelled unknown')
base(axs[1], '(b) Mean category entropy per object')
im = show(axs[1], H_mean, 'viridis', vmin=1.5, vmax=3.5)
cbar(fig, im, axs[1], 'bits (maximum %.2f)' % HMAX, extend='both')
base(axs[2], '(c) Category entropy per unit area')
hmass = np.where(covered & (n_ent > 0), H_mass, np.nan)
im = show(axs[2], hmass, 'inferno_r', LogNorm(1, 200))
axs[2].imshow(np.where(covered & (n_ent == 0), 1.0, np.nan), origin='lower', extent=EXT,
              cmap=ListedColormap(['#ffffff']), interpolation='nearest')
cbar(fig, im, axs[2], 'bits per hectare', extend='both')
save(fig, 'map_uncertainty')

# ---------------------------------------------------------------- Fig: categories
SHOW = [('house', 'House'), ('building', 'Building'), ('vehicle', 'Vehicle'), ('tree', 'Tree'),
        ('pool', 'Pool'), ('solar_panel', 'Solar panel'), ('road', 'Road'), ('unknown', 'Unknown')]
have = set(cats)
SHOW = [s for s in SHOW if s[0] in have]
print('categories present:', sorted(have))
fig, axs = plt.subplots(2, 4, figsize=(FW, 5.55), constrained_layout=True)
for k, (key, lab) in enumerate(SHOW[:8]):
    ax = axs.flat[k]
    cnt = cellsum(mask=(cat == key))
    a = np.where(covered & (cnt > 0), cnt / CELL_HA, np.nan)
    vmax = max(2.0, float(np.nanquantile(a, 0.98)))
    base(ax, f'{lab} ($n$ = {int(cnt.sum()):,})', k % 4 == 0)
    if k < 4:
        ax.set_xlabel(''); ax.set_xticklabels([])
    ax.imshow(np.where(covered, 1.0, np.nan), origin='lower', extent=EXT, cmap=ListedColormap(['#ffffff']),
              interpolation='nearest')
    im = show(ax, a, 'YlGnBu' if key != 'unknown' else 'YlOrRd', vmin=0, vmax=vmax)
    cb = fig.colorbar(im, ax=ax, orientation='horizontal', fraction=0.045, pad=0.03 if k < 4 else 0.11, aspect=24, extend='max')
    cb.outline.set_linewidth(0.4); cb.ax.tick_params(length=1.5, width=0.4)
    cb.set_label('per hectare', labelpad=1)
    print(f'  {key}: cells with any {int((cnt>0).sum())}, max/ha {np.nanmax(a):.0f}, colour max {vmax:.1f}')
save(fig, 'map_categories')

# ---------------------------------------------------------------- Fig: GP trait map (from the MCP trait_map tool)
tj = json.load(open(f'{D}/trait_house.json', encoding='utf-8'))
g = tj['grid']
gx, gy = g['nx'], g['ny']
val = np.array(g['value'], float).reshape(gy, gx)
sd = np.array(g['sd'], float).reshape(gy, gx)
# orientation: find which row order puts explained mass where the houses are
expl = np.array(g['explained'], float).reshape(gy, gx)
hm_ = (cat == 'house') & (pex >= 0.5) & (lon >= g['west']) & (lon <= g['east']) & (lat >= g['south']) & (lat <= g['north'])
hx = np.clip(((lon[hm_] - g['west']) / (g['east'] - g['west']) * gx).astype(int), 0, gx - 1)
hy = np.clip(((lat[hm_] - g['south']) / (g['north'] - g['south']) * gy).astype(int), 0, gy - 1)
south_first = expl[hy, hx].mean(); north_first = expl[gy - 1 - hy, hx].mean()
print(f'trait grid: explained at house cells if rows run south-to-north {south_first:.2f}, north-to-south {north_first:.2f}; houses {hm_.sum()}')
if north_first > south_first:
    val, sd, expl = val[::-1], sd[::-1], expl[::-1]
gext = [(g['west'] - LON0) * MX / 1000, (g['east'] - LON0) * MX / 1000, (g['south'] - LAT0) * MY / 1000, (g['north'] - LAT0) * MY / 1000]
print('gp:', {k: tj['gp'][k] for k in ('lengthscale_m', 'signal_sd', 'noise_sd', 'noise_share', 'prior_median', 'n')},
      'sd range', sd.min(), sd.max(), 'share of grid with sd > 0.9 signal_sd', float((sd > 0.9 * tj['gp']['signal_sd']).mean()))
fig, axs = plt.subplots(1, 2, figsize=(3.5, 2.5), constrained_layout=True)
for ax, a, ttl, cmn, lab, kw in ((axs[0], val, '(a) Median house footprint', 'viridis', 'm$^2$', dict(norm=LogNorm(130, 800))),
                                 (axs[1], sd, '(b) Posterior sd', 'magma', 'sd of log$_{10}$ area', dict(vmin=0.05, vmax=tj['gp']['signal_sd']))):
    ax.set_title(ttl, pad=3)
    im = ax.imshow(a, origin='lower', extent=gext, cmap=cmn, interpolation='nearest', **kw)
    ax.set_xlabel('east (km)', labelpad=1); ax.set_aspect('equal')
    ax.set_xticks([1, 2, 3, 4, 5])
    cb = fig.colorbar(im, ax=ax, orientation='horizontal', fraction=0.05, pad=0.12, aspect=22)
    cb.set_label(lab, labelpad=1); cb.outline.set_linewidth(0.4)
    if ax is axs[0]:
        cb.set_ticks([150, 300, 600]); cb.set_ticklabels(['150', '300', '600']); cb.ax.minorticks_off()
    else:
        cb.set_ticks([0.05, 0.10, 0.15])
    cb.ax.tick_params(length=1.5, width=0.4, which='both')
axs[0].set_ylabel('north (km)', labelpad=1); axs[1].set_yticklabels([])
save(fig, 'map_gp_house')

# ---------------------------------------------------------------- Fig: yield against zoom
fig, axs = plt.subplots(1, 2, figsize=(3.5, 1.95), constrained_layout=True)
gs = np.array([c['gsd'] for c in caps])
dh = np.array([c['n_det'] / c['ha'] for c in caps])
gn = np.array([c['gain'] for c in caps])
bcol = [BAND_COL[c['band']] for c in caps]
axs[0].scatter(gs, dh, s=9, c=bcol, edgecolor='k', linewidth=0.25)
axs[0].set_xscale('log'); axs[0].set_yscale('log')
axs[0].set_title('(a) Objects found per hectare', pad=3)
axs[0].set_ylabel('detections per hectare', labelpad=1)
axs[1].scatter(gs, np.maximum(gn, 1), s=9, c=bcol, edgecolor='k', linewidth=0.25)
axs[1].set_xscale('log')
axs[1].set_title('(b) Information per capture', pad=3)
axs[1].set_ylabel('bits per capture', labelpad=1)
for ax in axs:
    ax.set_xlabel('GSD (m per pixel)', labelpad=1)
    ax.set_xticks([0.05, 0.1, 0.2, 0.5, 1]); ax.set_xticklabels(['0.05', '0.1', '0.2', '0.5', '1'])
    ax.minorticks_off() if ax is axs[1] else None
    ax.grid(True, color='0.88', linewidth=0.4); ax.set_axisbelow(True)
for b, d in enumerate(band):
    if d:
        axs[1].plot([d['gsd'] * 0.8, d['gsd'] * 1.25], [d['gain']] * 2, color='k', linewidth=1.0)
sl = np.polyfit(np.log10(gs), np.log10(dh), 1)
xx = np.array([0.04, 1.6])
axs[0].plot(xx, 10 ** (sl[1] + sl[0] * np.log10(xx)), color='k', linewidth=0.7, linestyle='--', zorder=0)
axs[0].text(0.32, 40, 'slope %.1f' % sl[0], fontsize=6.5)
axs[1].set_ylim(0, 420)
save(fig, 'yield_zoom')
res = np.log10(dh) - (sl[1] + sl[0] * np.log10(gs))
print(f'log-log slope of detections per hectare against GSD: {sl[0]:.2f} (intercept {10**sl[1]:.2f} at 1 m); '
      f'R2 {1 - res.var()/np.log10(dh).var():.2f}; residual sd {res.std():.2f} dex (factor {10**res.std():.2f})')

# ---------------------------------------------------------------- Fig: acquisition value
fig, axs = plt.subplots(1, 3, figsize=(FW, 3.95), constrained_layout=True)
vtop = 300.0
base(axs[0], '(a) Revisit: known objects', True)
im = show(axs[0], VRbest, 'magma', vmin=0, vmax=vtop)
cbar(fig, im, axs[0], 'expected bits per capture', extend='max')
base(axs[1], '(b) Discovery: objects not yet seen')
im = show(axs[1], VNbest, 'magma', vmin=0, vmax=vtop)
cbar(fig, im, axs[1], 'expected bits per capture', extend='max')
cm, nm_ = discrete(BAND_COL)
base(axs[2], '(c) Next twelve captures, greedy')
axs[2].imshow(np.where(covered, 1.0, np.nan), origin='lower', extent=EXT, cmap=ListedColormap(['#ffffff']), interpolation='nearest')
for p in plan:
    axs[2].add_patch(Rectangle((p[2] / 1000, p[3] / 1000), p[4] / 1000, p[4] / 1000, facecolor=BAND_COL[p[1]],
                               edgecolor='k', linewidth=0.5, alpha=0.55))
    axs[2].text((p[2] + p[4] / 2) / 1000, (p[3] + p[4] / 2) / 1000, str(p[0]), ha='center', va='center', fontsize=6.5,
                color='k', fontweight='bold')
sm = plt.cm.ScalarMappable(cmap=cm, norm=nm_)
cbar(fig, sm, axs[2], 'GSD band of the planned capture', ticks=range(5), ticklabels=BAND_TEX)
save(fig, 'map_priority')

# ---------------------------------------------------------------- rover (path frame; deliberately not a geographic map)
import datetime as _dt


def tsec(s):
    t0 = _dt.datetime.strptime(s[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=_dt.timezone.utc).timestamp()
    rest, j = s[19:], 1
    if rest.startswith('.'):
        while j < len(rest) and rest[j].isdigit():
            j += 1
        t0 += float('0' + rest[:j])
    return t0


rd = rows('readings.csv')
days = sorted({r['day'] for r in rd})
T = np.array([tsec(r['captured']) for r in rd])
E = np.array([fnum(r['e']) for r in rd]); Nn = np.array([fnum(r['n']) for r in rd])
TE = np.array([fnum(r['te']) for r in rd])
day = np.array([r['day'] for r in rd]); nir = np.array([fnum(r['nir_red']) for r in rd])
rng = np.array([fnum(r['range_m']) for r in rd])
hasT = np.isfinite(TE) & np.isfinite(E)
print('rover targets by day:', {d: int((hasT & (day == d)).sum()) for d in days})
drive = max(days, key=lambda d: (np.nanstd(E[day == d]) + np.nanstd(Nn[day == d])) if np.isfinite(E[day == d]).any() else -1)
idx = np.where((day == drive) & np.isfinite(E))[0]
idx = idx[np.argsort(T[idx], kind='stable')]
step = np.hypot(np.diff(E[idx]), np.diff(Nn[idx])); dt = np.diff(T[idx])
good = step >= 1.0
# Path distance with a 20 m anchor: position wander while the rover is stopped (several metres
# between readings) must not count as driving. Distance is added only once the rover is 20 m
# from the last anchor, so every reading taken at one stop shares one path position.
def anchored(D0):
    S_ = np.full(len(rd), np.nan)
    s_run, ax_, ay_ = 0.0, E[idx[0]], Nn[idx[0]]
    S_[idx[0]] = 0.0
    an = [1]
    for k in idx[1:]:
        d = math.hypot(E[k] - ax_, Nn[k] - ay_)
        if d >= D0:
            s_run += d; ax_, ay_ = E[k], Nn[k]; an.append(0)
        an[-1] += 1
        S_[k] = s_run
    return S_, np.array(an)


for D_ in (10.0, 20.0, 30.0, 40.0, 60.0):
    S_, an_ = anchored(D_)
    print(f'  anchor {D_:.0f} m: path {np.nanmax(S_):.0f} m, positions {len(an_)}, positions with 10+ readings {int((an_>=10).sum())} '
          f'holding {int(an_[an_>=10].sum())}; largest {np.sort(an_)[::-1][:4].tolist()}')
D0 = 30.0
S, anchor_n = anchored(D0)
total = float(np.nanmax(S))
print(f'drive day {drive}: {len(idx)} positioned readings over {(T[idx].max()-T[idx].min())/60:.0f} min; path length {total:.0f} m with a '
      f'{D0:.0f} m anchor (raw sum of steps {step.sum():.0f} m); {len(anchor_n)} path positions, {int((anchor_n>=10).sum())} with 10 or more readings '
      f'holding {int(anchor_n[anchor_n>=10].sum())} readings; largest {np.sort(anchor_n)[::-1][:5].tolist()}')
tpos = defaultdict(int)
for k in np.where(hasT & (day == drive))[0]:
    tpos[round(float(S[k]), 1)] += 1
tp = sorted(tpos.values(), reverse=True)
print(f'  drive-day targets by path position: {len(tp)} positions; largest {tp[:6]}; positions with one target {sum(1 for x in tp if x == 1)}; '
      f'targets at positions with 10 or more: {sum(x for x in tp if x >= 10)}')
SEG = 100.0
nseg = int(math.ceil(total / SEG))
seg = np.clip((S / SEG), 0, nseg - 1)
tt = hasT & (day == drive)
segi = np.where(np.isfinite(S), np.floor(np.nan_to_num(seg)).astype(int), -1)
n_all = np.bincount(segi[idx], minlength=nseg)
n_tgt = np.bincount(segi[tt], minlength=nseg)
wi = tt & np.isfinite(nir)
n_idx = np.bincount(segi[wi], minlength=nseg)
n_grn = np.bincount(segi[wi & (nir > 0.14)], minlength=nseg)
al, be = 1.0 + n_grn, 1.0 + n_idx - n_grn
pm = al / (al + be); psd = np.sqrt(al * be / ((al + be) ** 2 * (al + be + 1)))
Nidx = int(n_idx.sum())
ucb = np.where(n_idx > 0, n_grn / np.maximum(n_idx, 1) + np.sqrt(2 * math.log(max(Nidx, 2)) / np.maximum(n_idx, 1)), np.inf)
print(f'{nseg} path segments of {SEG:.0f} m; drive-day targets {int(n_tgt.sum())}, with index {Nidx}, green {int(n_grn.sum())} '
      f'({100*n_grn.sum()/max(1,Nidx):.0f}%); segments with no target {int((n_tgt==0).sum())}, no index {int((n_idx==0).sum())}, '
      f'one or two index readings {int(((n_idx>0)&(n_idx<=2)).sum())}; max targets in a segment {int(n_tgt.max())}; '
      f'top 3 segments hold {100*np.sort(n_tgt)[::-1][:3].sum()/max(1,n_tgt.sum()):.0f}% of drive-day targets')
top3 = np.argsort(-n_tgt)[:3]
m3 = tt & np.isin(segi, top3)
print(f'top three segments {sorted(top3.tolist())}: targets {int(m3.sum())}, median range {np.nanmedian(rng[m3]):.1f} m '
      f'(q10 {np.nanquantile(rng[m3],.1):.1f}, q90 {np.nanquantile(rng[m3],.9):.1f}), green {int((nir[m3]>0.14).sum())} of '
      f'{int(np.isfinite(nir[m3]).sum())}; per segment green/idx {[(int(n_grn[k]), int(n_idx[k])) for k in sorted(top3.tolist())]}; '
      f'posterior sd there {psd[sorted(top3.tolist())].round(3).tolist()}')
spd = np.array([fnum(r['speed_mps']) for r in rd])
i3 = idx[np.isin(segi[idx], top3)]
print(f'  in those segments: {len(i3)} readings over {(T[i3].max()-T[i3].min())/60:.1f} min; speed median {np.nanmedian(spd[i3]):.2f} '
      f'(q10 {np.nanquantile(spd[i3],.1):.2f}, q90 {np.nanquantile(spd[i3],.9):.2f}) m/s; net displacement '
      f'{math.hypot(E[i3[-1]]-E[i3[0]], Nn[i3[-1]]-Nn[i3[0]]):.0f} m; position spread sd {np.hypot(E[i3].std(), Nn[i3].std()):.1f} m; '
      f'distinct ranges {len(set(np.round(rng[i3][np.isfinite(rng[i3])],2).tolist()))}')
sp_i = spd[idx]
print(f'  drive day: readings with speed < 0.5 m/s: {int((np.nan_to_num(sp_i, nan=0) < 0.5).sum())} of {len(idx)}; '
      f'speed quantiles {np.nanquantile(sp_i,[.1,.5,.9]).round(2).tolist()}')
gaps = np.sort(dt)[::-1][:6]
print('  largest time gaps between drive-day readings (min):', (gaps / 60).round(1).tolist(), '; median gap s', float(np.median(dt)))
mpx = np.array([c['ha'] * 1e4 / c['gsd'] ** 2 / 1e6 for c in caps])
print(f'image megapixels: q10 {np.quantile(mpx,.1):.2f}, median {np.median(mpx):.2f}, q90 {np.quantile(mpx,.9):.2f}, min {mpx.min():.2f}, max {mpx.max():.2f}; '
      f'corr with log GSD {np.corrcoef(np.log(gs), mpx)[0,1]:.2f}; share within 10% of the median {np.mean(np.abs(mpx/np.median(mpx)-1)<0.1):.2f}')
fine_ha = np.array([c['ha'] for c in caps if c['band'] == 0])
print(f'footprint of <0.15 m captures: median {np.median(fine_ha):.1f} ha, max {fine_ha.max():.1f}; under 4 ha: {int((fine_ha<4).sum())} of {len(fine_ha)}')
print('targets per segment:', n_tgt.tolist())
print('posterior sd per segment:', psd.round(2).tolist())
fin_ucb = np.where(np.isfinite(ucb), ucb, -1)
print('highest finite UCB segments:', [(int(k), round(float(fin_ucb[k]), 2), int(n_idx[k])) for k in np.argsort(-fin_ucb)[:5]])
print(f'range of drive-day targets: median {np.nanmedian(rng[tt]):.1f} m, q10 {np.nanquantile(rng[tt],.1):.1f}, q90 {np.nanquantile(rng[tt],.9):.1f}')

fig, axs = plt.subplots(3, 1, figsize=(3.5, 3.55), sharex=True, constrained_layout=True,
                        gridspec_kw={'height_ratios': [1.25, 0.9, 1.0]})
ax = axs[0]
no = tt & ~np.isfinite(nir)
ax.scatter(S[no] / 1000, rng[no], s=5, color='0.6', linewidth=0, zorder=2)
scm = ax.scatter(S[wi] / 1000, rng[wi], s=8, c=nir[wi], cmap='RdYlGn', vmin=-0.2, vmax=0.5, zorder=3,
                 linewidth=0.2, edgecolor='k')
ax.set_yscale('log'); ax.set_ylim(0.6, 150)
ax.set_yticks([1, 10, 100]); ax.set_yticklabels(['1', '10', '100'])
ax.set_ylabel('laser range (m)', labelpad=1)
ax.set_title('(a) Laser targets along the drive', pad=3)
ax = axs[1]
xs = (np.arange(nseg) + 0.5) * SEG / 1000
ax.bar(xs, n_all, width=SEG / 1000 * 0.9, color='0.82', linewidth=0, label='keyframes')
ax.bar(xs, n_tgt, width=SEG / 1000 * 0.9, color='#2c6fbb', linewidth=0, label='laser targets')
ax.set_yscale('symlog', linthresh=1); ax.set_ylim(0, max(2, n_all.max()) * 1.6)
ax.set_yticks([0, 1, 10, 100]); ax.set_yticklabels(['0', '1', '10', '100'])
ax.set_ylabel('per 100 m', labelpad=1)
ax.set_title('(b) Samples per 100 m of path', pad=3)
ax.legend(fontsize=6, frameon=False, ncol=2, loc='upper right', handlelength=1.0, borderaxespad=0.1, columnspacing=1.0)
ax = axs[2]
have = n_idx > 0
for k in np.where(~have)[0]:
    ax.axvspan(k * SEG / 1000, (k + 1) * SEG / 1000, color='0.9', linewidth=0)
ax.errorbar(xs[have], pm[have], yerr=psd[have], fmt='o', ms=2.6, color='#1a7f37', ecolor='0.35', elinewidth=0.6, capsize=0)
ax.axhline(n_grn.sum() / max(1, Nidx), color='k', linewidth=0.5, linestyle='--')
ax.set_ylim(-0.05, 1.05); ax.set_yticks([0, 0.5, 1])
ax.set_ylabel('green share', labelpad=1)
ax.set_xlabel('distance along the drive (km)', labelpad=1)
ax.set_title('(c) Green share per segment, mean $\\pm$ sd', pad=3)
ax.set_xlim(0, nseg * SEG / 1000)
for ax in axs:
    ax.grid(True, axis='y', color='0.9', linewidth=0.4); ax.set_axisbelow(True)
cb = fig.colorbar(scm, ax=axs[0], location='top', fraction=0.09, pad=0.2, aspect=40, extend='both')
cb.set_label('NIR/red index at the target', labelpad=2); cb.outline.set_linewidth(0.4); cb.ax.tick_params(length=1.5, width=0.4)
save(fig, 'rover_strip')
print('done')

"""Assumption A2 of arXiv 2604.20887 on Tempe's street graph (OSM drivable network, city outline)."""
import json
import os

import django
django.setup()
import numpy as np
import networkx as nx
import osmnx as ox
import shapely
from shapely import wkt as _wkt

from deepgis_xr.apps.scene_store.models import Zone

D = '/tmp/topo_work'
zone = Zone.objects.get(slug='az/tempe') if Zone.objects.filter(slug='az/tempe').exists() else Zone.objects.first()
gf = next(f.name for f in Zone._meta.fields if f.get_internal_type().endswith(('PolygonField', 'GeometryField')))
poly = _wkt.loads(getattr(zone, gf).wkt)
print('zone', zone.slug, poly.geom_type if poly else None)
gml = f'{D}/osm_tempe_drive.graphml'
if not os.path.exists(gml):
    gml = f'{D}/osm_drive.graphml'     # the viewed ground plus ~200 m, fetched by roads.py
    print('using', gml)
if os.path.exists(gml):
    G = ox.load_graphml(gml)
else:
    import time
    G = None
    for attempt, ep in enumerate(['https://overpass.kumi.systems/api', 'https://overpass.private.coffee/api',
                                  'https://overpass-api.de/api', 'https://overpass.kumi.systems/api']):
        try:
            ox.settings.overpass_endpoint = ep
            G = ox.graph_from_polygon(poly, network_type='drive', simplify=True, retain_all=True)
            break
        except Exception as e:
            print('overpass', ep, type(e).__name__, str(e)[:80], flush=True)
            time.sleep(20 * (attempt + 1))
    ox.save_graphml(G, gml)
Gm = ox.project_graph(G.to_undirected(), to_crs='EPSG:32612')
S = nx.Graph(Gm)
S.remove_edges_from(list(nx.selfloop_edges(S)))
b0 = nx.number_connected_components(S)
print('city graph V', S.number_of_nodes(), 'E', S.number_of_edges(), 'beta0', b0,
      'beta1', S.number_of_edges() - S.number_of_nodes() + b0)
xy = {n: (d['x'], d['y']) for n, d in Gm.nodes(data=True)}
X = np.array([xy[n] for n in S.nodes]); nodes = list(S.nodes)


def a2(H):
    H = nx.convert_node_labels_to_integers(H)
    V, E = H.number_of_nodes(), H.number_of_edges()
    b1 = E - V + 1
    if b1 < 2 or V > 1800:
        return None
    L = nx.laplacian_matrix(H).toarray().astype(float)
    lam, Phi = np.linalg.eigh(L)
    U = np.zeros((V, b1))
    for i, cyc in enumerate(nx.cycle_basis(H)):
        U[cyc, i] = 1.0 / np.sqrt(len(cyc))
    rU = int(np.linalg.matrix_rank(U))
    Q = np.linalg.qr(U)[0][:, :rU]
    kmin = 1 + b1
    sv = np.linalg.svd(Phi[:, :kmin].T @ Q, compute_uv=False)
    rank_k = int((sv > 1e-8).sum())
    k_full = kmin
    while k_full <= V and np.linalg.matrix_rank(Phi[:, :k_full].T @ Q, tol=1e-8) < rU:
        k_full += 1
    lens = [len(c) for c in nx.cycle_basis(H)]
    return {'V': V, 'E': E, 'beta1': b1, 'kmin_over_V': round(kmin / V, 3), 'rank_U': rU,
            'rank_at_kmin': rank_k, 'rho': float(sv.min()) if len(sv) >= rU else 0.0,
            'extra_modes': k_full - kmin, 'lmin': min(lens), 'gamma': max(lens) / min(lens),
            'gap': float(lam[kmin] - lam[kmin - 1]) if kmin < V else None}


rng = np.random.default_rng(11)
res = {}
minx, miny = X.min(0); maxx, maxy = X.max(0)
for W in (400.0, 800.0, 1600.0):
    rows = []
    tries = 0
    while len(rows) < 25 and tries < 400:
        tries += 1
        x0 = rng.uniform(minx, maxx - W); y0 = rng.uniform(miny, maxy - W)
        m = (X[:, 0] >= x0) & (X[:, 0] < x0 + W) & (X[:, 1] >= y0) & (X[:, 1] < y0 + W)
        if m.sum() < 10:
            continue
        H = S.subgraph([nodes[i] for i in np.where(m)[0]])
        H = H.subgraph(max(nx.connected_components(H), key=len)).copy()
        r = a2(H)
        if r:
            rows.append(r)
    a = lambda k: np.array([r[k] for r in rows], float)
    res[f'{W:.0f} m'] = {
        'n_windows': len(rows), 'V_median': float(np.median(a('V'))),
        'beta1_median': float(np.median(a('beta1'))),
        'kmin_over_V_q10_q50_q90': np.quantile(a('kmin_over_V'), [.1, .5, .9]).round(3).tolist(),
        'rank_held_share': float(np.mean(a('rank_at_kmin') >= a('rank_U'))),
        'rho_q10_q50_q90': np.quantile(a('rho'), [.1, .5, .9]).round(4).tolist(),
        'rho_below_0.01_share': float(np.mean(a('rho') < 0.01)),
        'extra_modes_max': int(a('extra_modes').max()),
        'lmin_median': float(np.median(a('lmin'))), 'gamma_median': float(np.median(a('gamma'))),
        'corr_log_rho_log_V': round(float(np.corrcoef(np.log(np.maximum(a('rho'), 1e-12)), np.log(a('V')))[0, 1]), 2)}
    print(W, res[f'{W:.0f} m'], flush=True)
json.dump({'city_graph': {'V': S.number_of_nodes(), 'E': S.number_of_edges(), 'beta0': b0},
           'windows': res}, open(f'{D}/a2.json', 'w'), indent=1)
print('wrote a2.json')

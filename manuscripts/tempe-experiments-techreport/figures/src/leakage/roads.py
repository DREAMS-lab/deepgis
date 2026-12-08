"""Road topology: the twin's road layer against OpenStreetMap, and assumption A2 on street graphs.

Read-only on the store. OSM is fetched once through osmnx and cached in /tmp/topo_work.
"""
import json
import math
import os

import django
django.setup()
import numpy as np
import networkx as nx
import shapely
from shapely import wkt as _wkt
from shapely.ops import transform, unary_union
from scipy import ndimage
import pyproj

from deepgis_xr.apps.scene_store.models import Capture, Entity

D = '/tmp/topo_work'
out = {}
to_m = pyproj.Transformer.from_crs(4326, 32612, always_xy=True).transform

caps = list(Capture.objects.filter(taxonomy='urban_v1'))
cover_ll = unary_union([_wkt.loads(c.footprint.wkt) for c in caps])
cover = transform(to_m, cover_ll)
out['coverage_ha'] = round(cover.area / 1e4, 1)

roads = list(Entity.objects.filter(taxonomy='urban_v1', retired_at__isnull=True, category='road')
             .values_list('geom', 'p_exists'))
twin = [transform(to_m, _wkt.loads(g.wkt)) for g, p in roads if p >= 0.5]
twin = unary_union([g.buffer(0) for g in twin]).intersection(cover)
out['twin_road_objects'] = len(roads)
out['twin_road_ha'] = round(twin.area / 1e4, 2)
print('coverage ha', out['coverage_ha'], 'road objects', len(roads), 'road ha', out['twin_road_ha'])

# ------------------------------------------------ OSM drivable streets inside the coverage
gml = f'{D}/osm_drive.graphml'
import osmnx as ox
if os.path.exists(gml):
    G = ox.load_graphml(gml)
else:
    G = ox.graph_from_polygon(cover_ll.buffer(0.002), network_type='drive', simplify=True, retain_all=True,
                              truncate_by_edge=True)
    ox.save_graphml(G, gml)
Gu = ox.utils_graph.get_undirected(G) if hasattr(ox, 'utils_graph') else G.to_undirected()
Gm = ox.project_graph(Gu, to_crs='EPSG:32612')
HALF = {'motorway': 12, 'trunk': 10, 'primary': 9, 'secondary': 8, 'tertiary': 6}
lines, widths = [], []
for u, v, d in Gm.edges(data=True):
    geom = d.get('geometry') or shapely.LineString([(Gm.nodes[u]['x'], Gm.nodes[u]['y']),
                                                     (Gm.nodes[v]['x'], Gm.nodes[v]['y'])])
    hw = d.get('highway', 'residential')
    hw = hw[0] if isinstance(hw, list) else hw
    lines.append(geom.buffer(HALF.get(hw.replace('_link', ''), 4.5), cap_style='flat'))
osm = unary_union(lines).intersection(cover)
out['osm_road_ha'] = round(osm.area / 1e4, 2)
inter = twin.intersection(osm).area
out['twin_vs_osm'] = {'share_of_osm_road_area_in_twin': round(inter / osm.area, 3),
                      'share_of_twin_road_area_on_osm': round(inter / twin.area, 3) if twin.area else None}
print('osm road ha', out['osm_road_ha'], out['twin_vs_osm'])

# graph topology of OSM inside the coverage: nodes inside, edges between them
shapely.prepare(cover)
inside = {n for n, d in Gm.nodes(data=True) if cover.contains(shapely.Point(d['x'], d['y']))}
S = nx.Graph(Gm.subgraph(inside))
S.remove_edges_from(list(nx.selfloop_edges(S)))
b0 = nx.number_connected_components(S)
out['osm_graph'] = {'V': S.number_of_nodes(), 'E': S.number_of_edges(), 'beta0': b0,
                    'beta1_cycle_rank': S.number_of_edges() - S.number_of_nodes() + b0}
print('osm graph', out['osm_graph'])


# ------------------------------------------------ raster Betti numbers at several cell sizes
def raster(geom, cell, x0, y1, nx_, ny_):
    from rasterio.features import rasterize
    from rasterio.transform import from_origin
    parts = list(geom.geoms) if hasattr(geom, 'geoms') else [geom]
    return rasterize([(p, 1) for p in parts if not p.is_empty], out_shape=(ny_, nx_),
                     transform=from_origin(x0, y1, cell, cell), fill=0, dtype='uint8').astype(bool)


def betti(fg, inside_cov):
    lab, b0 = ndimage.label(fg, structure=np.ones((3, 3)))
    bg = ~fg
    lb, nb = ndimage.label(bg)                                   # 4-connected complement
    open_ = set(np.unique(lb[~inside_cov])) | set(np.unique(np.r_[lb[0], lb[-1], lb[:, 0], lb[:, -1]]))
    holes = len(set(range(1, nb + 1)) - open_)
    return int(b0), int(holes)


minx, miny, maxx, maxy = cover.bounds
rast = {}
for cell in (2.0, 5.0, 10.0, 20.0):
    nx_, ny_ = int(math.ceil((maxx - minx) / cell)), int(math.ceil((maxy - miny) / cell))
    cov_r = raster(cover, cell, minx, maxy, nx_, ny_)
    r = {}
    for name, g in (('twin', twin), ('osm', osm)):
        fg = raster(g, cell, minx, maxy, nx_, ny_) & cov_r
        b0, b1 = betti(fg, cov_r)
        r[name] = {'beta0': b0, 'beta1': b1, 'ha': round(fg.sum() * cell * cell / 1e4, 1)}
    rast[f'{cell:g} m'] = r
    print(f'{cell:4.0f} m', r, flush=True)
out['raster_betti'] = rast

# twin road pieces: how fragmented
pieces = list(twin.geoms) if hasattr(twin, 'geoms') else [twin]
areas = np.array([p.area for p in pieces])
out['twin_pieces'] = {'n': len(pieces), 'median_m2': round(float(np.median(areas)), 1),
                      'share_of_area_in_largest_piece': round(float(areas.max() / areas.sum()), 3)}
print('twin pieces', out['twin_pieces'])


# ------------------------------------------------ assumption A2 on real street graphs
def a2_window(H):
    H = nx.convert_node_labels_to_integers(H)
    V_, E_ = H.number_of_nodes(), H.number_of_edges()
    b1 = E_ - V_ + 1
    if b1 < 2 or V_ > 1500:
        return None
    L = nx.laplacian_matrix(H).toarray().astype(float)
    lam, Phi = np.linalg.eigh(L)
    U = np.zeros((V_, b1))
    for i, cyc in enumerate(nx.cycle_basis(H)):
        U[cyc, i] = 1.0
    Q, R = np.linalg.qr(U)
    rU = int(np.linalg.matrix_rank(U))
    Q = Q[:, :rU] if rU < b1 else Q
    kmin = 1 + b1
    sv = np.linalg.svd(Phi[:, :kmin].T @ Q, compute_uv=False)
    rank_k = int((sv > 1e-8).sum())
    k_full = None
    for k in range(kmin, V_ + 1):
        if np.linalg.matrix_rank(Phi[:, :k].T @ Q, tol=1e-8) >= rU:
            k_full = k
            break
    return {'V': V_, 'E': E_, 'beta1': b1, 'kmin': kmin, 'kmin_over_V': round(kmin / V_, 3),
            'rank_cycle_indicators': rU, 'rank_at_kmin': rank_k,
            'rho_at_kmin': round(float(sv.min()), 4) if len(sv) >= rU else 0.0,
            'k_for_full_rank': k_full, 'extra_modes': (k_full - kmin) if k_full else None}


a2 = []
W = 800.0
xs = np.arange(minx, maxx - W, W); ys = np.arange(miny, maxy - W, W)
rng = np.random.default_rng(3)
cands = [(x, y) for x in xs for y in ys if cover.contains(shapely.box(x, y, x + W, y + W))]
for x, y in [cands[i] for i in rng.permutation(len(cands))[:8]]:
    box = shapely.box(x, y, x + W, y + W)
    nodes = [n for n in S.nodes if box.contains(shapely.Point(Gm.nodes[n]['x'], Gm.nodes[n]['y']))]
    H = S.subgraph(nodes)
    if H.number_of_nodes() < 10:
        continue
    H = H.subgraph(max(nx.connected_components(H), key=len)).copy()
    res = a2_window(H)
    if res:
        a2.append(res)
        print('A2 window', res, flush=True)
out['a2_windows_800m'] = a2
json.dump(out, open(f'{D}/roads.json', 'w'), indent=1)
print('wrote roads.json')

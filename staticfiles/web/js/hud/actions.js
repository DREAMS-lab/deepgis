// DeepGIS HUD actions, shared by the Earth, Moon and planet viewers: the camera-drone
// moves (goto, orbit, takeoff, land, look, stop, wait), the data layers (show_layer,
// hide_layer; LAYERS on Earth, PLANET_LAYERS elsewhere), describe_view, find_objects,
// show_scene_graphs, the world-model questions (world_uncertain, world_confidence,
// capture_quality, world_changes, retire_entity) and follow_vehicle. The AI pilot (hud/pilot.js) runs the plans the model returns through
// window.DeepGISActions.run, and toolbar widgets can run the same actions directly.
// Each plan reports through a sink, {msg(kind, text) -> element, legend?(spec),
// histogram?(hist, label, text), described?(data), noted?(text)}; logSink(container)
// writes .pilot-msg lines into any element.
// describe_view posts one frame of the globe to /label/api/pilot/describe/;
// follow_vehicle rides the camera on a live vehicle's pose from /label/api/vehicles/live/
// until stop. On Earth place names go to the curated geology sites, OpenStreetMap, then
// Cesium Ion; elsewhere names come from the IAU gazetteer
// (scripts/build_planet_nomenclature.py) and the page's preset sites (#modelLocation).
// Page settings come from #hudConfig (web/hud/hud.html).
(function initHudActions() {
    const config = document.getElementById('hudConfig')?.dataset || {};
    const geocodeCache = new Map();
    let runId = 0; // bumped to cancel the running plan

    class Cancelled extends Error {}

    const body = config.body || 'earth';
    const isEarth = body === 'earth';

    // Writes a plan's progress into a container as .pilot-msg lines
    function logSink(container) {
        function msg(kind, text, linkHref) {
            const div = document.createElement('div');
            div.className = `pilot-msg ${kind}`;
            div.textContent = text;
            if (linkHref) {
                const a = document.createElement('a');
                a.href = linkHref;
                a.textContent = ' Sign in';
                div.appendChild(a);
            }
            container.appendChild(div);
            container.scrollTop = container.scrollHeight;
            return div;
        }

        function legend({ title, colors, lo, hi }) {
            const div = msg('step', title);
            const bar = document.createElement('div');
            bar.style.cssText = `min-width:220px;height:10px;border-radius:3px;margin:4px 0 2px;background:linear-gradient(to right, ${colors.join(', ')})`;
            const ends = document.createElement('div');
            ends.style.cssText = 'min-width:220px;display:flex;justify-content:space-between;gap:12px;font-size:11px';
            [lo, hi].forEach(v => {
                const s = document.createElement('span');
                s.textContent = v;
                ends.appendChild(s);
            });
            div.append(bar, ends);
        }

        // Area histogram of detected objects, drawn by world-sampler-ui.js
        function histogram(hist, label) {
            const div = msg('step', '');
            div.style.minWidth = '240px';
            window.worldSamplerUI?.renderSizeHistogram(div, hist, label);
            container.scrollTop = container.scrollHeight;
            return div;
        }

        return { msg, legend, histogram };
    }

    const quietSink = { msg: () => ({ remove() {} }) };

    // 'layers' fires with the shown kinds whenever a layer is added or removed
    const events = new EventTarget();
    const layersChanged = () => events.dispatchEvent(new CustomEvent('layers', { detail: [...shownLayers.keys()] }));

    // Flight envelope: Earth is flown at drone scale, other bodies at orbiter scale
    const SCALE = isEarth
        ? { alt: 20000, radius: 20000, orbitAlt: 3000, speed: 150, climb: 50 }
        : { alt: 200000, radius: 300000, orbitAlt: 100000, speed: 2000, climb: 1000 };

    const getViewer = () => window.AppState?.viewer || window.viewer;
    const ellipsoid = () => getViewer().scene.globe.ellipsoid;
    const drone = () => window.DeepGISDrone || {};
    const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
    const fmtM = (m) => m >= 1000 ? `${(m / 1000).toFixed(1)} km` : `${Math.round(m)} m`;

    function csrfToken() {
        const el = document.querySelector('input[name=csrfmiddlewaretoken]');
        return el ? el.value
            : (document.cookie.split('; ').find(c => c.startsWith('csrftoken='))?.split('=')[1] || '');
    }

    async function groundHeight(lon, lat) {
        const viewer = getViewer();
        const carto = Cesium.Cartographic.fromRadians(lon, lat);
        try {
            const [s] = await Cesium.sampleTerrainMostDetailed(viewer.terrainProvider, [carto]);
            if (Number.isFinite(s.height)) return s.height;
        } catch (e) { /* ellipsoid or unavailable terrain */ }
        return viewer.scene.globe.getHeight(carto) || 0;
    }

    // Ground point at the centre of the screen (what the user is looking at)
    function viewTarget() {
        const viewer = getViewer();
        const canvas = viewer.scene.canvas;
        const centre = new Cesium.Cartesian2(canvas.clientWidth / 2, canvas.clientHeight / 2);
        const ray = viewer.camera.getPickRay(centre);
        const hit = (ray && viewer.scene.globe.pick(ray, viewer.scene)) ||
            viewer.camera.pickEllipsoid(centre, ellipsoid());
        return hit ? Cesium.Cartographic.fromCartesian(hit, ellipsoid()) : null;
    }

    // What the camera drone is doing, in words views/pilot.py accepts (ACTIVITY_RE)
    function droneActivity() {
        if (follow) return `following ${follow.id} (${follow.view === 'chase' ? 'chase' : 'camera'} view)`;
        const drone = window.DeepGISDrone || {};
        if (drone.isOrbiting?.()) return 'orbiting';
        if (drone.isVerticalActive?.()) return 'climbing or descending';
        return '';
    }

    // The drone's telemetry, sent with each request so the model can answer
    // "where are we?" and "what dam is this?"
    async function currentView() {
        const viewer = getViewer();
        const camera = viewer.camera;
        const cam = camera.positionCartographic;
        const ground = await groundHeight(cam.longitude, cam.latitude);
        const view = {
            lat: Cesium.Math.toDegrees(cam.latitude),
            lon: Cesium.Math.toDegrees(cam.longitude),
            height_agl: cam.height - ground,
            ground_elev_m: ground,
            heading_deg: Cesium.Math.toDegrees(camera.heading),
            pitch_deg: Cesium.Math.toDegrees(camera.pitch),
            roll_deg: Cesium.Math.toDegrees(camera.roll),
            hfov_deg: Cesium.Math.toDegrees(camera.frustum.fov),
        };
        const t = viewTarget();
        if (t) {
            view.target = {
                lat: Cesium.Math.toDegrees(t.latitude), lon: Cesium.Math.toDegrees(t.longitude),
                elev_m: t.height,
                range_m: Cesium.Cartesian3.distance(camera.positionWC, Cesium.Cartographic.toCartesian(t, ellipsoid())),
            };
        }
        const activity = droneActivity();
        if (activity) view.activity = activity;
        const orbit = !follow && drone().orbitInfo?.();
        if (orbit) {
            view.orbit = {
                radius_m: orbit.radius, height_m: orbit.alt - orbit.centre.height,
                continuous: orbit.continuous, laps_left: orbit.continuous ? null : orbit.lapsLeft,
            };
        }
        return view;
    }

    // OpenStreetMap knows parks, peaks and landmarks that Ion misses ("Griffith
    // Park, Los Angeles" came back from Ion as Carlton Way Park). Public
    // Nominatim allows ~1 request/s; lookups are cached per page.
    async function nominatim(place) {
        const url = 'https://nominatim.openstreetmap.org/search?' +
            new URLSearchParams({ q: place, format: 'jsonv2', limit: '1', 'accept-language': 'en' });
        try {
            const resp = await fetch(url, { signal: AbortSignal.timeout(8000) });
            if (!resp.ok) return null;
            const [h] = await resp.json();
            if (!h) return null;
            const [south, north, west, east] = h.boundingbox.map(Number);
            const lat = Cesium.Math.toRadians(Number(h.lat));
            const sizeM = Math.max(Cesium.Math.toRadians(east - west) * EARTH_R * Math.cos(lat),
                                   Cesium.Math.toRadians(north - south) * EARTH_R);
            return { lon: Cesium.Math.toRadians(Number(h.lon)), lat, sizeM: sizeM > 50 ? sizeM : null,
                     label: h.display_name.split(', ').slice(0, 3).join(', ') };
        } catch (e) {
            return null;
        }
    }

    // Off Earth, places come from the IAU gazetteer ([name, lat, lon, diameter_km,
    // type] rows, largest first) plus the page's preset sites (#modelLocation)
    let gazetteer = null;
    function invalidateGazetteer() { gazetteer = null; }
    // "moon base" and "moonbase" are the same word; drop filler so "the lunar base" matches
    const normName = (s) => s.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase()
        .replace(/\bmoon\s*base\b/g, 'moonbase')
        .replace(/\b(the|crater|landing site|site)\b/g, '').replace(/[^a-z0-9]+/g, ' ').trim();

    async function loadGazetteer() {
        if (gazetteer) return gazetteer;
        const rows = [];
        // One row per name that should resolve to a place; label is always the canonical name
        const add = (matchName, label, lat, lon, km, type) => {
            const key = normName(matchName);
            if (key) rows.push({ key, f: [label, lat, lon, km, type] });
        };
        // 3D model sites first so their aliases win over a coincidental IAU name
        // Prefer DeepGISModels.sites (includes models the pilot placed this session)
        const modelSites = (window.DeepGISModels && window.DeepGISModels.sites) || [];
        if (modelSites.length) {
            modelSites.forEach((s) => {
                if (!Number.isFinite(s.lat) || !Number.isFinite(s.lon)) return;
                const label = s.name || s.id;
                const km = s.radius_m ? s.radius_m / 1000 : 0;
                add(label, label, s.lat, s.lon, km, '3D model');
                (s.aliases || []).forEach((a) => add(a, label, s.lat, s.lon, km, '3D model'));
            });
        } else {
            document.querySelectorAll('#modelLocation option[data-model][data-lat]').forEach((o) => {
                const label = (o.dataset.siteName || o.textContent).trim();
                const km = o.dataset.radiusM ? +o.dataset.radiusM / 1000 : 0;
                add(label, label, +o.dataset.lat, +o.dataset.lon, km, '3D model');
                (o.dataset.aliases || '').split(',').forEach((a) => add(a.trim(), label, +o.dataset.lat, +o.dataset.lon, km, '3D model'));
            });
        }
        document.querySelectorAll('#modelLocation option[data-lat]:not([data-model])').forEach((o) => {
            const label = o.textContent.trim();
            add(label, label, +o.dataset.lat, +o.dataset.lon, 0, 'Preset site');
        });
        const url = config.gazetteerUrl;
        if (url) {
            try {
                const r = await fetch(url);
                if (r.ok) (await r.json()).features.forEach((f) => add(f[0], f[0], f[1], f[2], f[3], f[4]));
            } catch (e) { console.warn('Gazetteer unavailable:', e); }
        }
        gazetteer = rows;
        return gazetteer;
    }

    async function gazetteerPlace(name) {
        const q = normName(name);
        if (!q) return null;
        const rows = await loadGazetteer();
        const m = rows.find(r => r.key === q) ||
            rows.find(r => r.key.startsWith(q + ' ') || q.startsWith(r.key + ' ')) ||
            rows.find(r => r.key.includes(q));
        if (!m) return null;
        const [label, lat, lon, km, type] = m.f;
        return { lon: Cesium.Math.toRadians(lon), lat: Cesium.Math.toRadians(lat),
                 sizeM: km > 0 ? km * 1000 : null, label: type ? `${label} (${type.split(',')[0]})` : label };
    }

    // -> {lon, lat (radians), sizeM (place extent or null), label}
    function modelSitePlace(name) {
        const q = normName(name);
        if (!q) return null;
        const list = (window.DeepGISModels && window.DeepGISModels.sites) || [];
        for (const s of list) {
            if (!Number.isFinite(s.lat) || !Number.isFinite(s.lon)) continue;
            const names = [s.name, s.id, ...(s.aliases || [])];
            const hit = names.find((n) => {
                const k = normName(n);
                return k && (k === q || k.startsWith(q + ' ') || q.startsWith(k + ' ') || k.includes(q));
            });
            if (hit) {
                return {
                    lon: Cesium.Math.toRadians(s.lon), lat: Cesium.Math.toRadians(s.lat),
                    sizeM: s.radius_m || null,
                    label: `${s.name || hit} (3D model)`,
                };
            }
        }
        return null;
    }

    async function resolvePoint(a) {
        if (Number.isFinite(a.lat) && Number.isFinite(a.lon)) {
            return { lon: Cesium.Math.toRadians(a.lon), lat: Cesium.Math.toRadians(a.lat), sizeM: null,
                     label: `${a.lat.toFixed(4)}, ${a.lon.toFixed(4)}` };
        }
        if (a.place) {
            const modelHit = modelSitePlace(a.place);
            if (modelHit) return modelHit;
        }
        if (a.place && !isEarth) {
            const hit = await gazetteerPlace(a.place);
            if (!hit) throw new Error(`No named feature or 3D model "${a.place}" on ${body}`);
            return hit;
        }
        if (a.place) {
            let hit = geocodeCache.get(a.place) || await geologyPlace(a.place);
            if (!hit && (hit = await nominatim(a.place))) geocodeCache.set(a.place, hit);
            if (!hit) {
                const svc = new Cesium.IonGeocoderService({ scene: getViewer().scene });
                const results = await svc.geocode(a.place);
                if (!results || !results.length) throw new Error(`Could not find "${a.place}"`);
                const dest = results[0].destination;
                if (dest instanceof Cesium.Rectangle) {
                    const c = Cesium.Rectangle.center(dest);
                    const R = Cesium.Ellipsoid.WGS84.maximumRadius;
                    const w = dest.width * R * Math.cos(c.latitude), h = dest.height * R;
                    hit = { lon: c.longitude, lat: c.latitude, sizeM: Math.max(w, h) };
                } else {
                    const c = Cesium.Cartographic.fromCartesian(dest);
                    hit = { lon: c.longitude, lat: c.latitude, sizeM: null };
                }
                hit.label = results[0].displayName || a.place;
                geocodeCache.set(a.place, hit);
            }
            return hit;
        }
        const t = viewTarget() || getViewer().camera.positionCartographic;
        return { lon: t.longitude, lat: t.latitude, sizeM: null, label: 'the point in view' };
    }

    function check(id) { if (id !== runId) throw new Cancelled(); }

    // Data layers (show_layer / hide_layer). The model only picks the kind, place
    // and radius; each kind in LAYERS fetches from a public, citable source, then
    // the runner draws, lists and cites what came back, so nothing is invented.
    const EARTH_R = 6371008.8;
    const bodyR = () => isEarth ? EARTH_R : ellipsoid().maximumRadius;
    const deg = (r) => Cesium.Math.toDegrees(r);
    const rad = (d) => Cesium.Math.toRadians(d);
    const shownLayers = new Map(); // kind -> {ds, imagery}
    let layerArea = null; // {lon, lat (radians), radius (m)} of the latest layer shown

    // Curated geology sites: descriptions from the Arizona Geological Survey and
    // others, coordinates from OpenStreetMap
    const GEOLOGY_URL = config.geologyUrl;
    let geologyData = null;

    function distanceM(lon1, lat1, lon2, lat2) {
        const s = Math.sin((lat2 - lat1) / 2) ** 2 +
            Math.cos(lat1) * Math.cos(lat2) * Math.sin((lon2 - lon1) / 2) ** 2;
        return 2 * bodyR() * Math.asin(Math.min(1, Math.sqrt(s)));
    }

    function insideRing(ring, x, y) {
        let inside = false;
        for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
            const [xi, yi] = ring[i], [xj, yj] = ring[j];
            if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside;
        }
        return inside;
    }

    // Metres from (lon, lat) radians to a feature: 0 inside an outline, else the nearest vertex
    function featureDistance(f, lon, lat) {
        const g = f.geometry || {};
        const x = Cesium.Math.toDegrees(lon), y = Cesium.Math.toDegrees(lat);
        const polys = g.type === 'Polygon' ? [g.coordinates] : g.type === 'MultiPolygon' ? g.coordinates : [];
        if (polys.some(p => insideRing(p[0], x, y))) return 0;
        let best = Infinity;
        const walk = (c) => {
            if (typeof c[0] === 'number') {
                best = Math.min(best, distanceM(lon, lat, Cesium.Math.toRadians(c[0]), Cesium.Math.toRadians(c[1])));
            } else c.forEach(walk);
        };
        walk(g.coordinates || []);
        return best;
    }

    const esc = (s) => String(s ?? '').replace(/[&<>"']/g,
        c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    function geologyHtml(p, d) {
        const rows = [['Type', p.category], ['Rock units', p.rock_units], ['Age', p.age], ['Distance', fmtM(d)]]
            .filter(r => r[1]).map(r => `<tr><th>${r[0]}</th><td>${esc(r[1])}</td></tr>`).join('');
        const sources = (p.sources || []).filter(s => /^https?:\/\//.test(s.url || ''))
            .map(s => `<li><a href="${esc(s.url)}" target="_blank" rel="noopener">${esc(s.title)}</a></li>`).join('');
        return (p.description ? `<p>${esc(p.description)}</p>` : '') +
            `<table class="cesium-infoBox-defaultTable"><tbody>${rows}</tbody></table>` +
            (sources ? `<p>Sources:</p><ul>${sources}</ul>` : '') +
            (p.coord_source ? `<p style="font-size:11px">Location: ${esc(p.coord_source)}</p>` : '');
    }

    async function loadGeology() {
        if (!geologyData) {
            const resp = await fetch(GEOLOGY_URL);
            if (!resp.ok) throw new Error('Could not load the geology layer');
            geologyData = await resp.json();
        }
        return geologyData;
    }

    // Ion has no peaks or buttes ("Hayden Butte" comes back as Hayden Rd), so
    // names of mapped geology sites resolve to their OpenStreetMap point first.
    // "Tempe Butte (Hayden Butte)" answers to either name.
    async function geologyPlace(place) {
        const key = place.split(',')[0].trim().toLowerCase().replace(/^the /, '');
        let data;
        try { data = await loadGeology(); } catch (e) { return null; }
        const f = data.features.find(f => f.geometry.type === 'Point' &&
            f.properties.name.toLowerCase().split(/\s*[()]\s*/).filter(Boolean).includes(key));
        if (!f) return null;
        const [lon, lat] = f.geometry.coordinates;
        return { lon: Cesium.Math.toRadians(lon), lat: Cesium.Math.toRadians(lat), sizeM: null,
                 label: f.properties.name };
    }

    // Published geologic maps anywhere (most detailed in the US) via Macrostrat:
    // sample the map at the centre and on two rings, keep the most detailed
    // map at each point, merge repeats. Each unit carries its source map.
    const MACROSTRAT_API = 'https://macrostrat.org/api/v2/geologic_units/map';
    const MACROSTRAT_TILES = 'https://tiles.macrostrat.org/carto/{z}/{x}/{y}.png';
    const MAP_SCALES = ['large', 'medium', 'small', 'tiny'];

    async function mapUnits(lon, lat, radius) {
        const pts = ringPoints(lon, lat, radius, [[0.5, 6], [1, 8]]);
        const hits = await Promise.all(pts.map(async ([x, y]) => {
            try {
                const resp = await fetch(`${MACROSTRAT_API}?` + new URLSearchParams({
                    lat: Cesium.Math.toDegrees(y).toFixed(5), lng: Cesium.Math.toDegrees(x).toFixed(5) }));
                if (!resp.ok) return null;
                const res = (await resp.json()).success || {};
                const data = res.data || [];
                const u = MAP_SCALES.map(s => data.find(d => d.scale === s)).find(Boolean);
                return u ? { u, ref: (res.refs || {})[u.source_id], d: distanceM(lon, lat, x, y) } : null;
            } catch (e) {
                return null;
            }
        }));
        const units = new Map();
        hits.filter(Boolean).forEach(h => {
            const key = `${h.u.source_id}|${h.u.name}`;
            const prev = units.get(key);
            if (prev) { prev.n++; prev.d = Math.min(prev.d, h.d); } else units.set(key, { ...h, n: 1 });
        });
        return { sampled: pts.length, units: [...units.values()].sort((x, y) => y.n - x.n || x.d - y.d) };
    }

    function unitLine({ u, d }) {
        const age = u.b_int_name === u.t_int_name ? u.b_int_name : `${u.b_int_name} to ${u.t_int_name}`;
        const fmtMa = (v) => v >= 1 ? String(Math.round(v * 10) / 10) : String(+v.toPrecision(2));
        const ma = Number.isFinite(u.b_int_age) && Number.isFinite(u.t_int_age)
            ? ` (${fmtMa(u.b_int_age)}-${fmtMa(u.t_int_age)} Ma)` : '';
        let rock = (u.descrip || u.lith || '').replace(/\s+/g, ' ').trim();
        if (rock.length > 110) rock = rock.slice(0, 107) + '...';
        const where = d < 1 ? 'at the centre' : `nearest ${fmtM(d)}`;
        return `${u.name}: ${age}${ma}${rock ? '; ' + rock : ''} [${where}]`;
    }

    function offsetPoint(lon, lat, east, north) {
        return [lon + east / (EARTH_R * Math.cos(lat)), lat + north / EARTH_R];
    }

    // The centre plus rings of sample points: [[lon, lat] radians]; rings = [[fraction of radius, count]]
    function ringPoints(lon, lat, radius, rings) {
        const pts = [[lon, lat]];
        for (const [frac, n] of rings) {
            for (let k = 0; k < n; k++) {
                const t = 2 * Math.PI * k / n;
                pts.push(offsetPoint(lon, lat, radius * frac * Math.cos(t), radius * frac * Math.sin(t)));
            }
        }
        return pts;
    }

    function areaRect(lon, lat, radius) {
        const dLat = radius / EARTH_R, dLon = radius / (EARTH_R * Math.cos(lat));
        return new Cesium.Rectangle(lon - dLon, lat - dLat, lon + dLon, lat + dLat);
    }

    async function fetchJson(url, opts = {}, timeoutMs = 25000) {
        const host = new URL(url).host;
        const ctl = new AbortController();
        const timer = setTimeout(() => ctl.abort(), timeoutMs);
        opts.signal?.addEventListener('abort', () => ctl.abort());
        try {
            const resp = await fetch(url, { ...opts, signal: ctl.signal });
            if (!resp.ok) throw new Error(`${host} returned HTTP ${resp.status}`);
            const text = await resp.text();
            try { return JSON.parse(text); } catch (e) { throw new Error(`${host} is unavailable right now (not a data response)`); }
        } catch (e) {
            if (e.name === 'AbortError') throw new Error(`${host} did not respond`);
            throw e;
        } finally {
            clearTimeout(timer);
        }
    }

    // ArcGIS feature query: features within radius of the point, as GeoJSON
    async function arcgisNear(layerUrl, p, radius, params) {
        const fc = await fetchJson(`${layerUrl}/query?` + new URLSearchParams({
            where: '1=1', geometryType: 'esriGeometryPoint', inSR: '4326',
            geometry: JSON.stringify({ x: deg(p.lon), y: deg(p.lat), spatialReference: { wkid: 4326 } }),
            distance: String(Math.round(radius)), units: 'esriSRUnit_Meter',
            spatialRel: 'esriSpatialRelIntersects', outSR: '4326', geometryPrecision: '5',
            returnGeometry: 'true', f: 'geojson', ...params,
        }));
        if (fc.error) throw new Error(fc.error.message || `${new URL(layerUrl).host} query failed`);
        return fc;
    }

    function tableHtml(rows, links = []) {
        const body = rows.filter(r => r[1] !== undefined && r[1] !== null && r[1] !== '')
            .map(r => `<tr><th>${esc(r[0])}</th><td>${esc(r[1])}</td></tr>`).join('');
        const anchors = links.filter(l => /^https?:\/\//.test(l[1] || ''))
            .map(l => `<p><a href="${esc(l[1])}" target="_blank" rel="noopener">${esc(l[0])}</a></p>`).join('');
        return `<table class="cesium-infoBox-defaultTable"><tbody>${body}</tbody></table>${anchors}`;
    }

    // The tile-catalog product of one kind at the lab site nearest p: the newest survey,
    // or the one asked for by month or year (else the nearest date), with its TileJSON
    async function catalogProduct(p, radius, a, kind, noun) {
        const cat = await fetchJson(new URL(TILE_CATALOG_URL, location.href).href, { credentials: 'same-origin' }, 15000);
        const box = (b) => ({ geometry: { type: 'Polygon', coordinates: [[[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]], [b[0], b[1]]]] } });
        const products = (s) => (s.datasets || []).flatMap(d => {
            const steps = [...(d.timesteps || [])].sort((x, y) => String(y.sort_key).localeCompare(String(x.sort_key)));
            return [...(d.products || []), ...steps.flatMap(t => t.products.map(q => ({ ...q, when: t.label })))]
                .filter(q => q.kind === kind);
        });
        const all = (cat.sites || []).filter(s => s.bounds?.length === 4 && products(s).length);
        const near = all.map(s => ({ s, d: featureDistance(box(s.bounds), p.lon, p.lat) }))
            .filter(x => x.d <= radius).sort((x, y) => x.d - y.d);
        if (!near.length) {
            return { empty: `No lab ${noun} within ${fmtM(radius)} of ${p.label}. ` +
                `DeepGIS has ${noun} at: ${all.map(s => s.name).join('; ') || 'no sites yet'}` };
        }
        const site = near[0].s, list = products(site);
        const dates = [...new Set(list.map(q => q.when).filter(Boolean))].sort();
        const months = (s) => { const [y, m] = String(s).split('-').map(Number); return y * 12 + (m || 6) - 1; };
        let prod = list[0], dateNote = '';
        if (a.date && dates.length) {
            prod = list.find(q => q.when?.startsWith(a.date)) ||
                [...list].filter(q => q.when).sort((x, y) => Math.abs(months(x.when) - months(a.date)) - Math.abs(months(y.when) - months(a.date)))[0];
            if (!prod.when.startsWith(a.date)) dateNote = `No survey in ${a.date}; showing the nearest, ${prod.when}. `;
        }
        const tj = await fetchJson(`${TILES_URL}/data/${encodeURIComponent(prod.layer_id)}.json`, {}, 15000);
        const b = tj.bounds?.length === 4 ? tj.bounds : site.bounds;
        const lat = (b[1] + b[3]) / 2;
        const area = { lon: rad((b[0] + b[2]) / 2), lat: rad(lat),
                       radius: Math.max(50, Math.hypot((b[2] - b[0]) * Math.cos(rad(lat)), b[3] - b[1]) * Math.PI / 180 * EARTH_R / 2) };
        const lines = [];
        if (site.description) lines.push(['geo', site.description.split(/(?<=\.)\s/)[0]]);
        if (dates.length > 1) lines.push(['step', `Surveys of this site: ${dates.join(', ')}. Ask for one by month, e.g. "${dates[0]}".`]);
        if (near.length > 1) lines.push(['step', `Also nearby: ${near.slice(1).map(x => x.s.name).join('; ')}`]);
        return { site, dist: near[0].d, list, prod, dateNote, tj, b, area, lines };
    }

    function fmtArea(m2) {
        return m2 < 0.1 ? `${Math.round(m2 * 1e4)} cm²` : m2 < 1e4 ? `${m2.toFixed(m2 < 10 ? 2 : 0)} m²` : `${(m2 / 1e4).toFixed(2)} ha`;
    }

    function fmtLen(m) {
        return m < 1 ? `${Math.round(m * 100)} cm` : `${m.toFixed(m < 10 ? 2 : 1)} m`;
    }

    function pinLabel(e, text) {
        e.label = new Cesium.LabelGraphics({
            text, font: '13px sans-serif',
            fillColor: Cesium.Color.WHITE, outlineColor: Cesium.Color.BLACK, outlineWidth: 3,
            style: Cesium.LabelStyle.FILL_AND_OUTLINE,
            pixelOffset: new Cesium.Cartesian2(0, -40),
            heightReference: Cesium.HeightReference.CLAMP_TO_GROUND,
            disableDepthTestDistance: Number.POSITIVE_INFINITY,
        });
    }

    // Dots instead of pins for layers with many points
    function dot(e, color) {
        e.billboard = undefined;
        e.point = new Cesium.PointGraphics({
            pixelSize: 9, color, outlineColor: Cesium.Color.BLACK, outlineWidth: 1,
            heightReference: Cesium.HeightReference.CLAMP_TO_GROUND,
            disableDepthTestDistance: Number.POSITIVE_INFINITY,
        });
    }

    const nearestText = (d) => d < 1 ? 'at the centre' : `nearest ${fmtM(d)}`;
    const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? '' : 's'}`;

    function lineLength(coords) {
        let m = 0;
        for (let i = 1; i < coords.length; i++) {
            m += distanceM(rad(coords[i - 1][0]), rad(coords[i - 1][1]), rad(coords[i][0]), rad(coords[i][1]));
        }
        return m;
    }

    // Centre and radius covering every coordinate of a FeatureCollection
    function boundsArea(fc) {
        let w = Infinity, s = Infinity, e = -Infinity, n = -Infinity;
        const walk = (c) => {
            if (typeof c[0] === 'number') {
                w = Math.min(w, c[0]); e = Math.max(e, c[0]); s = Math.min(s, c[1]); n = Math.max(n, c[1]);
            } else c.forEach(walk);
        };
        fc.features.forEach(f => f.geometry && walk(f.geometry.coordinates));
        if (!Number.isFinite(w)) return null;
        const lon = rad((w + e) / 2), lat = rad((s + n) / 2);
        return { lon, lat, radius: Math.max(500, distanceM(lon, lat, rad(e), rad(n))) };
    }

    // ---- Layer sources ----
    const QFAULTS_URL = 'https://earthquake.usgs.gov/arcgis/rest/services/haz/Qfaults/MapServer/21';
    const FEMA_ZONES_URL = 'https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer/28';
    const NIFC_URL = 'https://services3.arcgis.com/T4QMspbfLg3qTGWY/arcgis/rest/services/' +
        'InterAgencyFirePerimeterHistory_All_Years_View/FeatureServer/0';
    const NLDI_URL = 'https://api.water.usgs.gov/nldi/linked-data';
    const NWIS_IV_URL = 'https://waterservices.usgs.gov/nwis/iv/';
    const NLCD_WMS = 'https://www.mrlc.gov/geoserver/mrlc_display/NLCD_2021_Land_Cover_L48/wms';
    const NLCD_LAYER = 'NLCD_2021_Land_Cover_L48';
    const SDA_URL = 'https://sdmdataaccess.sc.egov.usda.gov/Tabular/post.rest';
    const SDM_WMS = 'https://sdmdataaccess.sc.egov.usda.gov/Spatial/SDM.wms';
    const INAT_URL = 'https://api.inaturalist.org/v1';
    // The public Overpass instance is often at capacity; try mirrors in turn
    const OVERPASS_URLS = ['https://overpass-api.de/api/interpreter',
        'https://maps.mail.ru/osm/tools/overpass/api/interpreter', 'https://overpass.private.coffee/api/interpreter'];
    // USGS Landsat Collection 2 Level-2 from Microsoft Planetary Computer: STAC search,
    // then its tiler colours, stretches and samples the surface temperature band
    const PC_STAC_URL = 'https://planetarycomputer.microsoft.com/api/stac/v1/search';
    const PC_DATA_URL = 'https://planetarycomputer.microsoft.com/api/data/v1';
    // lwir11 (ST_B10) digital numbers: kelvin = DN * scale + offset
    const LST_SCALE = 0.00341802, LST_OFFSET = 149.0;
    const dnToC = (dn) => dn * LST_SCALE + LST_OFFSET - 273.15;
    const fmtC = (c) => `${c.toFixed(1)} °C (${(c * 9 / 5 + 32).toFixed(0)} °F)`;
    // Names as the tiler knows them (matplotlib); stops only draw the chat legend.
    // Keep the names in step with COLORMAPS in views/pilot.py.
    const COLORMAPS = {
        jet: ['#00007f', '#0000ff', '#007fff', '#00ffff', '#7fff7f', '#ffff00', '#ff7f00', '#ff0000', '#7f0000'],
        turbo: ['#30123b', '#4662d7', '#36aaf9', '#1ae4b6', '#72fe5e', '#c8ef34', '#faba39', '#f66b19', '#ca2a04', '#7a0403'],
        viridis: ['#440154', '#482878', '#3e4989', '#31688e', '#26828e', '#1f9e89', '#35b779', '#6ece58', '#b5de2b', '#fde725'],
        inferno: ['#000004', '#1b0c41', '#4a0c6b', '#781c6d', '#a52c60', '#cf4446', '#ed6925', '#fb9b06', '#f7d13d', '#fcffa4'],
        plasma: ['#0d0887', '#46039f', '#7201a8', '#9c179e', '#bd3786', '#d8576b', '#ed7953', '#fb9f3a', '#fdca26', '#f0f921'],
        coolwarm: ['#3b4cc0', '#6788ee', '#9abbff', '#c9d7f0', '#edd1c2', '#f7a889', '#e26952', '#b40426'],
        rdylgn: ['#a50026', '#d73027', '#f46d43', '#fdae61', '#fee08b', '#ffffbf', '#d9ef8b', '#a6d96a', '#66bd63', '#1a9850', '#006837'],
    };
    const cmapOf = (a, fallback) => COLORMAPS[a.colormap] ? a.colormap : fallback;
    // NOAA ERDDAP grids, relayed by views/pilot.py (pilot_ocean)
    const PILOT_OCEAN_URL = '/label/api/pilot/ocean/';
    // OpenTopography lidar stored on this server (pilot_topo), and OpenTopography's catalog
    const PILOT_TOPO_URL = '/label/api/pilot/topo/';
    const TILE_CATALOG_URL = '/api/v1/tile-catalog/';
    const TILES_URL = window.MBTILES_SERVER_OVERRIDE || 'https://mbtiles.deepgis.org';
    const PILOT_FEATURE_URL = '/label/api/pilot/feature/';
    // Lunar crater catalogues on this server (views/craters.py)
    const PILOT_CRATERS_URL = '/label/api/pilot/craters/';
    const PILOT_CRATER_SCORE_URL = '/label/api/pilot/craters/score/';
    // The lab's LROC NAC crater Mask R-CNN in the maskrcnn-rocks registry, and the view widths at
    // which it finds 5 km and larger craters (its anchors suit craters of 10 to 50 pixels)
    const CRATER_MODEL_ID = 'lroc_nacr_hero_e0551';
    const CRATER_MODEL_BEST_VIEW_M = 400000;
    const CRATER_MODEL_MIN_VIEW_M = 200000;
    const OT_CATALOG_URL = 'https://portal.opentopography.org/API/otCatalog';
    const OPEN_METEO_URL = 'https://api.open-meteo.com/v1/forecast';

    // Newest Landsat 8/9 scene over the area; a nearly clear one wins over a newer cloudier one
    async function landsatScene(bbox) {
        const j = await fetchJson(PC_STAC_URL, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                collections: ['landsat-c2-l2'], bbox, limit: 10,
                query: { 'eo:cloud_cover': { lt: 20 }, platform: { in: ['landsat-8', 'landsat-9'] } },
                sortby: [{ field: 'datetime', direction: 'desc' }],
            }),
        });
        const items = (j.features || []).filter(f => f.assets?.lwir11);
        return items.find(f => f.properties['eo:cloud_cover'] <= 5) || items[0] || null;
    }

    // Newest nearly clear Sentinel-2 scene over the point (scenes are 110 km tiles)
    async function sentinelScene(p) {
        const j = await fetchJson(PC_STAC_URL, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                collections: ['sentinel-2-l2a'], limit: 10,
                intersects: { type: 'Point', coordinates: [deg(p.lon), deg(p.lat)] },
                query: { 'eo:cloud_cover': { lt: 10 } },
                sortby: [{ field: 'datetime', direction: 'desc' }],
            }),
        });
        const items = (j.features || []).filter(f => f.assets?.B04 && f.assets?.B08);
        return items.find(f => f.properties['eo:cloud_cover'] <= 2) || items[0] || null;
    }

    // Every scene of the same satellite pass over the box: an area can span several tiles
    async function passScenes(scene, bbox) {
        const day = scene.properties.datetime.slice(0, 10);
        const j = await fetchJson(PC_STAC_URL, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ collections: ['sentinel-2-l2a'], bbox, limit: 20,
                                   datetime: `${day}T00:00:00Z/${day}T23:59:59Z` }),
        });
        const same = (j.features || []).filter(f => f.properties.datetime === scene.properties.datetime &&
            f.properties.platform === scene.properties.platform && f.assets?.B04 && f.assets?.B08);
        return same.some(f => f.id === scene.id) ? same : [scene, ...same];
    }

    // Mosaic of the given items, for tiles across scene edges
    async function pcMosaic(ids) {
        const j = await fetchJson(`${PC_DATA_URL}/mosaic/register`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ collections: ['sentinel-2-l2a'], 'filter-lang': 'cql2-json',
                                   filter: { op: 'in', args: [{ property: 'id' }, ids] } }),
        });
        const id = j.searchid || j.id;
        if (!id) throw new Error('planetarycomputer.microsoft.com did not register the image mosaic');
        return id;
    }

    const ageText = (when) => {
        const days = Math.round((Date.now() - when) / 86400000);
        return days < 1 ? 'today' : `${days} day${days === 1 ? '' : 's'} ago`;
    };

    function hexRgb(h) {
        const n = parseInt(h.slice(1), 16);
        return [n >> 16, (n >> 8) & 255, n & 255];
    }

    // Colour of t in [0, 1] along a COLORMAPS ramp
    function rampColor(stops, t) {
        const x = clamp(t, 0, 1) * (stops.length - 1);
        const i = Math.min(Math.floor(x), stops.length - 2), f = x - i;
        const a = hexRgb(stops[i]), b = hexRgb(stops[i + 1]);
        return a.map((v, k) => Math.round(v + (b[k] - v) * f));
    }

    // {lat, lon, values} grid (cell centres, rows south to north, null = no data) as one
    // image over the cells; `scale` maps a value before colouring (e.g. Math.log10)
    function gridImagery(grid, res, cmap, lo, hi, credit, scale = (v) => v) {
        const rows = grid.lat.length, cols = grid.lon.length;
        const c = document.createElement('canvas');
        c.width = cols;
        c.height = rows;
        const g = c.getContext('2d');
        const img = g.createImageData(cols, rows);
        for (let r = 0; r < rows; r++) {
            for (let k = 0; k < cols; k++) {
                const v = grid.values[rows - 1 - r][k]; // canvas row 0 is the north edge
                if (v === null || !Number.isFinite(v)) continue;
                img.data.set([...rampColor(COLORMAPS[cmap], (scale(v) - lo) / (hi - lo)), 255], (r * cols + k) * 4);
            }
        }
        g.putImageData(img, 0, 0);
        return new Cesium.SingleTileImageryProvider({
            url: c.toDataURL(), tileWidth: cols, tileHeight: rows,
            rectangle: Cesium.Rectangle.fromDegrees(grid.lon[0] - res / 2, grid.lat[0] - res / 2,
                grid.lon[cols - 1] + res / 2, grid.lat[rows - 1] + res / 2),
            credit: new Cesium.Credit(credit),
        });
    }

    // Sorted values of the grid cells within radius of p, and the cell nearest p
    function gridStats(grid, p, radius) {
        const vals = [];
        let centre = null, best = Infinity;
        grid.lat.forEach((la, i) => grid.lon.forEach((lo, j) => {
            const v = grid.values[i][j];
            if (v === null || !Number.isFinite(v)) return;
            const d = distanceM(p.lon, p.lat, rad(lo), rad(la));
            if (d <= radius) vals.push(v);
            if (d < best) { best = d; centre = { v, d }; }
        }));
        if (!vals.length) return null;
        vals.sort((x, y) => x - y);
        const q = (f) => vals[Math.min(vals.length - 1, Math.floor(f * vals.length))];
        return { vals, centre, min: vals[0], max: vals[vals.length - 1], p2: q(0.02), p98: q(0.98),
                 median: q(0.5), mean: vals.reduce((s, v) => s + v, 0) / vals.length };
    }

    // GET from one of this server's data endpoints, which answer errors as {error}
    async function serverJson(url, params, relay, upstream) {
        const ctl = new AbortController();
        const timer = setTimeout(() => ctl.abort(), 60000);
        try {
            const resp = await fetch(`${url}?${new URLSearchParams(params)}`, { credentials: 'same-origin', signal: ctl.signal });
            const j = await resp.json().catch(() => ({}));
            if (!resp.ok) throw new Error(j.error || `the ${relay} relay returned HTTP ${resp.status}`);
            return j;
        } catch (e) {
            if (e.name === 'AbortError') throw new Error(`${upstream} did not respond`);
            throw e;
        } finally {
            clearTimeout(timer);
        }
    }

    const oceanGrid = (kind, rect) => serverJson(PILOT_OCEAN_URL, {
        kind, south: deg(rect.south).toFixed(2), north: deg(rect.north).toFixed(2),
        west: deg(rect.west).toFixed(2), east: deg(rect.east).toFixed(2),
    }, 'NOAA data', 'NOAA ERDDAP');

    // The pilot_topo PNG packs height (red), hillshade (green), slope (blue) and coverage
    // (alpha); colour the height with the colour map and darken it by the hillshade
    async function reliefImagery(t, cmap) {
        const img = new Image();
        img.src = t.png;
        await img.decode();
        const c = document.createElement('canvas');
        c.width = img.width;
        c.height = img.height;
        const g = c.getContext('2d', { willReadFrequently: true });
        g.drawImage(img, 0, 0);
        const d = g.getImageData(0, 0, c.width, c.height);
        const px = d.data;
        const lut = Array.from({ length: 256 }, (_, i) => rampColor(COLORMAPS[cmap], i / 255));
        for (let i = 0; i < px.length; i += 4) {
            if (!px[i + 3]) continue;
            const col = lut[px[i]], s = 0.2 + 0.8 * px[i + 1] / 255;
            px[i] = col[0] * s;
            px[i + 1] = col[1] * s;
            px[i + 2] = col[2] * s;
            px[i + 3] = 255;
        }
        g.putImageData(d, 0, 0);
        return new Cesium.SingleTileImageryProvider({
            url: c.toDataURL(), tileWidth: c.width, tileHeight: c.height,
            rectangle: Cesium.Rectangle.fromDegrees(...t.bounds),
            credit: new Cesium.Credit('Lidar terrain: OpenTopography'),
        });
    }

    // [west, south, east, north] of any GeoJSON object's coordinates
    function geoBox(geo) {
        const box = [Infinity, Infinity, -Infinity, -Infinity];
        const walk = (c) => {
            if (typeof c[0] === 'number') {
                box[0] = Math.min(box[0], c[0]); box[1] = Math.min(box[1], c[1]);
                box[2] = Math.max(box[2], c[0]); box[3] = Math.max(box[3], c[1]);
            } else c.forEach(walk);
        };
        (geo?.features || [geo]).forEach(f => f?.geometry?.coordinates && walk(f.geometry.coordinates));
        return Number.isFinite(box[0]) ? box : null;
    }

    const COMPASS = ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW'];
    const compass = (d) => COMPASS[Math.round(((d % 360) + 360) % 360 / 45) % 8];

    // Current conditions on an n x n grid over the area plus the centre (last), from Open-Meteo
    async function weatherGrid(p, radius, n = 7) {
        const rect = areaRect(p.lon, p.lat, radius);
        const dLat = (rect.north - rect.south) / n, dLon = (rect.east - rect.west) / n;
        const lat = [], lon = [];
        for (let i = 0; i < n; i++) lat.push(deg(rect.south + (i + 0.5) * dLat));
        for (let j = 0; j < n; j++) lon.push(deg(rect.west + (j + 0.5) * dLon));
        const pts = lat.flatMap(la => lon.map(lo => [la, lo])).concat([[deg(p.lat), deg(p.lon)]]);
        const j = await fetchJson(`${OPEN_METEO_URL}?` + new URLSearchParams({
            latitude: pts.map(x => x[0].toFixed(4)).join(','),
            longitude: pts.map(x => x[1].toFixed(4)).join(','),
            current: 'temperature_2m,relative_humidity_2m,dew_point_2m,wind_speed_10m,wind_direction_10m,precipitation',
            timezone: 'auto',
        }));
        const list = Array.isArray(j) ? j : [j];
        if (list.length !== pts.length || !list.every(x => x.current)) throw new Error('api.open-meteo.com returned no current conditions');
        const field = (key) => lat.map((_, i) => lon.map((_, k) => list[i * n + k].current[key] ?? null));
        return { lat, lon, res: Math.min(deg(dLat), deg(dLon)), field, centre: list[list.length - 1] };
    }

    // Shared loader for the humidity and air temperature layers
    async function weatherLayer(p, radius, a, key, title, fmt, minSpan) {
        const cmap = cmapOf(a, 'turbo');
        const w = await weatherGrid(p, radius);
        const grid = { lat: w.lat, lon: w.lon, values: w.field(key) };
        const st = gridStats(grid, p, Infinity);
        if (!st) return { lines: [], empty: `No current ${title.toLowerCase()} for ${p.label}` };
        const lo = st.min, hi = Math.max(st.max, lo + minSpan);
        const c = w.centre.current;
        const local = String(c.time || '').replace('T', ' ');
        const lines = [['step', `${title} around ${p.label} (${fmtM(radius)} radius), current conditions at ${local} local time:`],
            ['geo', `At the centre: air ${fmtC(c.temperature_2m)}, humidity ${Math.round(c.relative_humidity_2m)}%, ` +
                `dew point ${fmtC(c.dew_point_2m)}`],
            ['geo', `Across the area: ${fmt(st.min)} to ${fmt(st.max)}`],
            ['geo', `Wind ${Math.round(c.wind_speed_10m)} km/h from the ${compass(c.wind_direction_10m)}` +
                (c.precipitation > 0 ? `; ${c.precipitation} mm of rain in the last 15 minutes` : '; no rain right now')],
            ['step', 'These are weather-model values on a grid of a few kilometres, blended between points, not station readings.']];
        return {
            imagery: gridImagery(grid, w.res, cmap, lo, hi, 'Weather: Open-Meteo.com'),
            imageryAlpha: 0.6, lines,
            legend: { title: `${title} (${cmap})`, colors: COLORMAPS[cmap], lo: fmt(lo), hi: fmt(hi) },
            sources: ['Open-Meteo forecast API (open-meteo.com, CC BY 4.0), current conditions from national weather ' +
                      'models such as NOAA HRRR and GFS'],
            empty: '',
        };
    }

    function faultColor(age = '') {
        const a = String(age).toLowerCase();
        if (a.includes('historic')) return Cesium.Color.RED;
        if (a.includes('latest')) return Cesium.Color.ORANGERED;
        if (a.startsWith('late')) return Cesium.Color.ORANGE;
        if (a.includes('middle')) return Cesium.Color.YELLOW;
        return Cesium.Color.LIGHTGRAY;
    }

    const FLOOD_ZONES = {
        A: '1% annual chance (100-year) flood, no base flood elevation',
        AE: '1% annual chance (100-year) flood, base flood elevation set',
        AH: '1% annual chance shallow ponding, 1-3 ft deep',
        AO: '1% annual chance sheet flow, 1-3 ft deep',
        AR: '1% annual chance flood, levee being restored',
        A99: '1% annual chance flood, levee under construction',
        V: 'coastal high hazard (1% annual chance)',
        VE: 'coastal high hazard (1% annual chance) with wave action',
        D: 'possible but undetermined flood hazard',
    };

    function floodLabel(q) {
        const sub = String(q.ZONE_SUBTY || '').trim();
        if (q.FLD_ZONE === 'X') {
            if (sub.includes('0.2')) return 'Zone X (shaded): 0.2% annual chance (500-year) flood';
            return sub ? `Zone X: ${sub.toLowerCase()}` : 'Zone X: minimal flood hazard';
        }
        const base = `Zone ${q.FLD_ZONE}: ${FLOOD_ZONES[q.FLD_ZONE] || 'special flood hazard area'}`;
        return sub.includes('FLOODWAY') ? `${base}, regulatory floodway` : base;
    }

    const NLCD_CLASSES = {
        11: 'Open water', 12: 'Perennial ice/snow',
        21: 'Developed, open space', 22: 'Developed, low intensity',
        23: 'Developed, medium intensity', 24: 'Developed, high intensity',
        31: 'Barren land (rock, sand, clay)',
        41: 'Deciduous forest', 42: 'Evergreen forest', 43: 'Mixed forest',
        51: 'Dwarf scrub', 52: 'Shrub/scrub', 71: 'Grassland/herbaceous',
        72: 'Sedge/herbaceous', 73: 'Lichens', 74: 'Moss',
        81: 'Pasture/hay', 82: 'Cultivated crops',
        90: 'Woody wetlands', 95: 'Emergent herbaceous wetlands',
    };

    async function nlcdAt(lonDeg, latDeg) {
        const d = 0.0002;
        const j = await fetchJson(`${NLCD_WMS}?` + new URLSearchParams({
            service: 'WMS', version: '1.1.1', request: 'GetFeatureInfo',
            layers: NLCD_LAYER, query_layers: NLCD_LAYER, srs: 'EPSG:4326',
            bbox: [lonDeg - d, latDeg - d, lonDeg + d, latDeg + d].join(','),
            width: '3', height: '3', x: '1', y: '1', info_format: 'application/json',
        }));
        return j.features?.[0]?.properties?.PALETTE_INDEX;
    }

    // USDA Soil Data Access: SQL in, rows as objects out (form POST avoids a CORS preflight)
    async function sda(query) {
        const j = await fetchJson(SDA_URL, { method: 'POST', body: new URLSearchParams({ query, format: 'JSON+COLUMNNAME' }) });
        const [head, ...rows] = j.Table || [];
        return head ? rows.map(r => Object.fromEntries(head.map((h, i) => [h, r[i]]))) : [];
    }

    // Instances can each take 15-40 s when loaded, so ask all and keep the first answer
    // and retry once after quick refusals (rate limits)
    async function overpass(query) {
        for (let attempt = 0; attempt < 2; attempt++) {
            const ctl = new AbortController();
            const t0 = Date.now();
            try {
                return await Promise.any(OVERPASS_URLS.map(url => fetchJson(url,
                    { method: 'POST', body: new URLSearchParams({ data: query }), signal: ctl.signal }, 60000)));
            } catch (e) {
                if (Date.now() - t0 > 20000) break;
                await new Promise(r => setTimeout(r, 5000));
            } finally {
                ctl.abort();
            }
        }
        throw new Error('The OpenStreetMap feature service (Overpass) is busy; try again in a minute');
    }

    function osmGeoJson(elements) {
        return {
            type: 'FeatureCollection',
            features: elements.map(el => {
                let geometry = null;
                if (el.type === 'node') geometry = { type: 'Point', coordinates: [el.lon, el.lat] };
                else if (el.geometry) geometry = { type: 'LineString', coordinates: el.geometry.map(g => [g.lon, g.lat]) };
                else if (el.center) geometry = { type: 'Point', coordinates: [el.center.lon, el.center.lat] };
                return geometry && { type: 'Feature', geometry, properties: { ...el.tags, osm_id: `${el.type}/${el.id}` } };
            }).filter(Boolean),
        };
    }

    const around = (p, radius) => `(around:${Math.round(radius)},${deg(p.lat).toFixed(5)},${deg(p.lon).toFixed(5)})`;
    const OSM_SOURCE = 'OpenStreetMap contributors (ODbL), via the Overpass API';

    function osmHtml(q, rows) {
        return tableHtml([['Name', q.name], ...rows], [['View on OpenStreetMap', `https://www.openstreetmap.org/${q.osm_id}`]]);
    }

    function circlePositions(lon, lat, radius, segments = 128) {
        const R = bodyR();
        const pts = [];
        for (let k = 0; k <= segments; k++) {
            const t = 2 * Math.PI * k / segments;
            const la = lat + radius * Math.sin(t) / R;
            pts.push(Cesium.Cartesian3.fromRadians(lon + radius * Math.cos(t) / (R * Math.cos(lat)), la, 0, ellipsoid()));
        }
        return pts;
    }

    // Off-Earth layers colour the globe from the terrain heights (a globe material),
    // or switch on a colour elevation map from planet-bodies.js on bodies without
    // terrain. Same contract as LAYERS, plus globe: {ramp?: {type, min, max},
    // contour?: {spacing}} and legend: {title, colors, lo, hi}.
    const HEAT = ['#30123b', '#4662d7', '#36aaf9', '#1ae4b6', '#72fe5e', '#c8ef34',
                  '#faba39', '#f66b19', '#ca2a04', '#7a0403']; // turbo
    const globeLayers = new Map(); // kind -> globe spec
    const bodyInfo = () => window.PlanetBodies?.get(body) || {};
    const hasTerrain = () => !(getViewer().terrainProvider instanceof Cesium.EllipsoidTerrainProvider);
    const fmtH = (m) => Math.abs(m) >= 1000 ? `${(m / 1000).toFixed(2)} km` : `${Math.round(m)} m`;
    const terrainSource = () => {
        if (isEarth) return 'Cesium World Terrain (Cesium ion), built from SRTM, USGS 3DEP and other national elevation models';
        const t = bodyInfo().terrain || {};
        return `${t.name || 'Terrain model'}${t.link ? ` (${t.link})` : ''}`;
    };
    const heightDatum = () => isEarth
        ? 'above the WGS84 ellipsoid, which can sit tens of metres off sea level'
        : `relative to the ${fmtM(bodyR())} reference sphere`;
    // A named feature with a size: 1.5 diameters; otherwise about the area in view
    const planetRadius = (p) => clamp(p.sizeM ? p.sizeM * 1.5
        : getViewer().camera.positionCartographic.height * 1.2, 5000, 1500000);

    // `fill` < 1 puts the whole ramp in the first part and holds the last colour
    function rampCanvas(colors, fill = 1) {
        const c = document.createElement('canvas');
        c.width = 256;
        c.height = 1;
        const g = c.getContext('2d');
        const grad = g.createLinearGradient(0, 0, 256 * fill, 0);
        colors.forEach((col, i) => grad.addColorStop(i / (colors.length - 1), col));
        g.fillStyle = grad;
        g.fillRect(0, 0, 256, 1);
        return c;
    }

    function applyGlobeMaterial() {
        const globe = getViewer().scene.globe;
        let ramp = null, contour = null;
        globeLayers.forEach(g => { ramp = g.ramp || ramp; contour = g.contour || contour; });
        // SlopeRamp maps 0-90 degrees across the image; the colours span 0-45
        const rampFabric = ramp && (ramp.type === 'slope'
            ? { type: 'SlopeRamp', uniforms: { image: rampCanvas(ramp.colors || HEAT, 0.5) } }
            : { type: 'ElevationRamp',
                uniforms: { image: rampCanvas(ramp.colors || HEAT), minimumHeight: ramp.min, maximumHeight: ramp.max } });
        const contourFabric = contour && { type: 'ElevationContour',
            uniforms: { width: 2, spacing: contour.spacing, color: Cesium.Color.WHITE.withAlpha(0.9) } };
        if (rampFabric && contourFabric) {
            globe.material = new Cesium.Material({ translucent: false, fabric: {
                type: 'DeepGISRampContour',
                materials: { rampMaterial: rampFabric, contourMaterial: contourFabric },
                components: {
                    diffuse: 'contourMaterial.alpha == 0.0 ? rampMaterial.diffuse : contourMaterial.diffuse',
                    alpha: 'max(contourMaterial.alpha, rampMaterial.alpha)',
                },
            } });
        } else if (rampFabric || contourFabric) {
            globe.material = new Cesium.Material({ translucent: false, fabric: rampFabric || contourFabric });
        } else {
            globe.material = undefined;
        }
    }

    // Sorted terrain heights on a grid over the area, read at a level whose tiles are
    // about a quarter of the radius across: a handful of tiles, not hundreds
    async function areaHeights(p, radius) {
        const tp = getViewer().terrainProvider;
        const R = bodyR();
        const radiusDeg = Cesium.Math.toDegrees(radius / R);
        const level = clamp(Math.round(Math.log2(180 / Math.max(radiusDeg / 2, 1e-6))), 0, 15);
        const pts = [];
        const n = 24;
        for (let i = 0; i <= n; i++) {
            for (let j = 0; j <= n; j++) {
                const e = (2 * i / n - 1) * radius, no = (2 * j / n - 1) * radius;
                if (e * e + no * no <= radius * radius) {
                    pts.push(new Cesium.Cartographic(p.lon + e / (R * Math.cos(p.lat)), p.lat + no / R));
                }
            }
        }
        let samples;
        try {
            samples = await Cesium.sampleTerrain(tp, level, pts);
        } catch (e) {
            samples = await Cesium.sampleTerrainMostDetailed(tp, pts);
        }
        const h = samples.map(s => s.height).filter(Number.isFinite).sort((a, b) => a - b);
        if (h.length < 3) throw new Error('No terrain heights here yet; try again once the surface has loaded');
        return h;
    }

    function niceStep(x) {
        const p = 10 ** Math.floor(Math.log10(x));
        return [1, 2, 5, 10].map(m => m * p).find(s => s >= x);
    }

    function elevationImagery(p, radius) {
        const info = bodyInfo();
        const src = (info.elevationImagery || []).map(id => (info.imagery || []).find(s => s.id === id)).find(Boolean);
        if (!src) throw new Error(`No elevation data for ${info.name || body}`);
        return {
            imagery: window.PlanetBodies.imageryProvider(src, ellipsoid(), Cesium),
            imageryAlpha: 1,
            area: { lon: p.lon, lat: p.lat, radius },
            lines: [['step', `Showing ${src.name}: elevation as colour (an image map; there is no height model here to measure)`]],
            sources: [`${src.credit}${src.link ? ` (${src.link})` : ''}`],
        };
    }

    const fmtKm = (km) => `${km >= 100 ? Math.round(km) : km.toFixed(1)} km`;
    const CRATER_COLORS = { lola: '#ff9f1c', lroc: '#22d3ee', found: '#4ade80', missed: '#f43f5e', unmatched: '#e879f9' };

    // A crater {lon, lat (degrees), diameter_km, name?, source?} as a rim circle on the ground
    function craterRing(c, color, note) {
        const r = c.diameter_km * 500;
        const title = c.name ? `${c.name} (${fmtKm(c.diameter_km)})` : `Crater, ${fmtKm(c.diameter_km)}`;
        const source = { lola: 'LOLA large crater catalogue (Head et al. 2010)',
                         lroc: 'LROC 5-20 km crater database (Povilaitis et al. 2017)' }[c.source];
        return {
            name: title,
            description: tableHtml([['Name', c.name], ['Diameter', fmtKm(c.diameter_km)],
                ['Centre', `${c.lat.toFixed(3)}°, ${c.lon.toFixed(3)}°`], ['Catalogue', source], ['Check', note]]),
            polyline: {
                positions: circlePositions(rad(c.lon), rad(c.lat), r, c.diameter_km >= 20 ? 96 : 48),
                clampToGround: true, width: c.diameter_km >= 20 ? 2.5 : 1.5,
                material: Cesium.Color.fromCssColorString(color).withAlpha(0.9),
            },
        };
    }

    let craterCheck = null; // data source of the latest crater check

    function clearCraterCheck() {
        if (craterCheck) getViewer().dataSources.remove(craterCheck, true);
        craterCheck = null;
    }

    // The view's ground footprint as [[lon, lat]] in degrees on this body, or null when a corner misses the ground
    function viewFootprint() {
        const scene = getViewer().scene, canvas = scene.canvas;
        const w = Math.max(canvas.clientWidth - 1, 0), h = Math.max(canvas.clientHeight - 1, 0);
        const ring = [];
        for (const [x, y] of [[0, 0], [w, 0], [w, h], [0, h]]) {
            const ray = scene.camera.getPickRay(new Cesium.Cartesian2(x, y));
            const hit = ray && scene.globe.pick(ray, scene);
            if (!hit) return null;
            const c = Cesium.Cartographic.fromCartesian(hit, ellipsoid());
            ring.push([deg(c.longitude), deg(c.latitude)]);
        }
        return ring;
    }

    // find_objects on the Moon: each crater mask as a circle of the same area at its centre, checked
    // against the catalogued craters lying wholly in view (craters.score). The view is kept as an
    // accuracy record of the model when signed in (evaluations.py).
    async function checkCraters(ui, id, out, { model = 'sam3', name = 'SAM 3' } = {}) {
        const ell = ellipsoid();
        const now = Cesium.JulianDate.now();
        const detections = ui.analysisObjects().filter(o => /crater/.test(o.label) && o.areaM2 > 0).map(o => {
            const pts = o.entities.flatMap(e => e.polygon?.hierarchy?.getValue(now)?.positions || []);
            if (!pts.length) return null;
            const sum = pts.reduce((s, q) => Cesium.Cartesian3.add(s, q, s), new Cesium.Cartesian3());
            const c = Cesium.Cartographic.fromCartesian(sum, ell);
            return c && { lon: deg(c.longitude), lat: deg(c.latitude), diameter_km: 2 * Math.sqrt(o.areaM2 / Math.PI) / 1000 };
        }).filter(Boolean);
        const footprint = viewFootprint();
        if (!footprint) {
            out.msg('step', 'To check the craters against the catalogues, tilt the camera down so the whole view is ground.');
            return;
        }
        const edge = (a, b) => distanceM(...[...footprint[a], ...footprint[b]].map(rad));
        const metres_per_pixel = (edge(0, 1) + edge(3, 2)) / 2 / getViewer().scene.canvas.width;
        let r;
        try {
            const resp = await fetch(PILOT_CRATER_SCORE_URL, {
                method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ footprint, detections, model, metres_per_pixel }),
            });
            r = await resp.json().catch(() => ({}));
            if (!resp.ok) throw new Error(r.error || `HTTP ${resp.status}`);
        } catch (e) {
            out.msg('error', `Crater check: ${e.message || e}`);
            return;
        }
        check(id);
        const pct = (v) => v === null ? '-' : `${Math.round(v * 100)}%`;
        const floor = fmtKm(r.complete_km);
        if (!r.catalogued && !r.detections) {
            out.msg('step', `No catalogued crater of ${floor} or larger lies wholly in view, and ${name} outlined none that size, ` +
                'so there is nothing to check here. Zoom out to take in more craters.');
            return;
        }
        out.msg('ai', `Against the crater catalogues (craters of ${floor} and larger lying wholly in view): ${name} found ` +
            `${r.found} of ${r.catalogued} catalogued craters (recall ${pct(r.recall)}), and ${r.matched} of its ` +
            `${r.detections} outlines that size are catalogued craters (precision ${pct(r.precision)}).`);
        r.bins.forEach(b => out.msg('geo', `${b.max_km ? `${b.min_km} to ${b.max_km} km` : `${b.min_km} km and larger`}: ` +
            `found ${b.found} of ${b.catalogued} catalogued, ${b.matched} of ${b.detections} outlines matched`));
        if (r.matched) {
            out.msg('step', `Matched outlines sit ${pct(r.median_centre_offset)} of the crater radius off centre and measure ` +
                `${r.median_diameter_ratio.toFixed(2)}× the catalogued diameter (medians).`);
        }
        out.msg('step', 'A match is an outline centred within half a catalogued crater\'s radius, with a diameter within 1.5× of it. ' +
            `${r.unscored_detections ? `${r.unscored_detections} smaller or edge-cut outlines are not scored. ` : ''}` +
            'Green rims: found; red: missed; violet: outlines with no catalogued crater (an uncatalogued crater or a false detection).');
        r.sources.forEach(s => out.msg('step', `Source: ${s}`));
        clearCraterCheck();
        const ds = new Cesium.CustomDataSource('ai-pilot-crater-check');
        r.found_craters.forEach(c => ds.entities.add(craterRing(c, CRATER_COLORS.found, `Found by ${name}`)));
        r.missed_craters.forEach(c => ds.entities.add(craterRing(c, CRATER_COLORS.missed, `Missed by ${name}`)));
        r.false_detections.forEach(c => ds.entities.add(craterRing({ ...c, name: `${name} outline` }, CRATER_COLORS.unmatched,
            'No catalogued crater matches it')));
        await getViewer().dataSources.add(ds);
        craterCheck = ds;
        const sofar = (r.history || []).find(h => h.model === model && h.source === 'viewer');
        if (sofar && sofar.views > 1) {
            out.msg('step', `Over the ${sofar.views} checks of ${name} kept so far: recall ${pct(sofar.recall)} ` +
                `(${sofar.found} of ${sofar.catalogued}), precision ${pct(sofar.precision)} (${sofar.matched} of ${sofar.detections}).`);
        }
        out.noted?.(`Crater check of ${name} against the LOLA and LROC catalogues (${floor} and larger, wholly in view): ` +
            `recall ${pct(r.recall)} (${r.found} of ${r.catalogued}), precision ${pct(r.precision)} (${r.matched} of ${r.detections}).`);
    }

    const needTerrain = (title) => {
        if (!hasTerrain()) throw new Error(`${title} needs a terrain model, and ${bodyInfo().name || body} has none here`);
    };

    const PLANET_LAYERS = {
        elevation: {
            title: 'Elevation', radius: planetRadius,
            async load(p, radius, a = {}) {
                if (!hasTerrain()) return elevationImagery(p, radius);
                const h = await areaHeights(p, radius);
                const lo = h[0], hi = h[h.length - 1];
                const cmap = cmapOf(a, null);
                const colors = cmap ? COLORMAPS[cmap] : HEAT;
                return {
                    globe: { ramp: { type: 'elevation', min: lo, max: Math.max(hi, lo + 1), colors } },
                    legend: { title: cmap ? `Elevation (${cmap})` : 'Elevation', colors, lo: fmtH(lo), hi: fmtH(hi) },
                    lines: [['step', `Elevation within ${fmtM(radius)} of ${p.label}: ${fmtH(lo)} to ${fmtH(hi)}, ` +
                        `median ${fmtH(h[Math.floor(h.length / 2)])}, ${heightDatum()}. Colours stretch over this range` +
                        (isEarth ? ' and replace the satellite imagery while the layer is shown.' : '.')]],
                    sources: [terrainSource()],
                };
            },
        },
        slope: {
            title: 'Slope', radius: planetRadius,
            async load(p, radius) {
                needTerrain('Slope');
                return {
                    globe: { ramp: { type: 'slope' } },
                    legend: { title: 'Slope', colors: HEAT, lo: '0°', hi: '45°+' },
                    lines: [['step', 'Slope of the terrain surface, from flat (dark blue) to 45° or steeper (dark red).']],
                    sources: [terrainSource()],
                };
            },
        },
        contours: {
            title: 'Contours', radius: planetRadius,
            async load(p, radius) {
                needTerrain('Contours');
                const h = await areaHeights(p, radius);
                const spacing = niceStep(Math.max(h[h.length - 1] - h[0], 10) / 12);
                return {
                    globe: { contour: { spacing } },
                    lines: [['step', `Contour lines every ${fmtH(spacing)} (${fmtH(h[0])} to ${fmtH(h[h.length - 1])} within ${fmtM(radius)} of ${p.label}).`]],
                    sources: [terrainSource()],
                };
            },
        },
        craters: {
            title: 'Craters', radius: planetRadius,
            async load(p, radius, a = {}) {
                const params = { lat: deg(p.lat).toFixed(5), lon: deg(p.lon).toFixed(5), radius_m: String(Math.round(radius)) };
                if (a.min_km) params.min_km = String(a.min_km);
                const j = await serverJson(PILOT_CRATERS_URL, params, 'crater catalogue', 'The crater catalogue');
                const size = a.min_km ? ` of ${fmtKm(a.min_km)} and larger` : '';
                if (!j.total) {
                    return { lines: [], sources: [], empty: `No catalogued craters${size} centred within ${fmtM(radius)} of ${p.label}` };
                }
                const shown = j.craters.length;
                const lines = [['step', `${j.total} catalogued craters${size} centred within ${fmtM(radius)} of ${p.label}: ` +
                    `${j.by_source.lola} of 20 km and larger (orange rims), ${j.by_source.lroc} of 5 to 20 km (cyan)` +
                    `${shown < j.total ? `; the ${shown} largest are drawn` : ''}. Click a rim for its size.`]];
                j.craters.slice(0, 8).forEach(c => lines.push(['geo',
                    `${c.name || 'Unnamed crater'}: ${fmtKm(c.diameter_km)} across, ${fmtM(c.distance_km * 1000)} from the centre`]));
                if (j.complete_km >= 20 && !a.min_km) {
                    lines.push(['step', 'Poleward of 60° only craters of 20 km and larger are catalogued, so smaller ones are not drawn there.']);
                }
                return {
                    entities: j.craters.map(c => craterRing(c, CRATER_COLORS[c.source])),
                    lines,
                    sources: j.sources,
                };
            },
        },
    };
    const layerSpecs = () => isEarth ? LAYERS : PLANET_LAYERS;
    const terrainRadius = (p) => p.sizeM ? clamp(p.sizeM / 2, 500, 50000) : 5000;


    // Each kind: load(p, radius, action) -> {fc?, style?, decorate?(entity, props),
    // imagery?, imageryAlpha?, area?, ring?, lines: [[msgKind, text]], sources: [text], empty}
    // (ring: where to draw the radius circle when it is not around the asked-for point)
    const LAYERS = {
        geology: {
            title: 'Geology', radius: 5000,
            async load(p, radius) {
                const unitsPending = mapUnits(p.lon, p.lat, radius);
                const data = await loadGeology();
                const found = data.features
                    .map(f => ({ f, d: featureDistance(f, p.lon, p.lat) }))
                    .filter(x => x.d <= radius)
                    .sort((x, y) => x.d - y.d);
                const byName = new Map(found.map(x => [x.f.properties.name, x]));
                const lines = [];
                const sites = found.filter(x => x.f.geometry.type === 'Point');
                if (sites.length) {
                    lines.push(['step', `Geologic sites within ${fmtM(radius)} of ${p.label} ` +
                        '(click a marker for rock units and sources):']);
                    sites.forEach(({ f, d }) => lines.push(['geo',
                        `${f.properties.name}, ${fmtM(d)}: ${f.properties.category}; ${f.properties.age}`]));
                }
                const { sampled, units } = await unitsPending;
                const top = units.slice(0, 8);
                if (top.length) {
                    lines.push(['step', `Geologic map units within ${fmtM(radius)} of ${p.label} ` +
                        `(Macrostrat, ${sampled} sample points; map overlay shown):`]);
                    top.forEach(x => lines.push(['geo', unitLine(x)]));
                }
                return {
                    fc: { type: 'FeatureCollection', features: found.map(x => x.f) },
                    style: { fill: Cesium.Color.ORANGE.withAlpha(0.15), markerColor: Cesium.Color.ORANGERED, markerSymbol: 'mountain' },
                    decorate(e) {
                        const hit = byName.get(e.name);
                        if (hit) e.description = geologyHtml(hit.f.properties, hit.d);
                        if (e.billboard) pinLabel(e, e.name);
                    },
                    imagery: new Cesium.UrlTemplateImageryProvider({
                        url: MACROSTRAT_TILES, tileWidth: 512, tileHeight: 512, maximumLevel: 13,
                        rectangle: areaRect(p.lon, p.lat, radius),
                        credit: new Cesium.Credit('Geologic map: Macrostrat (CC BY 4.0)'),
                    }),
                    imageryAlpha: 0.55,
                    lines,
                    sources: [...new Set(top.map(x => x.ref).filter(Boolean))],
                    empty: `No geologic data found within ${fmtM(radius)} of ${p.label}`,
                };
            },
        },

        faults: {
            title: 'Faults', radius: 15000,
            async load(p, radius) {
                const fc = await arcgisNear(QFAULTS_URL, p, radius, {
                    outFields: 'fault_name,section_name,age,slip_rate,slip_sense,dip_direction,class,mapped_scale,fault_url',
                    maxAllowableOffset: '0.0001', resultRecordCount: '2000',
                });
                const groups = new Map();
                fc.features.forEach(f => {
                    const q = f.properties, d = featureDistance(f, p.lon, p.lat);
                    const key = `${q.fault_name}|${q.section_name || ''}`;
                    const g = groups.get(key);
                    if (g) g.d = Math.min(g.d, d); else groups.set(key, { q, d });
                });
                const list = [...groups.values()].sort((x, y) => x.d - y.d);
                const lines = list.length ? [['step', `Quaternary faults within ${fmtM(radius)} of ${p.label} ` +
                    `(USGS; ${list.length === 1 ? '1 fault' : `${list.length} faults and fault sections`}, nearest first; click a line for its report):`]] : [];
                list.slice(0, 12).forEach(({ q, d }) => {
                    const motion = [q.slip_sense, q.slip_rate].filter(v => v && v !== 'Unspecified').join(', ');
                    const section = q.section_name ? `, ${q.section_name.replace(/\s+section$/i, '')} section` : '';
                    lines.push(['geo', `${q.fault_name}${section}: ` +
                        `last moved ${q.age || 'at an unknown time'}${motion ? `; ${motion}` : ''} [${nearestText(d)}]`]);
                });
                return {
                    fc, style: { stroke: Cesium.Color.ORANGERED, strokeWidth: 3 },
                    decorate(e, q) {
                        if (e.polyline) {
                            e.polyline.material = faultColor(q.age);
                            e.polyline.width = 3;
                        }
                        e.name = q.fault_name;
                        e.description = tableHtml([['Fault', q.fault_name], ['Section', q.section_name],
                            ['Most recent movement', q.age], ['Slip sense', q.slip_sense], ['Slip rate', q.slip_rate],
                            ['Dip direction', q.dip_direction], ['Class', q.class], ['Mapped at', q.mapped_scale]],
                            [['USGS fault report', q.fault_url]]);
                    },
                    lines,
                    sources: ['U.S. Geological Survey and state geological surveys, Quaternary Fault and Fold Database of the United States'],
                    empty: `No mapped Quaternary faults within ${fmtM(radius)} of ${p.label} (the USGS database covers the US)`,
                };
            },
        },

        flood: {
            title: 'Flood zones', radius: 3000,
            async load(p, radius) {
                const [fc, centre] = await Promise.all([
                    arcgisNear(FEMA_ZONES_URL, p, radius, {
                        where: "SFHA_TF = 'T' OR ZONE_SUBTY LIKE '%0.2%'",
                        outFields: 'FLD_ZONE,ZONE_SUBTY,SFHA_TF', maxAllowableOffset: '0.0001', resultRecordCount: '500',
                    }),
                    arcgisNear(FEMA_ZONES_URL, p, 1, { outFields: 'FLD_ZONE,ZONE_SUBTY,SFHA_TF', returnGeometry: 'false' })
                        .catch(() => null),
                ]);
                const tally = new Map();
                fc.features.forEach(f => {
                    const k = floodLabel(f.properties);
                    tally.set(k, (tally.get(k) || 0) + 1);
                });
                const here = centre?.features?.[0] ? floodLabel(centre.features[0].properties) : null;
                const lines = [];
                if (here || tally.size) {
                    lines.push(['step', `FEMA flood zones within ${fmtM(radius)} of ${p.label} ` +
                        '(blue: 1% annual chance, orange: 0.2%; click an area for its zone):']);
                    if (here) lines.push(['geo', `At the centre: ${here}`]);
                    [...tally.entries()].sort((x, y) => y[1] - x[1])
                        .forEach(([k, n]) => lines.push(['geo', `${k}: ${plural(n, 'mapped area')}`]));
                    if (!tally.size) lines.push(['geo', 'No 1% or 0.2% annual chance flood areas mapped in the circle']);
                }
                return {
                    fc, style: { fill: Cesium.Color.DODGERBLUE.withAlpha(0.35) },
                    decorate(e, q) {
                        const floodway = String(q.ZONE_SUBTY || '').includes('FLOODWAY');
                        if (e.polygon) {
                            e.polygon.material = q.SFHA_TF === 'T'
                                ? (floodway ? Cesium.Color.NAVY : Cesium.Color.DODGERBLUE).withAlpha(0.4)
                                : Cesium.Color.ORANGE.withAlpha(0.3);
                        }
                        e.name = `Flood zone ${q.FLD_ZONE}`;
                        e.description = tableHtml([['Zone', floodLabel(q)], ['Subtype', q.ZONE_SUBTY],
                            ['Special flood hazard area', q.SFHA_TF === 'T' ? 'Yes' : 'No']],
                            [['FEMA Flood Map Service Center (official maps)', 'https://msc.fema.gov/portal/home']]);
                    },
                    lines,
                    sources: ['FEMA National Flood Hazard Layer (NFHL); use the FEMA Flood Map Service Center for official determinations'],
                    empty: `No FEMA flood map data within ${fmtM(radius)} of ${p.label}; the map may not cover this area (US only)`,
                };
            },
        },

        fires: {
            title: 'Fire perimeters', radius: 20000,
            async load(p, radius) {
                const fc = await arcgisNear(NIFC_URL, p, radius, {
                    outFields: 'INCIDENT,FIRE_YEAR_INT,GIS_ACRES,AGENCY,SOURCE',
                    orderByFields: 'GIS_ACRES DESC', resultRecordCount: '200', maxAllowableOffset: '0.0005',
                });
                const fires = new Map();
                fc.features.forEach(f => {
                    const q = f.properties, d = featureDistance(f, p.lon, p.lat);
                    // Agencies often each map the same fire, with differently cased names
                    const key = `${String(q.INCIDENT || '').trim().toLowerCase()}|${q.FIRE_YEAR_INT}`;
                    const g = fires.get(key);
                    if (g) { g.acres = Math.max(g.acres, q.GIS_ACRES || 0); g.d = Math.min(g.d, d); }
                    else fires.set(key, { q, acres: q.GIS_ACRES || 0, d });
                });
                const list = [...fires.values()].sort((x, y) => y.acres - x.acres);
                const years = list.map(x => x.q.FIRE_YEAR_INT).filter(Number.isFinite);
                const span = years.length ? `, ${Math.min(...years)}-${Math.max(...years)}` : '';
                const lines = list.length ? [['step', `Past fire perimeters within ${fmtM(radius)} of ${p.label} ` +
                    `(NIFC, ${plural(list.length, 'fire')}${span}${fc.features.length >= 200 ? ', largest 200 shown' : ''}; largest first):`]] : [];
                list.slice(0, 12).forEach(({ q, acres, d }) => lines.push(['geo',
                    `${q.INCIDENT || 'Unnamed fire'} (${q.FIRE_YEAR_INT || 'year unknown'}): ` +
                    `${Math.round(acres).toLocaleString()} acres${q.AGENCY ? `, ${q.AGENCY}` : ''} [${nearestText(d)}]`]));
                return {
                    fc, style: { fill: Cesium.Color.RED.withAlpha(0.25) },
                    decorate(e, q) {
                        if (e.polygon) e.polygon.material = Cesium.Color.RED.withAlpha(0.25);
                        e.name = `${q.INCIDENT || 'Fire'} (${q.FIRE_YEAR_INT || '?'})`;
                        e.description = tableHtml([['Fire', q.INCIDENT], ['Year', q.FIRE_YEAR_INT],
                            ['Acres', q.GIS_ACRES && Math.round(q.GIS_ACRES).toLocaleString()],
                            ['Agency', q.AGENCY], ['Perimeter source', q.SOURCE]]);
                    },
                    lines,
                    sources: ['National Interagency Fire Center, InterAgency Fire Perimeter History (all years)'],
                    empty: `No recorded fire perimeters within ${fmtM(radius)} of ${p.label} (NIFC history, US only)`,
                };
            },
        },

        river: {
            title: 'River trace', radius: null,
            async load(p, radius, a) {
                const km = a.distance_km || 50;
                const wkt = `POINT(${deg(p.lon).toFixed(5)} ${deg(p.lat).toFixed(5)})`;
                const pos = await fetchJson(`${NLDI_URL}/comid/position?coords=${encodeURIComponent(wkt)}`);
                const comid = pos.features?.[0]?.properties?.comid;
                if (!comid) throw new Error(`No mapped stream or river at ${p.label}`);
                const nav = `${NLDI_URL}/comid/${comid}/navigation/DM`;
                const [flow, sites] = await Promise.all([
                    fetchJson(`${nav}/flowlines?distance=${km}`),
                    fetchJson(`${nav}/nwissite?distance=${km}`).catch(() => ({ features: [] })),
                ]);
                const ids = sites.features.map(f => String(f.properties.identifier || '').replace(/^USGS-/, ''));
                const live = new Map();
                if (ids.length) {
                    const iv = await fetchJson(`${NWIS_IV_URL}?` + new URLSearchParams({
                        // Without a period NWIS returns each gauge's last value ever, which can be decades old
                        format: 'json', parameterCd: '00060', period: 'PT12H', sites: ids.slice(0, 100).join(','),
                    })).catch(() => null);
                    (iv?.value?.timeSeries || []).forEach(ts => {
                        const v = ts.values?.[0]?.value?.slice(-1)[0];
                        const q = v ? Number(v.value) : NaN;
                        if (Number.isFinite(q) && q > -999999) {
                            live.set(ts.sourceInfo.siteCode[0].value, { q, t: v.dateTime });
                        }
                    });
                }
                const gauges = sites.features.map((f, i) => {
                    const [x, y] = f.geometry.coordinates;
                    return { f, id: ids[i], name: f.properties.name, live: live.get(ids[i]),
                             d: distanceM(p.lon, p.lat, rad(x), rad(y)) };
                }).sort((x, y) => x.d - y.d);
                const when = (t) => new Date(t).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
                const flowText = (g) => g.live ? `${g.live.q.toLocaleString()} ft³/s at ${when(g.live.t)}` : 'no live discharge reading';
                const fc = {
                    type: 'FeatureCollection',
                    features: [
                        ...flow.features.map(f => ({ ...f, properties: { kind: 'flowline' } })),
                        ...gauges.map(g => ({ type: 'Feature', geometry: g.f.geometry, properties: {
                            kind: 'gauge', name: g.name, site: g.id, flow: flowText(g), live: !!g.live } })),
                    ],
                };
                const withFlow = gauges.filter(g => g.live);
                const lines = [['step', `Downstream from ${p.label}: ${km} km traced on the NHDPlus river network, ` +
                    `${plural(gauges.length, 'USGS monitoring site')} (${withFlow.length} with live discharge):`]];
                withFlow.forEach(g => lines.push(['geo', `${g.name} (USGS ${g.id}): ${flowText(g)} [${fmtM(g.d)} from the start]`]));
                if (gauges.length && !withFlow.length) lines.push(['geo', 'None of the downstream sites is reporting live discharge']);
                if (gauges.length > withFlow.length && withFlow.length) {
                    lines.push(['geo', `${plural(gauges.length - withFlow.length, 'other site')} without a live discharge reading`]);
                }
                return {
                    fc, style: { stroke: Cesium.Color.DODGERBLUE, strokeWidth: 4, markerColor: Cesium.Color.DODGERBLUE, markerSymbol: 'water' },
                    decorate(e, q) {
                        if (q.kind === 'flowline' && e.polyline) {
                            e.polyline.material = Cesium.Color.DODGERBLUE;
                            e.polyline.width = 4;
                            e.name = 'Downstream flow path';
                        } else if (q.kind === 'gauge') {
                            if (q.live) pinLabel(e, q.flow.split(' at ')[0]); else dot(e, Cesium.Color.LIGHTSKYBLUE);
                            e.name = q.name;
                            e.description = tableHtml([['Site', q.name], ['USGS site number', q.site], ['Discharge', q.flow]],
                                [['USGS monitoring location page', `https://waterdata.usgs.gov/monitoring-location/${q.site}/`]]);
                        }
                    },
                    area: boundsArea(flow),
                    lines,
                    sources: ['USGS Network-Linked Data Index (NHDPlus V2 flowlines)',
                        'USGS Water Services instantaneous values (provisional data, subject to revision)'],
                    empty: '',
                };
            },
        },

        landcover: {
            title: 'Land cover', radius: 5000,
            async load(p, radius) {
                const pts = ringPoints(p.lon, p.lat, radius, [[0.5, 8], [1, 16]]);
                const vals = await Promise.all(pts.map(([x, y]) => nlcdAt(deg(x), deg(y)).catch(() => null)));
                const counts = new Map();
                let n = 0;
                vals.forEach(v => {
                    if (!NLCD_CLASSES[v]) return;
                    counts.set(v, (counts.get(v) || 0) + 1);
                    n++;
                });
                const lines = [];
                if (n) {
                    lines.push(['step', `Land cover within ${fmtM(radius)} of ${p.label} ` +
                        `(NLCD 2021, ${n} sample points; map overlay shown):`]);
                    if (NLCD_CLASSES[vals[0]]) lines.push(['geo', `At the centre: ${NLCD_CLASSES[vals[0]]}`]);
                    [...counts.entries()].sort((x, y) => y[1] - x[1])
                        .forEach(([c, k]) => lines.push(['geo', `${Math.round(100 * k / n)}% ${NLCD_CLASSES[c]}`]));
                }
                return {
                    imagery: new Cesium.WebMapServiceImageryProvider({
                        url: NLCD_WMS, layers: NLCD_LAYER, rectangle: areaRect(p.lon, p.lat, radius),
                        parameters: { transparent: true, format: 'image/png' },
                        credit: new Cesium.Credit('Land cover: NLCD 2021 (MRLC)'),
                    }),
                    imageryAlpha: 0.6,
                    lines,
                    sources: n ? ['Multi-Resolution Land Characteristics Consortium, National Land Cover Database 2021 (30 m, contiguous US)'] : [],
                    empty: `No NLCD land cover within ${fmtM(radius)} of ${p.label}; it covers the contiguous US only`,
                };
            },
        },

        soils: {
            title: 'Soils', radius: 300,
            async load(p, radius) {
                const ring = ringPoints(p.lon, p.lat, radius, [[1, 24]]).slice(1);
                const xy = ([x, y]) => `${deg(x).toFixed(6)} ${deg(y).toFixed(6)}`;
                const polygon = `polygon((${[...ring, ring[0]].map(xy).join(', ')}))`;
                const units = (geom) => `SELECT * FROM SDA_Get_Mukey_from_intersection_with_WktWgs84('${geom}')`;
                const [rows, centre] = await Promise.all([
                    sda('SELECT mu.mukey, mu.muname, l.areaname, c.compname, c.comppct_r, c.drainagecl, c.hydgrp ' +
                        'FROM mapunit mu JOIN legend l ON l.lkey = mu.lkey ' +
                        "LEFT JOIN component c ON c.mukey = mu.mukey AND c.majcompflag = 'Yes' " +
                        `WHERE mu.mukey IN (${units(polygon)}) ORDER BY mu.mukey, c.comppct_r DESC`),
                    sda(units(`point(${xy([p.lon, p.lat])})`)).catch(() => []),
                ]);
                const centreKey = centre[0] && String(Object.values(centre[0])[0]);
                const byUnit = new Map();
                rows.forEach(r => {
                    const u = byUnit.get(r.mukey) || { ...r, comps: [] };
                    if (r.compname) u.comps.push(`${r.compname} ${r.comppct_r || '?'}%`);
                    byUnit.set(r.mukey, u);
                });
                const list = [...byUnit.values()].sort((x, y) => (String(y.mukey) === centreKey) - (String(x.mukey) === centreKey));
                const lines = list.length ? [['step', `Soil map units within ${fmtM(radius)} of ${p.label} ` +
                    '(USDA SSURGO; the overlay shows unit boundaries):']] : [];
                list.slice(0, 8).forEach(u => {
                    const sameName = u.comps.length === 1 && u.compname &&
                        String(u.muname).toLowerCase().startsWith(String(u.compname).toLowerCase());
                    const props = [!sameName && u.comps.join(', '), u.drainagecl,
                        u.hydgrp && `hydrologic group ${u.hydgrp}`].filter(Boolean);
                    lines.push(['geo', `${u.muname}${String(u.mukey) === centreKey ? ' (at the centre)' : ''}` +
                        `${props.length ? ': ' + props.join('; ') : ''}`]);
                });
                const areas = [...new Set(list.map(u => u.areaname).filter(Boolean))];
                return {
                    imagery: new Cesium.WebMapServiceImageryProvider({
                        url: SDM_WMS, layers: 'mapunitpoly', rectangle: areaRect(p.lon, p.lat, Math.max(radius * 1.5, 300)),
                        parameters: { transparent: true, format: 'image/png' },
                        credit: new Cesium.Credit('Soils: USDA NRCS SSURGO'),
                    }),
                    imageryAlpha: 0.9,
                    lines,
                    sources: list.length ? ['USDA NRCS Soil Survey Geographic Database (SSURGO), via Soil Data Access',
                        ...areas.map(a => `Soil survey area: ${a}`)] : [],
                    empty: `No SSURGO soil survey data within ${fmtM(radius)} of ${p.label} (US only)`,
                };
            },
        },

        wildlife: {
            title: 'Wildlife', radius: 2000,
            async load(p, radius) {
                const q = { lat: deg(p.lat).toFixed(5), lng: deg(p.lon).toFixed(5),
                            radius: (radius / 1000).toFixed(2), quality_grade: 'research' };
                const [counts, obs] = await Promise.all([
                    fetchJson(`${INAT_URL}/observations/species_counts?` + new URLSearchParams({ ...q, per_page: '10' })),
                    fetchJson(`${INAT_URL}/observations?` + new URLSearchParams({ ...q, per_page: '200', order_by: 'observed_on' })),
                ]);
                const features = obs.results.filter(o => o.geojson && o.taxon).map(o => ({
                    type: 'Feature', geometry: o.geojson, properties: {
                        common: o.taxon.preferred_common_name || o.taxon.name, sci: o.taxon.name,
                        group: o.taxon.iconic_taxon_name, date: o.observed_on, user: o.user?.login,
                        license: o.license_code, uri: o.uri, photo: o.photos?.[0]?.url?.replace('square', 'small'),
                    },
                }));
                const lines = [];
                if (counts.results.length) {
                    lines.push(['step', `Wildlife within ${fmtM(radius)} of ${p.label} (iNaturalist research grade: ` +
                        `${plural(obs.total_results, 'observation')} of ${counts.total_results.toLocaleString()} species; most observed first):`]);
                    counts.results.forEach(r => lines.push(['geo',
                        `${r.taxon.preferred_common_name || r.taxon.name} (${r.taxon.name}), ` +
                        `${r.taxon.iconic_taxon_name || 'other'}: ${plural(r.count, 'observation')}`]));
                    lines.push(['step', `The map shows the ${features.length} most recent; click a dot for its photo and observer`]);
                }
                const GROUP_COLORS = { Aves: 'DEEPSKYBLUE', Mammalia: 'SIENNA', Reptilia: 'LIMEGREEN', Amphibia: 'TEAL',
                    Insecta: 'GOLD', Arachnida: 'ORANGE', Plantae: 'GREENYELLOW', Fungi: 'ORCHID', Mollusca: 'PINK' };
                return {
                    fc: { type: 'FeatureCollection', features },
                    decorate(e, o) {
                        dot(e, Cesium.Color[GROUP_COLORS[o.group]] || Cesium.Color.WHITE);
                        e.name = o.common;
                        e.description = (o.photo && /^https:\/\//.test(o.photo) ? `<img src="${esc(o.photo)}" style="max-width:100%">` : '') +
                            tableHtml([['Species', `${o.common} (${o.sci})`], ['Group', o.group], ['Observed', o.date],
                                ['Observer', o.user], ['License', o.license || 'all rights reserved']],
                                [['Observation on iNaturalist', o.uri]]);
                    },
                    lines,
                    sources: ['iNaturalist research-grade observations (inaturalist.org); each observation is licensed by its observer'],
                    empty: `No research-grade iNaturalist observations within ${fmtM(radius)} of ${p.label}`,
                };
            },
        },

        trails: {
            title: 'Trails', slow: true, radius: 3000,
            async load(p, radius) {
                const a = around(p, radius);
                const res = await overpass(`[out:json][timeout:25];(way["highway"~"^(path|bridleway)$"]${a};` +
                    `way["highway"~"^(footway|track|cycleway)$"]["name"]${a};);out geom 1500;`);
                const fc = osmGeoJson(res.elements || []);
                const byName = new Map();
                let total = 0, unnamed = 0;
                fc.features.forEach(f => {
                    const m = lineLength(f.geometry.coordinates || []), d = featureDistance(f, p.lon, p.lat);
                    total += m;
                    if (!f.properties.name) { unnamed += m; return; }
                    const g = byName.get(f.properties.name) || { m: 0, d: Infinity };
                    g.m += m; g.d = Math.min(g.d, d);
                    byName.set(f.properties.name, g);
                });
                const lines = fc.features.length ? [['step', `Trails within ${fmtM(radius)} of ${p.label} ` +
                    `(OpenStreetMap: ${fmtM(total)} of paths${byName.size ? `, ${byName.size} named` : ''}; longest first):`]] : [];
                [...byName.entries()].sort((x, y) => y[1].m - x[1].m).slice(0, 12)
                    .forEach(([name, g]) => lines.push(['geo', `${name}: ${fmtM(g.m)} [${nearestText(g.d)}]`]));
                if (unnamed) lines.push(['geo', `Unnamed paths: ${fmtM(unnamed)}`]);
                return {
                    fc, style: { stroke: Cesium.Color.SANDYBROWN, strokeWidth: 3 },
                    decorate(e, q) {
                        if (e.polyline) { e.polyline.material = Cesium.Color.SANDYBROWN; e.polyline.width = 3; }
                        e.name = q.name || 'Unnamed path';
                        e.description = osmHtml(q, [['Type', q.highway], ['Surface', q.surface],
                            ['Difficulty (SAC scale)', q.sac_scale], ['Access', q.access]]);
                    },
                    lines, sources: [OSM_SOURCE],
                    empty: `No trails mapped in OpenStreetMap within ${fmtM(radius)} of ${p.label}`,
                };
            },
        },

        springs: {
            title: 'Springs', slow: true, radius: 5000,
            async load(p, radius) {
                const res = await overpass(`[out:json][timeout:25];` +
                    `node["natural"~"^(spring|hot_spring|geyser)$"]${around(p, radius)};out 500;`);
                const fc = osmGeoJson(res.elements || []);
                const list = fc.features.map(f => ({ q: f.properties, d: featureDistance(f, p.lon, p.lat) }))
                    .sort((x, y) => x.d - y.d);
                const kindOf = (q) => String(q.natural).replace('_', ' ');
                const lines = list.length ? [['step', `Springs within ${fmtM(radius)} of ${p.label} ` +
                    `(OpenStreetMap, ${list.length}; nearest first):`]] : [];
                list.slice(0, 12).forEach(({ q, d }) => lines.push(['geo',
                    `${q.name || `Unnamed ${kindOf(q)}`}${q.name ? ` (${kindOf(q)})` : ''} [${nearestText(d)}]`]));
                return {
                    fc,
                    decorate(e, q) {
                        dot(e, q.natural === 'hot_spring' ? Cesium.Color.TOMATO : Cesium.Color.AQUA);
                        e.name = q.name || `Unnamed ${kindOf(q)}`;
                        e.description = osmHtml(q, [['Type', kindOf(q)], ['Drinking water', q.drinking_water],
                            ['Elevation (m)', q.ele], ['Seasonal', q.seasonal]]);
                    },
                    lines, sources: [OSM_SOURCE],
                    empty: `No springs mapped in OpenStreetMap within ${fmtM(radius)} of ${p.label}`,
                };
            },
        },

        mines: {
            title: 'Mines', slow: true, radius: 5000,
            async load(p, radius) {
                const a = around(p, radius);
                const res = await overpass(`[out:json][timeout:25];(nwr["historic"="mine"]${a};` +
                    `nwr["man_made"~"^(mineshaft|adit)$"]${a};nwr["landuse"="quarry"]${a};nwr["industrial"="mine"]${a};);out center 500;`);
                const fc = osmGeoJson(res.elements || []);
                const typeOf = (q) => q.historic === 'mine' ? 'historic mine' : q.man_made === 'mineshaft' ? 'mine shaft'
                    : q.man_made === 'adit' ? 'adit' : q.landuse === 'quarry' ? 'quarry' : 'mine';
                const list = fc.features.map(f => ({ q: f.properties, d: featureDistance(f, p.lon, p.lat) }))
                    .sort((x, y) => x.d - y.d);
                const lines = list.length ? [['step', `Mines and quarries within ${fmtM(radius)} of ${p.label} ` +
                    `(OpenStreetMap, ${list.length}; nearest first):`]] : [];
                list.slice(0, 12).forEach(({ q, d }) => {
                    const what = [typeOf(q), q.resource && `resource: ${q.resource}`].filter(Boolean).join(', ');
                    lines.push(['geo', `${q.name || 'Unnamed'} (${what}) [${nearestText(d)}]`]);
                });
                return {
                    fc,
                    decorate(e, q) {
                        dot(e, Cesium.Color.DARKORANGE);
                        e.name = q.name || typeOf(q);
                        e.description = osmHtml(q, [['Type', typeOf(q)], ['Resource', q.resource],
                            ['Operator', q.operator], ['Start date', q.start_date]]);
                    },
                    lines, sources: [OSM_SOURCE],
                    empty: `No mines or quarries mapped in OpenStreetMap within ${fmtM(radius)} of ${p.label}`,
                };
            },
        },

        surface_temp: {
            title: 'Surface temperature',
            radius: (p) => p.sizeM ? clamp(p.sizeM / 2, 1000, 20000) : 5000,
            async load(p, radius, a) {
                const cmap = COLORMAPS[a.colormap] ? a.colormap : 'turbo';
                const rect = areaRect(p.lon, p.lat, radius);
                const scene = await landsatScene([deg(rect.west), deg(rect.south), deg(rect.east), deg(rect.north)]);
                if (!scene) return { lines: [], empty: `No Landsat thermal image with under 20% cloud covers ${p.label}` };
                const q = new URLSearchParams({ collection: 'landsat-c2-l2', item: scene.id, assets: 'lwir11' });
                const ring = circlePositions(p.lon, p.lat, radius).map(c => {
                    const g = Cesium.Cartographic.fromCartesian(c);
                    return [deg(g.longitude), deg(g.latitude)];
                });
                const [stats, centre] = await Promise.all([
                    fetchJson(`${PC_DATA_URL}/item/statistics?${q}&nodata=0&max_size=1024`, {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ type: 'Feature', properties: {}, geometry: { type: 'Polygon', coordinates: [ring] } }),
                    }, 40000),
                    fetchJson(`${PC_DATA_URL}/item/point/${deg(p.lon).toFixed(5)},${deg(p.lat).toFixed(5)}?${q}`).catch(() => null),
                ]);
                const s = Object.values(stats?.properties?.statistics || {})[0];
                if (!s || !(s.valid_percent > 0) || !Number.isFinite(s.percentile_2)) {
                    return { lines: [], empty: `The latest clear Landsat image (${scene.id}) has no thermal data over ${p.label}` };
                }
                // A uniform area still gets at least a 1 °C spread
                const lo = s.percentile_2, hi = Math.max(s.percentile_98, lo + 1 / LST_SCALE);
                const when = new Date(scene.properties.datetime);
                const days = Math.round((Date.now() - when) / 86400000);
                const platform = String(scene.properties.platform || 'landsat').replace('landsat-', 'Landsat ');
                const lines = [['step', `Surface temperature within ${fmtM(radius)} of ${p.label}, from the ${platform} image of ` +
                    `${when.toISOString().slice(0, 16).replace('T', ' ')} UTC (${days} day${days === 1 ? '' : 's'} ago, ` +
                    `${Math.round(scene.properties['eo:cloud_cover'])}% cloud over the whole scene):`]];
                const c0 = centre?.values?.[0];
                if (Number.isFinite(c0) && c0 > 0) lines.push(['geo', `At the centre: ${fmtC(dnToC(c0))}`]);
                lines.push(['geo', `Average: ${fmtC(dnToC(s.mean))}`]);
                lines.push(['geo', `Coolest ${fmtC(dnToC(s.min))}, hottest ${fmtC(dnToC(s.max))}`]);
                // valid_percent counts the circle's bounding square, which the circle fills π/4 of
                const covered = Math.min(100, s.valid_percent / (Math.PI / 4));
                if (covered < 95) lines.push(['geo', `The image covers about ${Math.round(covered)}% of the area`]);
                lines.push(['step', 'This is the temperature of the ground and roofs at the time of the image, not the air temperature.']);
                const tiles = new URLSearchParams(q);
                tiles.set('nodata', '0');
                tiles.set('rescale', `${Math.round(lo)},${Math.round(hi)}`);
                tiles.set('colormap_name', cmap);
                tiles.set('format', 'png');
                return {
                    imagery: new Cesium.UrlTemplateImageryProvider({
                        url: `${PC_DATA_URL}/item/tiles/WebMercatorQuad/{z}/{x}/{y}@1x?${tiles}`,
                        rectangle: rect, maximumLevel: 14,
                        credit: new Cesium.Credit('Surface temperature: USGS Landsat Collection 2 via Microsoft Planetary Computer'),
                    }),
                    imageryAlpha: 0.75,
                    lines,
                    legend: { title: `Surface temperature (${cmap}), middle 96% of the area`, colors: COLORMAPS[cmap],
                              lo: `${dnToC(lo).toFixed(1)} °C`, hi: `${dnToC(hi).toFixed(1)} °C` },
                    sources: ['U.S. Geological Survey, Landsat 8-9 Collection 2 Level-2 Surface Temperature (band ST_B10, 30 m), ' +
                              'via Microsoft Planetary Computer', `Scene ${scene.id}`],
                    empty: '',
                };
            },
        },

        ndvi: {
            title: 'Vegetation (NDVI)',
            radius: (p) => p.sizeM ? clamp(p.sizeM / 2, 500, 20000) : 3000,
            async load(p, radius, a) {
                const cmap = cmapOf(a, 'rdylgn');
                const scene = await sentinelScene(p);
                if (!scene) return { lines: [], empty: `No Sentinel-2 image with under 10% cloud covers ${p.label}` };
                // From processing baseline 04.00 (2022) each band's numbers carry a +1000 offset,
                // which cancels in the difference but not in the sum
                const sum = parseFloat(scene.properties['s2:processing_baseline']) >= 4 ? 'B08_b1+B04_b1-2000' : 'B08_b1+B04_b1';
                const q = new URLSearchParams({ collection: 'sentinel-2-l2a', nodata: '0',
                                                expression: `(B08_b1-B04_b1)/(${sum})`, asset_as_band: 'false' });
                const rect = areaRect(p.lon, p.lat, radius);
                const scenes = await passScenes(scene, [deg(rect.west), deg(rect.south), deg(rect.east), deg(rect.north)]);
                const ring = circlePositions(p.lon, p.lat, radius).map(c => {
                    const g = Cesium.Cartographic.fromCartesian(c);
                    return [deg(g.longitude), deg(g.latitude)];
                });
                const feature = JSON.stringify({ type: 'Feature', properties: {}, geometry: { type: 'Polygon', coordinates: [ring] } });
                // NDVI histogram in 0.01 bins from -1 to 1 per scene; pixels outside a scene are nodata
                const [mosaic, centre, ...perScene] = await Promise.all([
                    pcMosaic(scenes.map(f => f.id)),
                    fetchJson(`${PC_DATA_URL}/item/point/${deg(p.lon).toFixed(5)},${deg(p.lat).toFixed(5)}?${q}&item=${scene.id}`).catch(() => null),
                    ...scenes.map(f => fetchJson(`${PC_DATA_URL}/item/statistics?${q}&item=${f.id}&max_size=1024&histogram_bins=200&histogram_range=-1,1`, {
                        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: feature,
                    }, 40000).then(st => Object.values(st?.properties?.statistics || {})[0]).catch(() => null)),
                ]);
                const counts = new Array(200).fill(0);
                perScene.forEach(s => (s?.histogram?.[0] || []).forEach((n, i) => { counts[i] += n; }));
                const total = counts.reduce((t, n) => t + n, 0);
                if (!total) return { lines: [], empty: `The latest clear Sentinel-2 image (${scene.id}) has no data over ${p.label}` };
                // Bin i covers -1 + i/100 to -1 + (i+1)/100; near-black pixels (deep water, shadow)
                // divide by almost zero and fall outside -1 to 1, so they are left out
                const share = (from, to) => Math.round(100 * counts.slice(from, to).reduce((t, n) => t + n, 0) / total);
                const pct = (f) => {
                    let acc = 0;
                    const i = counts.findIndex(n => (acc += n) >= f * total);
                    return -1 + (i + 0.5) / 100;
                };
                const when = new Date(scene.properties.datetime);
                const sat = scene.properties.platform || 'Sentinel-2';
                const cloud = Math.max(...scenes.map(f => f.properties['eo:cloud_cover'] || 0));
                const lines = [['step', `Vegetation greenness (NDVI) within ${fmtM(radius)} of ${p.label}, from the ${sat} pass of ` +
                    `${when.toISOString().slice(0, 10)} (${ageText(when)}; ${plural(scenes.length, 'image tile')}, ` +
                    `up to ${Math.round(cloud)}% cloud each):`]];
                const c0 = centre?.values?.[0];
                if (Number.isFinite(c0) && Math.abs(c0) <= 1) lines.push(['geo', `At the centre: NDVI ${c0.toFixed(2)}`]);
                lines.push(['geo', `Median NDVI ${pct(0.5).toFixed(2)}; most of the area (2nd to 98th percentile) ` +
                    `${pct(0.02).toFixed(2)} to ${pct(0.98).toFixed(2)}`]);
                lines.push(['geo', `Green vegetation (NDVI 0.4 or more): about ${share(140, 200)}% of the area`]);
                lines.push(['geo', `Bare ground, buildings, roads or water (below 0.1): about ${share(0, 110)}%`]);
                lines.push(['step', 'NDVI runs from -1 to 1: water is below 0, bare soil and pavement near 0.1, ' +
                    'sparse plants 0.2-0.4 and dense healthy vegetation above 0.6. Clouds in the image read as low values.']);
                const tiles = new URLSearchParams(q);
                tiles.set('rescale', '-0.1,0.8');
                tiles.set('colormap_name', cmap);
                tiles.set('format', 'png');
                return {
                    imagery: new Cesium.UrlTemplateImageryProvider({
                        url: `${PC_DATA_URL}/mosaic/${mosaic}/tiles/WebMercatorQuad/{z}/{x}/{y}@1x?${tiles}`,
                        rectangle: rect, maximumLevel: 15,
                        credit: new Cesium.Credit('NDVI: ESA Copernicus Sentinel-2 via Microsoft Planetary Computer'),
                    }),
                    imageryAlpha: 0.75,
                    lines,
                    legend: { title: `NDVI (${cmap})`, colors: COLORMAPS[cmap], lo: '-0.1 bare or water', hi: '0.8 dense green' },
                    sources: ['ESA Copernicus Sentinel-2 Level-2A surface reflectance (red band B04 and near-infrared band B08, 10 m), ' +
                              'via Microsoft Planetary Computer', `${scenes.length === 1 ? 'Scene' : 'Scenes'} ${scenes.map(f => f.id).join(', ')}`],
                    empty: '',
                };
            },
        },

        humidity: {
            title: 'Humidity',
            radius: (p) => p.sizeM ? clamp(p.sizeM / 2, 5000, 100000) : 20000,
            load: (p, radius, a) => weatherLayer(p, radius, a, 'relative_humidity_2m', 'Relative humidity',
                (v) => `${Math.round(v)}%`, 5),
        },

        air_temp: {
            title: 'Air temperature',
            radius: (p) => p.sizeM ? clamp(p.sizeM / 2, 5000, 100000) : 20000,
            load: (p, radius, a) => weatherLayer(p, radius, a, 'temperature_2m', 'Air temperature (2 m above ground)',
                (v) => `${v.toFixed(1)} °C`, 1),
        },

        sea_temp: {
            title: 'Sea surface temperature',
            radius: (p) => p.sizeM ? clamp(p.sizeM / 2, 5000, 150000) : 30000,
            async load(p, radius, a) {
                const cmap = cmapOf(a, 'turbo');
                const g = await oceanGrid('sea_temp', areaRect(p.lon, p.lat, radius));
                const st = gridStats(g, p, radius);
                if (!st) return { lines: [], empty: `No sea surface temperature within ${fmtM(radius)} of ${p.label} (no open water there)` };
                const lo = st.p2, hi = Math.max(st.p98, lo + 0.5);
                const lines = [['step', `Sea surface temperature within ${fmtM(radius)} of ${p.label}, from the daily MUR analysis for ` +
                    `${String(g.time).slice(0, 10)} (a 1 km blend of several satellites and buoys):`]];
                if (st.centre.d < 2000) lines.push(['geo', `At the centre: ${fmtC(st.centre.v)}`]);
                else lines.push(['geo', `Nearest water to the centre (${fmtM(st.centre.d)} away): ${fmtC(st.centre.v)}`]);
                lines.push(['geo', `Average: ${fmtC(st.mean)}`]);
                lines.push(['geo', `Coolest ${fmtC(st.min)}, warmest ${fmtC(st.max)}`]);
                return {
                    imagery: gridImagery(g, g.res, cmap, lo, hi, 'Sea surface temperature: NASA JPL MUR via NOAA CoastWatch'),
                    imageryAlpha: 0.8, lines,
                    legend: { title: `Sea surface temperature (${cmap}), middle 96% of the area`, colors: COLORMAPS[cmap],
                              lo: `${lo.toFixed(1)} °C`, hi: `${hi.toFixed(1)} °C` },
                    sources: ['NASA JPL Multi-scale Ultra-high Resolution (MUR) SST analysis v4.1, GHRSST Level 4 (0.01°), ' +
                              `via NOAA CoastWatch ERDDAP, dataset ${g.dataset}`],
                    empty: '',
                };
            },
        },

        chlorophyll: {
            title: 'Chlorophyll',
            radius: (p) => p.sizeM ? clamp(p.sizeM / 2, 5000, 150000) : 30000,
            async load(p, radius, a) {
                const cmap = cmapOf(a, 'viridis');
                const g = await oceanGrid('chlorophyll', areaRect(p.lon, p.lat, radius));
                const st = gridStats(g, p, radius);
                if (!st) return { lines: [], empty: `No chlorophyll data within ${fmtM(radius)} of ${p.label} (no open water there)` };
                // Chlorophyll spans orders of magnitude; colour it on a log scale
                const lo = Math.log10(Math.max(st.p2, 0.01)), hi = Math.max(Math.log10(Math.max(st.p98, 0.01)), lo + 0.3);
                const mg = (v) => `${v < 1 ? v.toFixed(2) : v.toFixed(1)} mg/m³`;
                const lines = [['step', `Chlorophyll-a in the surface water within ${fmtM(radius)} of ${p.label}, for ` +
                    `${String(g.time).slice(0, 10)} (daily satellite ocean colour, cloud gaps filled statistically):`]];
                if (st.centre.d < 3000) lines.push(['geo', `At the centre: ${mg(st.centre.v)}`]);
                else lines.push(['geo', `Nearest water to the centre (${fmtM(st.centre.d)} away): ${mg(st.centre.v)}`]);
                lines.push(['geo', `Median ${mg(st.median)}; lowest ${mg(st.min)}, highest ${mg(st.max)}`]);
                lines.push(['step', 'Higher chlorophyll means more phytoplankton. Open ocean is usually below 0.3 mg/m³; ' +
                    'productive coastal upwelling water often reaches 1-10 mg/m³ and blooms more.']);
                return {
                    imagery: gridImagery(g, g.res, cmap, lo, hi, 'Chlorophyll: NOAA CoastWatch', (v) => Math.log10(Math.max(v, 0.01))),
                    imageryAlpha: 0.8, lines,
                    legend: { title: `Chlorophyll-a (${cmap}, log scale), middle 96% of the area`, colors: COLORMAPS[cmap],
                              lo: mg(10 ** lo), hi: mg(10 ** hi) },
                    sources: ['NOAA CoastWatch gap-filled (DINEOF) chlorophyll-a from NOAA S-NPP and NOAA-20 VIIRS and ' +
                              `Copernicus Sentinel-3A OLCI, science quality, 2 km, via NOAA CoastWatch ERDDAP, dataset ${g.dataset}`],
                    empty: '',
                };
            },
        },

        // Cesium World Terrain, coloured on the globe as off Earth
        elevation: { ...PLANET_LAYERS.elevation, radius: terrainRadius },
        slope: { ...PLANET_LAYERS.slope, radius: terrainRadius },
        contours: { ...PLANET_LAYERS.contours, radius: terrainRadius },

        lidar_dem: {
            title: 'Lidar terrain',
            radius: (p) => p.sizeM ? clamp(p.sizeM / 2, 300, 10000) : 2000,
            async load(p, radius, a) {
                const cmap = cmapOf(a, 'turbo');
                const t = await serverJson(PILOT_TOPO_URL, { lat: deg(p.lat).toFixed(5), lon: deg(p.lon).toFixed(5),
                                                             radius_m: String(Math.round(radius)) }, 'lidar', 'The lidar server');
                const d = t.dataset, st = t.stats;
                const fmtZ = (m) => `${Math.round(m).toLocaleString('en-US')} m`;
                const share = (f) => `${Math.round(f * 100)}%`;
                const where = t.moved_m ? `the nearest stored survey ground, ${fmtM(t.moved_m)} from ${p.label}` : p.label;
                const lines = [['step', `${d.name}: ${d.product}, collected ${d.collected} (${d.source_res}), ` +
                    `shown at ${t.res_m} m per pixel within ${fmtM(t.radius_m)} of ${where}:`]];
                if (st.centre !== null) {
                    lines.push(['geo', `At the centre: ${fmtZ(st.centre)}` +
                        (st.centre_slope !== null ? `, slope ${Math.round(st.centre_slope)}°` : '')]);
                }
                lines.push(['geo', `Heights ${fmtZ(st.min)} to ${fmtZ(st.max)}, median ${fmtZ(st.median)}; ` +
                    `local relief ${fmtZ(st.p98 - st.p2)} (2nd to 98th percentile)`]);
                if (st.slope_median !== null) {
                    lines.push(['geo', `Slope: median ${st.slope_median.toFixed(1)}°; ${share(st.steep_share)} of the ground ` +
                        'is steeper than 30° (scarps, cliffs, channel walls)']);
                }
                if (st.coverage < 0.95) lines.push(['step', `The survey covers ${share(st.coverage)} of this circle; the rest shows the base map.`]);
                if (t.others.length) lines.push(['step', `Also stored for this area: ${t.others.join('; ')}`]);
                lines.push(['step', 'Shaded relief lit from several directions and coloured by height, in metres in the survey\'s vertical datum.']);
                const area = { lon: rad(t.lon), lat: rad(t.lat), radius: t.radius_m };
                return {
                    imagery: await reliefImagery(t, cmap), imageryAlpha: 1,
                    area, ring: area, lines,
                    legend: { title: `Lidar height (${cmap}), middle 98% of the area`, colors: COLORMAPS[cmap],
                              lo: fmtZ(t.elev[0]), hi: fmtZ(t.elev[1]) },
                    sources: [`${d.name}. Distributed by OpenTopography, https://doi.org/${d.doi}`],
                    empty: '',
                };
            },
        },

        topo_datasets: {
            title: 'OpenTopography datasets',
            // Surveys cover sites, not towns: look well beyond a small place's extent
            radius: (p) => clamp((p.sizeM || 0) / 2, 15000, 50000),
            async load(p, radius) {
                const r = areaRect(p.lon, p.lat, radius);
                const query = (productFormat) => `${OT_CATALOG_URL}?` + new URLSearchParams({
                    productFormat, minx: deg(r.west).toFixed(4), miny: deg(r.south).toFixed(4),
                    maxx: deg(r.east).toFixed(4), maxy: deg(r.north).toFixed(4),
                    detail: 'true', outputFormat: 'json', include_federated: 'true',
                });
                const [pc, rs, stored] = await Promise.all([
                    fetchJson(query('PointCloud'), {}, 45000), fetchJson(query('Raster'), {}, 45000),
                    serverJson(PILOT_TOPO_URL, { list: 1 }, 'lidar', 'The lidar server').then(j => j.datasets, () => []),
                ]);
                const found = new Map();
                for (const e of [...(pc.Datasets || []), ...(rs.Datasets || [])].map(x => x.Dataset).filter(Boolean)) {
                    const geo = e.spatialCoverage?.geo?.geojson;
                    const box = geoBox(geo);
                    // The global elevation models (SRTM, Copernicus and the like) cover everywhere
                    if (!box || box[2] - box[0] > 20) continue;
                    const id = e.alternateName || e.identifier?.value || e.name;
                    if (!found.has(id)) found.set(id, { e, id, geo, formats: new Set() });
                    found.get(id).formats.add(/point/i.test(e.fileFormat || '') ? 'point cloud' : 'raster');
                }
                const list = [...found.values()].map(x => {
                    const e = x.e;
                    const dates = String(e.temporalCoverage || '').replace(' / ', ' to ');
                    const here = stored.find(s => s.id.startsWith(`${x.id}_`));
                    const link = e.url || (e.alternateName ? 'https://portal.opentopography.org/datasets'
                        : `https://portal.opentopography.org/usgsDataset?dsid=${encodeURIComponent(x.id)}`);
                    return { ...x, dates, here, link, start: dates.slice(0, 10),
                             host: e.alternateName ? 'OpenTopography' : 'USGS 3DEP (indexed by OpenTopography)' };
                }).sort((a, b) => b.start.localeCompare(a.start));
                const props = new Map(list.map(x => [x.id, x]));
                const features = list.flatMap(x => (x.geo.features || [x.geo]).filter(f => f?.geometry)
                    .map(f => ({ type: 'Feature', geometry: f.geometry, properties: { dsid: x.id } })));
                const lines = list.length ? [['step', `OpenTopography datasets within ${fmtM(radius)} of ${p.label}, newest first ` +
                    '(footprints outlined; click one for its citation link):']] : [];
                list.slice(0, 15).forEach(x => lines.push(['geo', `${x.e.name} (${x.dates || 'date unknown'}; ${[...x.formats].join(' and ')}; ` +
                    `${x.host})` + (x.here ? '. Stored on DeepGIS: ask for lidar terrain here.' : '')]));
                if (list.length > 15) lines.push(['step', `...and ${list.length - 15} more`]);
                return {
                    fc: { type: 'FeatureCollection', features },
                    style: { fill: Cesium.Color.CYAN.withAlpha(0.12), stroke: Cesium.Color.CYAN },
                    decorate(ent, q) {
                        const x = props.get(q.dsid);
                        if (!x) return;
                        ent.name = x.e.name;
                        ent.description = tableHtml([['Dataset', x.e.name], ['Collected', x.dates], ['Products', [...x.formats].join(', ')],
                            ['Host', x.host], ['On DeepGIS', x.here ? `yes, ${x.here.product}` : ''], ['Citation', x.e.citation]],
                            [['Dataset page', x.link]]);
                    },
                    lines,
                    sources: ['OpenTopography catalog API (portal.opentopography.org), including the USGS 3DEP lidar it indexes'],
                    empty: `No OpenTopography lidar or local elevation datasets within ${fmtM(radius)} of ${p.label}`,
                };
            },
        },

        // Lab drone orthophotos from the tile catalog, served by mbtiles.deepgis.org
        site_imagery: {
            title: 'Survey imagery',
            radius: (p) => clamp((p.sizeM || 0) / 2, 10000, 50000),
            async load(p, radius, a) {
                const c = await catalogProduct(p, radius, a, 'orthophoto', 'survey imagery');
                if (c.empty) return { lines: [], sources: [], empty: c.empty };
                const { site, prod, tj, b } = c;
                const maxZ = Number.isFinite(tj.maxzoom) ? tj.maxzoom : 22;
                const cm = 156543.03392 * Math.cos(rad((b[1] + b[3]) / 2)) / Math.pow(2, maxZ) * 100;
                return {
                    imagery: new Cesium.UrlTemplateImageryProvider({
                        url: `${TILES_URL}/data/${encodeURIComponent(prod.layer_id)}/{z}/{x}/{y}.${tj.format || 'png'}`,
                        minimumLevel: Number.isFinite(tj.minzoom) ? tj.minzoom : 0, maximumLevel: maxZ,
                        rectangle: Cesium.Rectangle.fromDegrees(...b),
                        credit: new Cesium.Credit(tj.attribution || 'DeepGIS'),
                    }),
                    imageryAlpha: prod.default_opacity ?? 1,
                    area: c.area, ring: c.area,
                    lines: [['step', `${c.dateNote}${site.name}: ${prod.label}, ` +
                        `${cm < 10 ? cm.toFixed(1) : Math.round(cm)} cm per pixel at full zoom, ${fmtM(c.dist)} from ${p.label}. ` +
                        'Fly in close for full detail.'], ...c.lines],
                    sources: [`DeepGIS tile catalog: ${site.name}, layer ${prod.layer_id}`],
                    empty: '',
                };
            },
        },

        // Lab vector layers (rock outlines, mapped survey features). tileserver-gl renders
        // them through a style (<layer>_styled) into image tiles, which drape like any
        // imagery and show in VR; a click asks PILOT_FEATURE_URL for the polygon there.
        site_features: {
            title: 'Survey features',
            radius: (p) => clamp((p.sizeM || 0) / 2, 10000, 50000),
            async load(p, radius, a) {
                const c = await catalogProduct(p, radius, a, 'vector', 'mapped survey features');
                if (c.empty) return { lines: [], sources: [], empty: c.empty };
                const { site, prod, tj, b } = c;
                const style = `${prod.layer_id}_styled`;
                try {
                    await fetchJson(`${TILES_URL}/styles/${encodeURIComponent(style)}.json`, {}, 15000);
                } catch (e) {
                    return { lines: [], sources: [], empty: `${site.name}: ${prod.label} has no rendered style on the tile server yet` };
                }
                const imagery = new Cesium.UrlTemplateImageryProvider({
                    url: `${TILES_URL}/styles/${encodeURIComponent(style)}/{z}/{x}/{y}.png`,
                    minimumLevel: Math.max(12, Number.isFinite(tj.minzoom) ? tj.minzoom : 0),
                    // The style re-renders the polygons above the data's own maximum zoom
                    maximumLevel: 22,
                    rectangle: Cesium.Rectangle.fromDegrees(...b),
                    credit: new Cesium.Credit(tj.attribution || 'DeepGIS'),
                });
                imagery.pickFeatures = async (x, y, level, lon, lat) => {
                    const j = await serverJson(PILOT_FEATURE_URL, { layer: prod.layer_id, lat: deg(lat).toFixed(7), lon: deg(lon).toFixed(7) },
                        'feature', 'The feature lookup');
                    const f = j.feature;
                    if (!f) return [];
                    const info = new Cesium.ImageryLayerFeatureInfo();
                    info.name = `${prod.label}${prod.when ? ` (${prod.when})` : ''}`;
                    info.position = Cesium.Cartographic.fromRadians(lon, lat,
                        getViewer().scene.globe.getHeight(new Cesium.Cartographic(lon, lat)) || 0);
                    const num = (v) => typeof v === 'number' && !Number.isInteger(v) ? Number(v.toPrecision(4)) : v;
                    info.description = tableHtml([
                        ['Site', site.name], ['Area', fmtArea(f.area_m2)],
                        ['Length', fmtLen(f.length_m)], ['Width', fmtLen(f.width_m)],
                        ...Object.entries(f.attributes || {}).map(([k, v]) => [`${k} (source)`, num(v)]),
                    ]);
                    info.data = f;
                    return [info];
                };
                const count = (tj.tilestats?.layers || []).reduce((n, l) => n + (l.count || 0), 0);
                return {
                    imagery, imageryAlpha: prod.default_opacity ?? 0.9,
                    area: c.area, ring: c.area,
                    lines: [['step', `${c.dateNote}${site.name}: ${prod.label}` +
                        (count ? `, ${count.toLocaleString()} shapes` : '') + `, ${fmtM(c.dist)} from ${p.label}. ` +
                        'Fly in close, then click a shape for its size and attributes.'],
                        ...(prod.description ? [['geo', prod.description]] : []), ...c.lines],
                    sources: [`DeepGIS tile catalog: ${site.name}, vector layer ${prod.layer_id} (rendered by style ${style})`],
                    empty: '',
                };
            },
        },
    };

    function flight(opts, id) {
        const viewer = getViewer();
        return new Promise((resolve, reject) => {
            const done = { complete: resolve, cancel: () => reject(new Cancelled()) };
            if (opts.sphere) viewer.camera.flyToBoundingSphere(opts.sphere, { ...opts.options, ...done });
            else viewer.camera.flyTo({ ...opts, ...done });
        }).then(() => check(id));
    }

    async function until(cond, id) {
        while (!cond()) {
            check(id);
            await new Promise(r => setTimeout(r, 200));
        }
        check(id);
    }

    const PILOT_DESCRIBE_URL = '/label/api/pilot/describe/';
    const PILOT_ASSESS_URL = '/label/api/pilot/assess/';
    const CAPTURE_MAX_PX = 1280;

    // One frame of the globe as a JPEG data URL. It is read in postRender, while the
    // WebGL drawing buffer still holds the frame (the viewer does not preserve it). When
    // the browser holds back animation frames (a tab out of view), a frame is rendered
    // here and read in the same task, before the buffer is cleared.
    function captureView() {
        const viewer = getViewer(), scene = viewer.scene;
        const read = () => {
            const src = scene.canvas;
            const k = Math.min(1, CAPTURE_MAX_PX / Math.max(src.width, src.height));
            const c = document.createElement('canvas');
            c.width = Math.round(src.width * k);
            c.height = Math.round(src.height * k);
            c.getContext('2d').drawImage(src, 0, 0, c.width, c.height);
            return c.toDataURL('image/jpeg', 0.85);
        };
        return new Promise((resolve, reject) => {
            const done = (fn) => {
                off();
                clearTimeout(timer);
                try {
                    fn();
                    resolve(read());
                } catch (e) {
                    reject(new Error(`could not read the view (${e.message || e})`));
                }
            };
            const timer = setTimeout(() => done(() => viewer.render()), 2500);
            const off = scene.postRender.addEventListener(() => done(() => {}));
            scene.requestRender();
        });
    }

    function haltMotion() {
        drone().stopOrbit?.();
        drone().stopVertical?.();
        getViewer()?.camera.cancelFlight();
    }

    // follow_vehicle: the camera rides on a vehicle that posts its pose to DeepGIS (the
    // OpenUAV PX4 twin today). Poses are polled and the camera eases toward the latest
    // one every frame. Heights are metres above the vehicle's local origin (its take-off
    // point) added to the terrain height there, so no geoid model is needed.
    const VEHICLES_URL = '/label/api/vehicles/live/';
    const FOLLOW_POLL_MS = 250;
    const FOLLOW_STALE_SEC = 3;
    const CHASE_RANGE_M = 40;
    let follow = null;
    const originGround = new Map();

    const POSE_EARTH_R = 6371000;
    const MOON_R = 1737400;

    function moonSession(v) {
        return typeof v.name === 'string' && v.name.indexOf('Moon session') === 0;
    }

    // The pose agent converts Gazebo metres with Earth's radius. On the Moon
    // page, scale that offset by Earth/Moon so the pin stays on the patch.
    function moonPose(v) {
        if (!moonSession(v) || !v.ref || !Number.isFinite(v.ref.lat) || !Number.isFinite(v.lat)) return v;
        const scale = POSE_EARTH_R / MOON_R;
        let lon = v.ref.lon + (v.lon - v.ref.lon) * scale;
        if (lon > 180) lon -= 360;
        if (lon < -180) lon += 360;
        return { ...v, lat: v.ref.lat + (v.lat - v.ref.lat) * scale, lon };
    }

    function vehiclesHere(list) {
        if (body === 'moon') return list.filter(moonSession).map(moonPose);
        if (isEarth) return list.filter(v => !moonSession(v));
        return [];
    }

    async function liveVehicles() {
        const resp = await fetch(VEHICLES_URL, { credentials: 'same-origin' });
        if (resp.status === 401) throw new Error('Following a vehicle is for signed-in users.');
        if (!resp.ok) throw new Error(`Vehicle list failed (HTTP ${resp.status})`);
        return vehiclesHere((await resp.json()).vehicles || []);
    }

    async function vehicleHeight(v) {
        if (v.ref && Number.isFinite(v.up_m)) {
            const key = `${v.ref.lat.toFixed(7)},${v.ref.lon.toFixed(7)}`;
            if (!originGround.has(key)) originGround.set(key, await groundHeight(rad(v.ref.lon), rad(v.ref.lat)));
            return originGround.get(key) + v.up_m;
        }
        return (await groundHeight(rad(v.lon), rad(v.lat))) + (Number.isFinite(v.up_m) ? v.up_m : 2);
    }

    // The camera view's eye: the vehicle's height plus its camera mount, but never closer
    // than CAMERA_CLEARANCE_M to the globe's terrain under it. A robot on the ground (or one
    // that drove up a slope the globe's ~30 m terrain models differently) would otherwise
    // put the eye at or under the surface, which renders black.
    const CAMERA_MOUNT_M = { rover: 0.3, boat: 1.0 };
    const CAMERA_CLEARANCE_M = 2;
    // Cameras that look ahead, for vehicles that report no gimbal pitch
    const FORWARD_CAMERA_PITCH = { rover: 0, boat: -5 };
    const groundHere = new Map();

    async function cameraHeight(v) {
        const key = `${v.lat.toFixed(5)},${v.lon.toFixed(5)}`;
        if (!groundHere.has(key)) {
            if (groundHere.size > 500) groundHere.clear();
            groundHere.set(key, await groundHeight(rad(v.lon), rad(v.lat)));
        }
        const eye = (await vehicleHeight(v)) + (CAMERA_MOUNT_M[v.platform] || 0);
        return Math.max(eye, groundHere.get(key) + CAMERA_CLEARANCE_M);
    }

    function cameraPitchDeg(v) {
        if (Number.isFinite(v.gimbal_pitch_deg)) return v.gimbal_pitch_deg;
        return FORWARD_CAMERA_PITCH[v.platform] ?? -90;
    }

    const vehicleName = (v) => v.name || v.id;

    // Picture-in-picture of the followed vehicle's latest camera frame, for vehicles
    // that post frames (/label/api/vehicles/frame/); the pose list carries the frame's seq.
    // The twins send about a frame a second; a field robot sends keyframes, one every 30 s
    // while it is parked.
    const FRAME_STALE_SEC = 10;
    const KEYFRAME_STALE_SEC = 45;
    const frameStaleSec = (kind) => (kind === 'field' ? KEYFRAME_STALE_SEC : FRAME_STALE_SEC);
    const PIP_WIDTH = 'min(40vw,440px)';
    const PIP_WIDTH_WITH_PLOT = 'min(84vw,880px)';

    // Rough display colour of light at a wavelength; ultraviolet and near infrared, which
    // have none, are drawn violet-grey and dark red
    function wavelengthColor(nm) {
        if (nm < 380) return 'rgb(120,90,160)';
        if (nm > 750) return 'rgb(130,40,40)';
        let r = 0, g = 0, b = 0;
        if (nm < 440) { r = (440 - nm) / 60; b = 1; }
        else if (nm < 490) { g = (nm - 440) / 50; b = 1; }
        else if (nm < 510) { g = 1; b = (510 - nm) / 20; }
        else if (nm < 580) { r = (nm - 510) / 70; g = 1; }
        else if (nm < 645) { r = 1; g = (645 - nm) / 65; }
        else r = 1;
        const dim = nm > 700 ? 0.45 + 0.55 * (750 - nm) / 50 : nm < 420 ? 0.45 + 0.55 * (nm - 380) / 40 : 1;
        const c = (v) => Math.round(255 * Math.pow(v * dim, 0.8));
        return `rgb(${c(r)},${c(g)},${c(b)})`;
    }

    function wrapText(g, text, maxWidth) {
        const lines = [];
        let line = '';
        for (const word of text.split(' ')) {
            const next = line ? `${line} ${word}` : word;
            if (line && g.measureText(next).width > maxWidth) { lines.push(line); line = word; }
            else line = next;
        }
        if (line) lines.push(line);
        return lines;
    }

    // Absorption lines of sunlight and air that show in any daylight spectrum, and the
    // bands the vehicle's ratios are taken from
    const SPECTRUM_LINES = [[656.3, 'H\u03b1'], [687, 'O\u2082'], [720, 'H\u2082O'], [761, 'O\u2082']];
    const SPECTRUM_BANDS = [[450, 480, 'blue'], [650, 680, 'red'], [780, 800, 'NIR']];
    const SPECTRUM_INDICES = [['nir_red', 'NIR/red ', true], ['red_edge', 'red edge \u00d7'], ['blue_red', 'blue/red '],
        ['o2a', 'O\u2082 band ']];

    // How the reading's exposure was set, for a vehicle whose spectrometer sets its own
    // (data.acquisition): what it took, what it aimed for, and whose policy that was.
    // DeepGIS advises the policy in its reply to each reading (views/acquisition.py).
    const EXPOSURE_POLICY = {
        'default': "the rover's own default",
        'deepgis:rules': 'DeepGIS, from the sun and the rover\u2019s motion',
        'deepgis:llm': 'DeepGIS, its vision model looking at this camera',
    };

    // "unsloth/Qwen3.8-27B-GGUF" -> "Qwen3.8-27B"
    function modelName(model) {
        return typeof model === 'string' ? model.split('/').pop().replace(/[-_.]?gguf$/i, '').replace(/:latest$/, '') : '';
    }

    function exposureText(product) {
        const d = product.data, acq = d.acquisition, advice = product.advice;
        const scans = Number.isFinite(acq.scans) ? Math.round(acq.scans) : 1;
        let text = 'Auto exposure';
        if (Number.isFinite(d.integration_ms)) text += ` ${scans} \u00d7 ${+d.integration_ms.toFixed(1)} ms`;
        if (Number.isFinite(acq.target)) text += `, aiming at ${Math.round(acq.target * 100)}% of full scale`;
        const band = acq.band, wlEnd = d.wl0 + d.dwl * d.counts.length;
        if (Array.isArray(band) && (band[0] > d.wl0 + 5 || band[1] < wlEnd - 5)) {
            text += ` in ${Math.round(band[0])}\u2013${Math.round(band[1])} nm`;
        }
        const model = advice && advice.source === acq.source ? modelName(advice.model) : '';
        text += `. Policy: ${acq.source === 'deepgis:llm' && model ? `DeepGIS, with ${model} looking at this camera`
            : EXPOSURE_POLICY[acq.source] || acq.source || 'unknown'}`;
        if (acq.reason) text += ` (${acq.reason.replace(/\.$/, '')})`;
        const sun = advice && advice.sun;
        if (sun && Number.isFinite(sun.sun_elevation_deg)) {
            text += `. Sun ${Math.round(sun.sun_elevation_deg)}\u00b0 high`;
            const rel = sun.sun_relative_deg;
            if (Number.isFinite(rel) && sun.sun_elevation_deg > 0) {
                text += Math.abs(rel) <= 60 ? ', ahead of the camera' : Math.abs(rel) >= 120 ? ', behind the camera'
                    : `, to the camera\u2019s ${rel > 0 ? 'right' : 'left'}`;
            }
        }
        return text + '.';
    }

    // The vehicle's "spectrum" product (/label/api/vehicles/product/) as an annotated plot:
    // counts against wavelength up to the detector's full scale, clipped spans in red, the
    // band ratios, how the exposure was set and the instrument's own notes underneath
    function drawSpectrum(canvas, product, w, h) {
        const d = product.data;
        const acq = d.acquisition && d.acquisition.auto ? d.acquisition : null;
        const dpr = window.devicePixelRatio || 1;
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
        const g = canvas.getContext('2d');
        g.setTransform(dpr, 0, 0, dpr, 0, 0);
        g.fillStyle = '#0b0e14';
        g.fillRect(0, 0, w, h);
        g.textBaseline = 'top';
        const n = d.counts.length, wlEnd = d.wl0 + d.dwl * n;

        g.font = '600 11px sans-serif';
        g.fillStyle = '#fff';
        g.fillText('Spectrometer', 8, 6);
        const titleEnd = 8 + g.measureText('Spectrometer').width;
        const about = [`${Math.round(d.wl0)}\u2013${Math.round(wlEnd)} nm`];
        if (Number.isFinite(d.integration_ms)) {
            const scans = acq && Number.isFinite(acq.scans) ? Math.round(acq.scans) : 1;
            about.push(`${scans > 1 ? `${scans} \u00d7 ` : ''}${+d.integration_ms.toFixed(1)} ms${acq ? ' auto' : ''}`);
        }
        about.push('raw counts');
        g.font = '10px sans-serif';
        g.fillStyle = '#9aa4b2';
        g.fillText(about.join(' \u00b7 '), titleEnd + 8, 7);

        // The text under the plot is laid out first: the plot takes what is left
        const lineH = 13, textW = w - 16;
        const ratios = SPECTRUM_INDICES.filter(([k]) => Number.isFinite((d.indices || {})[k])).map(([k, label, signed]) => {
            const v = Math.round(d.indices[k] * 100) / 100 + 0;  // + 0: a tiny negative is not "-0.00"
            return label + (signed && v >= 0 ? '+' : '') + v.toFixed(2);
        });
        g.font = '10.5px sans-serif';  // the font the text below is drawn in, for wrapping
        const exposure = acq ? wrapText(g, exposureText(product), textW).slice(0, 3) : [];
        const maxLines = Math.max(2, Math.floor((h * 0.5 - 20) / lineH) - exposure.length);
        let notes = [];
        for (const note of d.notes || []) {
            const wrapped = wrapText(g, note, textW - 9);
            wrapped.forEach((text, i) => notes.push({ text, first: i === 0 }));
        }
        if (notes.length > maxLines) {
            notes = notes.slice(0, maxLines);
            notes[maxLines - 1].text = notes[maxLines - 1].text.replace(/.{2}$/, '\u2026');
        }
        const textTop = h - 6 - notes.length * lineH - (ratios.length ? lineH + 3 : 0)
            - (exposure.length ? exposure.length * lineH + 3 : 0);
        const x0 = 30, x1 = w - 8, y0 = 44, y1 = Math.max(y0 + 40, textTop - 18);
        const X = (nm) => x0 + (nm - d.wl0) / (wlEnd - d.wl0) * (x1 - x0);
        const Y = (c) => y1 - Math.min(1, Math.max(0, c / d.full_scale)) * (y1 - y0);

        g.fillStyle = 'rgba(255,255,255,.07)';
        for (const [lo, hi] of SPECTRUM_BANDS) g.fillRect(X(lo), y0, X(hi) - X(lo), y1 - y0);
        const binW = (x1 - x0) / n;
        d.counts.forEach((c, i) => {
            g.fillStyle = wavelengthColor(d.wl0 + (i + 0.5) * d.dwl);
            g.fillRect(x0 + i * binW, Y(c), binW + 0.5, y1 - Y(c));
        });
        g.beginPath();
        d.counts.forEach((c, i) => (i ? g.lineTo(x0 + (i + 0.5) * binW, Y(c)) : g.moveTo(x0 + 0.5 * binW, Y(c))));
        g.strokeStyle = 'rgba(255,255,255,.85)';
        g.lineWidth = 1;
        g.stroke();
        for (const [lo, hi] of d.clipped || []) {
            g.fillStyle = 'rgba(255,60,60,.22)';
            g.fillRect(X(lo), y0, X(hi) - X(lo), y1 - y0);
            g.fillStyle = '#ff4d4d';
            g.fillRect(X(lo), y0, Math.max(1, X(hi) - X(lo)), 3);
        }

        g.font = '9px sans-serif';
        g.textAlign = 'center';
        g.setLineDash([2, 3]);
        g.strokeStyle = 'rgba(255,255,255,.5)';
        SPECTRUM_LINES.filter(([nm]) => nm > d.wl0 && nm < wlEnd).forEach(([nm, name], i) => {
            const top = y0 - (i % 2 ? 12 : 22);  // neighbours are close: names alternate between two rows
            g.beginPath();
            g.moveTo(X(nm), top + 10);
            g.lineTo(X(nm), y1);
            g.stroke();
            g.fillStyle = '#cfd6e0';
            g.fillText(name, X(nm), top);
        });
        g.setLineDash([]);
        g.fillStyle = 'rgba(255,255,255,.75)';
        g.textBaseline = 'bottom';
        for (const [lo, hi, name] of SPECTRUM_BANDS) if (lo > d.wl0 && hi < wlEnd) g.fillText(name, X((lo + hi) / 2), y1 - 2);
        const widest = (d.clipped || []).reduce((a, s) => (!a || s[1] - s[0] > a[1] - a[0] ? s : a), null);
        if (widest && X(widest[1]) - X(widest[0]) > 44) {
            g.fillStyle = '#ff8080';
            g.textBaseline = 'top';
            g.fillText('clipped', X((widest[0] + widest[1]) / 2), y0 + 8);
        }

        g.fillStyle = '#9aa4b2';
        g.textBaseline = 'top';
        for (let nm = Math.ceil(d.wl0 / 100) * 100; nm <= wlEnd; nm += 100) g.fillText(String(nm), X(nm), y1 + 3);
        g.textAlign = 'right';
        g.textBaseline = 'middle';
        g.fillText('full', x0 - 4, y0);
        g.fillText('0', x0 - 4, y1);
        g.strokeStyle = 'rgba(255,255,255,.35)';
        g.strokeRect(x0 + 0.5, y0 + 0.5, x1 - x0 - 1, y1 - y0 - 1);

        g.textAlign = 'left';
        g.textBaseline = 'top';
        let y = textTop;
        if (ratios.length) {
            g.font = '600 10.5px sans-serif';
            g.fillStyle = '#ffd166';
            g.fillText(ratios.join('  \u00b7  '), 8, y, textW);
            y += lineH + 3;
        }
        g.font = '10.5px sans-serif';
        g.fillStyle = '#7dd3fc';
        for (const text of exposure) {
            g.fillText(text, 8, y, textW);
            y += lineH;
        }
        if (exposure.length) y += 3;
        for (const { text, first } of notes) {
            g.fillStyle = '#e6e9ee';
            if (first) g.fillText('\u2022', 8, y);
            g.fillText(text, 17, y, textW - 9);
            y += lineH;
        }
    }

    // The ring on the camera frame where the spectrometer and laser point. It is the size
    // of the patch only when the vehicle knows its camera's field of view (frac_w).
    function placeMark(mark, fp) {
        const ok = fp && Number.isFinite(fp.u) && Number.isFinite(fp.v);
        mark.style.display = ok ? 'block' : 'none';
        if (!ok) return;
        mark.style.left = `${fp.u * 100}%`;
        mark.style.top = `${fp.v * 100}%`;
        mark.style.width = Number.isFinite(fp.frac_w) ? `${Math.min(fp.frac_w, 1) * 100}%` : '18px';
    }

    function showSpectrum(f, p) {
        const pip = f.pip;
        const latest = p.products && p.products.spectrum;
        if (!latest) {
            if (pip.spectrumSeq !== null) {
                pip.spectrum = pip.spectrumSeq = null;
                pip.card.style.display = pip.mark.style.display = 'none';
                pip.box.style.width = PIP_WIDTH;
            }
            return;
        }
        if (latest.seq !== pip.spectrumSeq) {
            pip.spectrumSeq = latest.seq;
            fetch(`/label/api/vehicles/${encodeURIComponent(p.id)}/product/spectrum.json?seq=${latest.seq}`,
                { credentials: 'same-origin' })
                .then(resp => (resp.ok ? resp.json() : null))
                .then(product => {
                    if (!product || f.pip !== pip) return;
                    pip.spectrum = product;
                    pip.drawn = '';
                    pip.card.style.display = 'block';
                    pip.box.style.width = PIP_WIDTH_WITH_PLOT;
                    placeMark(pip.mark, product.data.footprint);
                })
                .catch(() => {});
        }
        if (!pip.spectrum) return;
        const w = pip.card.clientWidth, h = pip.card.clientHeight;
        const key = `${pip.spectrum.seq}:${w}x${h}`;
        if (w && h && key !== pip.drawn) {
            pip.drawn = key;
            drawSpectrum(pip.plot, pip.spectrum, w, h);
        }
    }

    function showFrame(f, p) {
        if (f.pipClosed || !p.frame) return;
        if (!f.pip) {
            const box = document.createElement('div');
            box.style.cssText = `position:fixed;left:16px;bottom:70px;z-index:1000;width:${PIP_WIDTH};` +
                'background:rgba(0,0,0,.8);border:1px solid rgba(255,255,255,.3);border-radius:6px;' +
                'overflow:hidden;color:#fff;font:12px sans-serif;box-shadow:0 2px 12px rgba(0,0,0,.5)';
            const row = document.createElement('div');
            row.style.cssText = 'display:flex;align-items:stretch';
            const view = document.createElement('div');
            view.style.cssText = 'position:relative;flex:1 1 0;min-width:0;overflow:hidden';
            const img = document.createElement('img');
            img.alt = `${vehicleName(p)} camera`;
            img.style.cssText = 'display:block;width:100%;height:auto;background:#111';
            const mark = document.createElement('div');
            mark.style.cssText = 'display:none;position:absolute;aspect-ratio:1;transform:translate(-50%,-50%);' +
                'border:1.5px dashed #ffd166;border-radius:50%;box-shadow:0 0 0 1px rgba(0,0,0,.55);pointer-events:none';
            view.append(img, mark);
            const card = document.createElement('div');
            card.style.cssText = 'display:none;position:relative;flex:1 1 0;min-width:0;min-height:220px;' +
                'border-left:1px solid rgba(255,255,255,.2)';
            const plot = document.createElement('canvas');
            plot.style.cssText = 'position:absolute;left:0;top:0;width:100%;height:100%';
            card.appendChild(plot);
            row.append(view, card);
            const bar = document.createElement('div');
            bar.style.cssText = 'display:flex;align-items:center;justify-content:space-between;gap:8px;padding:3px 4px 3px 8px';
            const label = document.createElement('span');
            const close = document.createElement('button');
            close.type = 'button';
            close.textContent = '\u00d7';
            close.title = 'Hide the camera';
            close.style.cssText = 'background:none;border:0;color:#fff;font-size:16px;line-height:1;cursor:pointer;padding:0 4px';
            close.addEventListener('click', () => { hideFrame(f); f.pipClosed = true; });
            bar.append(label, close);
            box.append(row, bar);
            document.body.appendChild(box);
            f.pip = { box, img, label, mark, card, plot, seq: null, spectrum: null, spectrumSeq: null, drawn: '' };
        }
        const { img, label } = f.pip;
        if (p.frame.seq !== f.pip.seq) {
            f.pip.seq = p.frame.seq;
            img.src = `/label/api/vehicles/${encodeURIComponent(p.id)}/frame.jpg?seq=${p.frame.seq}`;
        }
        showSpectrum(f, p);
        const age = p.frame.age_sec;
        const stale = age > frameStaleSec(p.kind);
        img.style.opacity = stale ? '0.45' : '1';
        label.textContent = `${vehicleName(p)} camera · ${stale ? `last frame ${Math.round(age)} s ago` : `${age.toFixed(1)} s old`}`;
    }

    // While riding a vehicle's camera, its own latest frame is the view to describe
    async function followedFrame() {
        const f = follow;
        if (!f || f.view === 'chase' || !f.frame || f.frame.age_sec > frameStaleSec(f.kind)) return null;
        const resp = await fetch(`/label/api/vehicles/${encodeURIComponent(f.id)}/frame.jpg?seq=${f.frame.seq}`,
            { credentials: 'same-origin' });
        if (!resp.ok) return null;
        const blob = await resp.blob();
        return new Promise((resolve) => {
            const r = new FileReader();
            r.onload = () => resolve(r.result);
            r.onerror = () => resolve(null);
            r.readAsDataURL(blob);
        });
    }

    function hideFrame(f) {
        if (f.pip) f.pip.box.remove();
        f.pip = null;
    }

    function stopFollow() {
        if (!follow) return;
        const f = follow;
        follow = null;
        clearTimeout(f.timer);
        f.off();
        if (f.changed) f.changed();
        hideFrame(f);
        const viewer = getViewer();
        if (f.marker) viewer.entities.remove(f.marker);
        viewer.camera.lookAtTransform(Cesium.Matrix4.IDENTITY);
        if (f.fov != null) viewer.camera.frustum.fov = f.fov;
        viewer.scene.requestRender();
    }

    // In immersive VR (hud/xr.js) each eye sets its own camera and frustum, so a follow
    // leaves the frustum alone and is stepped once per XR frame (followStep) instead of
    // before every render; the headset rig then rides on the camera it placed.
    const inXR = () => !!window.DeepGISXR?.active?.();

    // Every live robot stays on the globe as its own pin, independent of follow / orbit /
    // goto, so changing the view does not wipe the fleet.
    const FLEET_POLL_MS = 1000;
    const FLEET_KEEP_SEC = 60;
    const FLEET_COLOR = {
        multirotor: Cesium.Color.ORANGE, multicopter: Cesium.Color.ORANGE, fixed_wing: Cesium.Color.ORANGE, vtol: Cesium.Color.ORANGE,
        rover: Cesium.Color.YELLOW, legged: Cesium.Color.LIME,
        boat: Cesium.Color.DODGERBLUE, submarine: Cesium.Color.DEEPSKYBLUE,
    };
    const fleet = new Map();
    let fleetList = [], fleetError = null;

    function fleetStyle(v) {
        const following = follow && follow.id === v.id;
        const color = following ? Cesium.Color.CYAN : (FLEET_COLOR[v.platform] || Cesium.Color.WHITE);
        return { color, pixelSize: following ? 16 : 10, outline: following ? 3 : 2 };
    }

    // A pointer that sits just outside the pin and turns with the vehicle's heading. The
    // billboard's up is aligned with local north, so rotation is the heading measured clockwise.
    const HEADING_ICON_PX = 44;
    let headingIcon = null;
    function headingImage() {
        if (headingIcon) return headingIcon;
        const c = document.createElement('canvas');
        c.width = c.height = HEADING_ICON_PX;
        const g = c.getContext('2d');
        const m = HEADING_ICON_PX / 2;
        g.beginPath();
        g.moveTo(m, 1);
        g.lineTo(m + 7, 14);
        g.lineTo(m, 11);
        g.lineTo(m - 7, 14);
        g.closePath();
        g.fillStyle = '#fff';
        g.strokeStyle = 'rgba(0,0,0,0.85)';
        g.lineWidth = 1.5;
        g.fill();
        g.stroke();
        headingIcon = c.toDataURL();
        return headingIcon;
    }

    function northAt(pos) {
        const enu = Cesium.Transforms.eastNorthUpToFixedFrame(pos, ellipsoid());
        const n = Cesium.Matrix4.getColumn(enu, 1, new Cesium.Cartesian4());
        return Cesium.Cartesian3.normalize(new Cesium.Cartesian3(n.x, n.y, n.z), new Cesium.Cartesian3());
    }

    function headingBillboard(v, pos, style, billboard) {
        const known = Number.isFinite(v.heading_deg);
        const b = billboard || {
            image: headingImage(), width: HEADING_ICON_PX, height: HEADING_ICON_PX,
            disableDepthTestDistance: Number.POSITIVE_INFINITY,
        };
        b.show = known;
        b.color = style.color;
        if (known) {
            b.alignedAxis = northAt(pos);
            b.rotation = -rad(v.heading_deg);
        }
        return b;
    }

    const headingText = (v) => Number.isFinite(v.heading_deg)
        ? ` ${Math.round(((v.heading_deg % 360) + 360) % 360)}\u00b0` : '';

    async function syncFleet() {
        const viewer = getViewer();
        if (!viewer) return;
        let list = [];
        try {
            list = await liveVehicles();
            fleetList = list;
            fleetError = null;
        } catch (e) {
            fleetError = e.message || String(e);
            return;
        }
        const seen = new Set();
        for (const v of list) {
            if (v.age_sec > FLEET_KEEP_SEC) continue;
            seen.add(v.id);
            const height = await vehicleHeight(v);
            const pos = Cesium.Cartesian3.fromDegrees(v.lon, v.lat, height, ellipsoid());
            const style = fleetStyle(v);
            let row = fleet.get(v.id);
            if (!row) {
                row = { entity: viewer.entities.add({
                    position: pos,
                    point: { pixelSize: style.pixelSize, color: style.color, outlineColor: Cesium.Color.WHITE,
                             outlineWidth: style.outline, disableDepthTestDistance: Number.POSITIVE_INFINITY },
                    billboard: headingBillboard(v, pos, style),
                    label: { text: vehicleName(v) + headingText(v), font: '13px sans-serif',
                             pixelOffset: new Cesium.Cartesian2(0, -26),
                             fillColor: Cesium.Color.WHITE, showBackground: true,
                             disableDepthTestDistance: Number.POSITIVE_INFINITY },
                }) };
                fleet.set(v.id, row);
            } else {
                row.entity.position = pos;
                row.entity.point.pixelSize = style.pixelSize;
                row.entity.point.color = style.color;
                row.entity.point.outlineWidth = style.outline;
                headingBillboard(v, pos, style, row.entity.billboard);
                row.entity.label.text = vehicleName(v) + headingText(v);
            }
        }
        for (const [id, row] of fleet) {
            if (!seen.has(id)) {
                viewer.entities.remove(row.entity);
                fleet.delete(id);
            }
        }
    }

    if (isEarth || body === 'moon') setInterval(syncFleet, FLEET_POLL_MS);

    function startFollow(v, view, out) {
        stopFollow();
        const viewer = getViewer();
        const f = { id: v.id, view, fov: inXR() ? null : viewer.camera.frustum.fov, pose: null, shown: null,
                    lost: false, chaseReady: false };
        follow = f;
        const poll = async () => {
            try {
                const p = (await liveVehicles()).find(x => x.id === f.id);
                if (follow !== f) return;
                if (p && p.age_sec < FOLLOW_STALE_SEC) {
                    f.pose = {
                        pos: Cesium.Cartesian3.fromDegrees(p.lon, p.lat,
                            await (view === 'camera' ? cameraHeight(p) : vehicleHeight(p)), ellipsoid()),
                        heading: rad(p.heading_deg || 0),
                        pitch: rad(clamp(cameraPitchDeg(p), -89.9, 45)),
                    };
                    if (view === 'camera' && Number.isFinite(p.hfov_deg) && f.fov != null) viewer.camera.frustum.fov = rad(p.hfov_deg);
                    showFrame(f, p);
                    f.frame = p.frame || null;
                    f.kind = p.kind;
                    f.name = vehicleName(p);
                    if (f.lost) out.msg('step', `${vehicleName(p)} is reporting again`);
                    f.lost = false;
                    viewer.scene.requestRender();
                } else if (!f.lost && follow === f) {
                    f.lost = true;
                    out.msg('step', `No pose from ${vehicleName(v)} for ${FOLLOW_STALE_SEC} s; holding the last view`);
                }
            } catch (e) { /* the next poll retries */ }
            if (follow === f) f.timer = setTimeout(poll, FOLLOW_POLL_MS);
        };
        let last = performance.now();
        f.changed = viewer.camera.changed.addEventListener(() => viewer.scene.requestRender());
        f.off = viewer.scene.preRender.addEventListener(() => { if (!inXR()) f.step(false); });
        f.step = (xr) => {
            if (!f.pose) return;
            const now = performance.now();
            const k = 1 - Math.exp(-Math.min(1, (now - last) / 1000) * 6);
            last = now;
            if (!f.shown) {
                f.shown = { pos: Cesium.Cartesian3.clone(f.pose.pos), heading: f.pose.heading, pitch: f.pose.pitch };
            } else {
                Cesium.Cartesian3.lerp(f.shown.pos, f.pose.pos, k, f.shown.pos);
                f.shown.heading += k * Cesium.Math.negativePiToPi(f.pose.heading - f.shown.heading);
                f.shown.pitch += k * (f.pose.pitch - f.shown.pitch);
            }
            const camera = viewer.camera;
            if (viewer.scene.mode !== Cesium.SceneMode.SCENE3D) {
                if (!Cesium.Matrix4.equals(camera.transform, Cesium.Matrix4.IDENTITY)) {
                    camera.lookAtTransform(Cesium.Matrix4.IDENTITY);
                }
                f.chaseReady = false;
                return;
            }
            if (view === 'chase' && xr) {
                // Behind and above it, along its heading
                const d = CHASE_RANGE_M, behind = Cesium.Matrix4.multiplyByPoint(
                    Cesium.Transforms.eastNorthUpToFixedFrame(f.shown.pos, ellipsoid()),
                    new Cesium.Cartesian3(-Math.sin(f.shown.heading) * d * Math.cos(rad(25)),
                                          -Math.cos(f.shown.heading) * d * Math.cos(rad(25)), d * Math.sin(rad(25))),
                    new Cesium.Cartesian3());
                if (!Cesium.Matrix4.equals(camera.transform, Cesium.Matrix4.IDENTITY)) camera.lookAtTransform(Cesium.Matrix4.IDENTITY);
                camera.setView({ destination: behind, orientation: { heading: f.shown.heading, pitch: rad(-25), roll: 0 } });
                f.chaseReady = false;
            } else if (view === 'chase') {
                // Follow the vehicle's position; leave heading/pitch/range to Cesium's
                // look-at controller so the mouse can orbit and zoom around it.
                const transform = Cesium.Transforms.eastNorthUpToFixedFrame(f.shown.pos, ellipsoid());
                if (!f.chaseReady) {
                    camera.lookAt(f.shown.pos, new Cesium.HeadingPitchRange(f.shown.heading, rad(-25), CHASE_RANGE_M));
                    f.chaseReady = true;
                } else {
                    camera.lookAtTransform(transform);
                }
            } else {
                if (!Cesium.Matrix4.equals(camera.transform, Cesium.Matrix4.IDENTITY)) {
                    camera.lookAtTransform(Cesium.Matrix4.IDENTITY);
                }
                camera.setView({ destination: f.shown.pos,
                                 orientation: { heading: f.shown.heading, pitch: f.shown.pitch, roll: 0 } });
            }
            if (Cesium.Cartesian3.distance(f.shown.pos, f.pose.pos) > 0.05) viewer.scene.requestRender();
        };
        poll();
    }

    // Cancels the running plan as well as the motion; a plan that only describes the
    // view keeps following, so "what do you see?" looks through the vehicle's camera
    function stopAll(keepFollow = false) {
        runId++;
        haltMotion();
        if (!keepFollow) stopFollow();
    }

    async function verticalTo(height, speed, id) {
        const viewer = getViewer();
        const dz = height - viewer.camera.positionCartographic.height;
        if (Math.abs(dz) < 1) return;
        const mps = speed || clamp(Math.abs(dz) / 15, 5, SCALE.climb);
        if (dz > 0) drone().climbTo(height, mps); else drone().descendTo(height, mps);
        await until(() => !drone().isVerticalActive(), id);
    }

    const runners = {
        async goto(a, id, out) {
            // No destination: change height where we are, then point the camera
            if (!a.place && !(Number.isFinite(a.lat) && Number.isFinite(a.lon))) {
                if (a.alt_m) await runners.takeoff(a, id, out);
                if (Number.isFinite(a.pitch_deg) || Number.isFinite(a.heading_deg)) await runners.look(a, id, out);
                return;
            }
            const p = await resolvePoint(a);
            check(id);
            const viewer = getViewer();
            const ground = await groundHeight(p.lon, p.lat);
            const pitchDeg = Number.isFinite(a.pitch_deg) ? a.pitch_deg : -45;
            // Frame from at least 20 deg down so the camera stays near the place;
            // a shallower requested tilt is applied after arriving.
            const framePitch = Cesium.Math.toRadians(Math.min(pitchDeg, -20));
            const heading = Number.isFinite(a.heading_deg) ? Cesium.Math.toRadians(a.heading_deg) : viewer.camera.heading;
            // alt_m is the camera height above ground
            const alt = a.alt_m || clamp((p.sizeM || 600) * 0.8, 100, SCALE.alt);
            const range = alt / Math.sin(-framePitch);
            out.msg('step', `Flying to ${p.label} (${fmtM(alt)} above ground)`);
            await flight({
                sphere: new Cesium.BoundingSphere(Cesium.Cartesian3.fromRadians(p.lon, p.lat, ground, ellipsoid()), 0),
                options: { offset: new Cesium.HeadingPitchRange(heading, framePitch, range) },
            }, id);
            if (pitchDeg > -20) await runners.look({ pitch_deg: pitchDeg }, id, out);
        },

        async orbit(a, id, out) {
            const p = await resolvePoint(a);
            check(id);
            const viewer = getViewer();
            const ground = await groundHeight(p.lon, p.lat);
            // Orbiting the centre of a data layer: size the circle to keep the area in view
            const geo = layerArea && distanceM(p.lon, p.lat, layerArea.lon, layerArea.lat) < 1000
                ? layerArea : null;
            const radius = a.radius_m || (geo ? clamp(geo.radius * 0.5, 100, SCALE.radius)
                : clamp((p.sizeM || 1000) * 0.6, 100, SCALE.radius));
            const alt = a.alt_m || (geo ? clamp(geo.radius * 0.35, 80, isEarth ? 7000 : SCALE.orbitAlt) : clamp(radius * 0.5, 80, SCALE.orbitAlt));
            const revs = a.revolutions || 1;
            const speed = a.speed_mps || clamp(2 * Math.PI * radius / 75, 5, SCALE.speed);
            const pitchDeg = Number.isFinite(a.pitch_deg) ? a.pitch_deg
                : -Cesium.Math.toDegrees(Math.atan2(alt, radius));
            const laps = a.continuous ? 'until stopped' : `${revs} lap${revs === 1 ? '' : 's'}`;

            // Start on the circle at the bearing of the current camera (shortest hop)
            const R = ellipsoid().maximumRadius;
            const cam = viewer.camera.positionCartographic;
            const east = (cam.longitude - p.lon) * Math.cos(p.lat), north = cam.latitude - p.lat;
            const theta = (Math.abs(east) + Math.abs(north) > 1e-9) ? Math.atan2(north, east) : -Math.PI / 2;
            const startLat = p.lat + radius * Math.sin(theta) / R;
            const startLon = p.lon + radius * Math.cos(theta) / (R * Math.cos(p.lat));
            // On the ground, so the orbit can keep aiming at it as its height and radius change
            const centre = Cesium.Cartesian3.fromRadians(p.lon, p.lat, ground, ellipsoid());
            const toCentre = new Cesium.EllipsoidGeodesic(
                new Cesium.Cartographic(startLon, startLat), new Cesium.Cartographic(p.lon, p.lat), ellipsoid()).startHeading;

            drone().stopOrbit?.();
            out.msg('step', `Orbiting ${p.label}: radius ${fmtM(radius)}, ${fmtM(alt)} above ground, ` +
                `${laps} ${a.clockwise ? 'clockwise' : 'counter-clockwise'} at ${Math.round(speed)} m/s`);
            await flight({
                destination: Cesium.Cartesian3.fromRadians(startLon, startLat, ground + alt, ellipsoid()),
                orientation: { heading: toCentre, pitch: Cesium.Math.toRadians(pitchDeg), roll: 0 },
            }, id);
            // The panel's inputs are left alone; the orbit takes its parameters directly
            drone().orbitAround(centre, {
                clockwise: !!a.clockwise, radius, speed, laps: a.continuous ? Infinity : revs, yaw: 0,
                pitch: Number.isFinite(a.pitch_deg) ? a.pitch_deg : undefined,
            });
            // An endless orbit is a behaviour, not a step: the plan goes on (adjust, check_view)
            if (!a.continuous) await until(() => !drone().isOrbiting(), id);
        },

        // Changes what the drone is doing instead of replacing it: the running orbit eases to
        // its new height, radius, tilt, speed or laps; hovering, it climbs or tilts in place
        async adjust(a, id, out) {
            const info = drone().orbitInfo?.();
            const scale = (abs, factor, now) => Number.isFinite(abs) ? abs : Number.isFinite(factor) ? now * factor : null;
            if (info && !follow) {
                const over = info.alt - info.centre.height;
                const opts = {}, parts = [];
                const height = scale(a.alt_m, a.alt_factor, over);
                if (height !== null) {
                    const h = clamp(height, 5, SCALE.alt);
                    opts.alt = info.centre.height + h;
                    parts.push(`${h >= over ? 'climbing' : 'descending'} to ${fmtM(h)} above the centre`);
                }
                const radius = scale(a.radius_m, a.radius_factor, info.radius);
                if (radius !== null) {
                    opts.radius = clamp(radius, 20, SCALE.radius);
                    parts.push(`radius ${fmtM(opts.radius)}`);
                }
                if (Number.isFinite(a.pitch_deg)) {
                    opts.pitch = a.pitch_deg;
                    parts.push(`camera ${Math.round(Math.abs(a.pitch_deg))}° down`);
                } else if (height !== null || radius !== null) {
                    opts.aim = true;
                }
                if (Number.isFinite(a.speed_mps)) {
                    opts.speed = clamp(a.speed_mps, 1, SCALE.speed);
                    parts.push(`${Math.round(opts.speed)} m/s`);
                }
                if (a.continuous) {
                    opts.laps = Infinity;
                    parts.push('until stopped');
                } else if (Number.isFinite(a.revolutions)) {
                    opts.laps = a.revolutions;
                    parts.push(`${a.revolutions} more lap${a.revolutions === 1 ? '' : 's'}`);
                }
                drone().retuneOrbit(opts);
                out.msg('step', `Still orbiting${parts.length ? `: ${parts.join(', ')}` : ''}`);
                const settle = Date.now() + 15000;
                await until(() => !drone().isOrbiting() || drone().orbitInfo().settled || Date.now() > settle, id);
                return;
            }
            if (follow) {
                out.msg('step', `The camera is riding on ${follow.name || follow.id}; say stop to fly it yourself`);
                return;
            }
            const cam = getViewer().camera.positionCartographic;
            const ground = await groundHeight(cam.longitude, cam.latitude);
            check(id);
            const height = scale(a.alt_m, a.alt_factor, cam.height - ground);
            if (height !== null) await runners.takeoff({ alt_m: clamp(height, 5, SCALE.alt), speed_mps: a.speed_mps }, id, out);
            if (Number.isFinite(a.pitch_deg)) await runners.look({ pitch_deg: a.pitch_deg }, id, out);
            if (height === null && !Number.isFinite(a.pitch_deg)) out.msg('step', 'Not orbiting, so there is nothing to change');
        },

        async takeoff(a, id, out) {
            const viewer = getViewer();
            const cam = viewer.camera.positionCartographic;
            const ground = await groundHeight(cam.longitude, cam.latitude);
            const agl = a.alt_m || (cam.height - ground + (isEarth ? 100 : 5000));
            out.msg('step', `${ground + agl >= cam.height ? 'Climbing' : 'Descending'} to ${fmtM(agl)} above ground`);
            await verticalTo(ground + agl, a.speed_mps, id);
        },

        async land(a, id, out) {
            const viewer = getViewer();
            const cam = viewer.camera.positionCartographic;
            const ground = await groundHeight(cam.longitude, cam.latitude);
            out.msg('step', 'Descending to the ground');
            await verticalTo(ground + 2, a.speed_mps, id);
        },

        async look(a, id, out) {
            const camera = getViewer().camera;
            camera.setView({
                destination: camera.position,
                orientation: {
                    heading: Number.isFinite(a.heading_deg) ? Cesium.Math.toRadians(a.heading_deg) : camera.heading,
                    pitch: Number.isFinite(a.pitch_deg) ? Cesium.Math.toRadians(a.pitch_deg) : camera.pitch,
                    roll: 0,
                },
            });
            out.msg('step', 'Camera pointed');
        },

        async stop(a, id, out) {
            haltMotion();
            stopFollow();
            out.msg('step', 'Stopped');
        },

        async follow_vehicle(a, id, out) {
            if (!isEarth && body !== 'moon') throw new Error(`No vehicles report positions on ${body}`);
            const list = await liveVehicles();
            check(id);
            const live = list.filter(v => v.age_sec < FOLLOW_STALE_SEC);
            if (!live.length) {
                out.msg('step', list.length
                    ? `No vehicle is reporting right now (${list.map(v => `${vehicleName(v)}: last pose ${Math.round(v.age_sec)} s ago`).join('; ')})`
                    : 'No vehicle is reporting its position to DeepGIS right now');
                return;
            }
            const wanted = (a.vehicle || '').toLowerCase();
            const named = wanted && live.find(v => v.id === wanted || vehicleName(v).toLowerCase().includes(wanted));
            if (wanted && !named) {
                out.msg('step', `No live vehicle called "${a.vehicle}". Live now: ${live.map(vehicleName).join(', ')}`);
                return;
            }
            const v = named || live[0];
            if (!named && live.length > 1) {
                out.msg('step', `Also live: ${live.slice(1).map(vehicleName).join(', ')} (name one to follow it)`);
            }
            const view = a.view === 'chase' ? 'chase' : 'camera';
            startFollow(v, view, out);
            const settle = Date.now() + 5000;
            await until(() => follow?.shown || Date.now() > settle, id);
            const where = Number.isFinite(v.up_m) ? `, ${fmtM(v.up_m)} above its take-off point` : '';
            out.msg('step', `Following ${vehicleName(v)} ${view === 'chase' ? 'from behind' : 'through its camera'}` +
                   `${where}, heading ${Math.round(((v.heading_deg || 0) + 360) % 360)}°.` +
                   `${v.frame ? ' Its camera is at the bottom left.' : ''}` +
                   `${view === 'chase' ? ' Drag to orbit, scroll to zoom.' : ''} Say "stop" to let go.`);
        },

        async wait(a, id, out) {
            const end = Date.now() + (a.seconds || 0) * 1000;
            out.msg('step', `Hovering ${Math.round(a.seconds || 0)} s`);
            await until(() => Date.now() >= end, id);
        },

        async place_model(a, id, out) {
            const api = window.DeepGISModels;
            if (!api || typeof api.placeAt !== 'function') {
                throw new Error('3D models are not available on this page');
            }
            const cat = api.resolveCatalog(a.model);
            if (!cat) throw new Error(`No 3D model named "${a.model}" in the catalog`);
            const p = await resolvePoint(a);
            check(id);
            const lon = Cesium.Math.toDegrees(p.lon), lat = Cesium.Math.toDegrees(p.lat);
            out.msg('step', `Loading ${cat.name} at ${p.label}`);
            const result = await api.placeAt(a.model, lon, lat, {
                heading: Number.isFinite(a.heading_deg) ? a.heading_deg : 0,
                name: cat.name,
                frame: !!a.frame,
            });
            invalidateGazetteer();
            check(id);
            out.msg('step', `Placed ${result.catalog.name} at ${p.label}`);
        },

        async show_layer(a, id, out) {
            const spec = layerSpecs()[a.kind];
            if (!spec) throw new Error(`No "${a.kind}" layer on ${body}`);
            // Showing a layer again with no place reloads it over the same area
            const prev = !a.place && !Number.isFinite(a.lat) ? shownLayers.get(a.kind) : null;
            const p = prev?.p || await resolvePoint(a);
            check(id);
            const viewer = getViewer();
            const radius = a.radius_m || prev?.radius || (typeof spec.radius === 'function' ? spec.radius(p) : spec.radius);
            const loading = out.msg('step', `Loading ${spec.title.toLowerCase()} for ${p.label}...` +
                (spec.slow ? ' (OpenStreetMap can take up to a minute)' : ''));
            let res;
            try {
                res = await spec.load(p, radius, a);
            } catch (e) {
                if (e instanceof Cancelled) throw e;
                // One unavailable source should not cancel the rest of the plan
                out.msg('error', `${spec.title}: ${e.message || e}`);
                return;
            } finally {
                loading.remove();
            }
            check(id);

            const ds = res.fc
                ? await Cesium.GeoJsonDataSource.load(res.fc, { clampToGround: true, ...(res.style || {}) })
                : new Cesium.CustomDataSource();
            check(id);
            ds.name = `ai-pilot-${a.kind}`;
            const now = Cesium.JulianDate.now();
            ds.entities.values.forEach(e => {
                if (e.billboard) {
                    e.billboard.heightReference = Cesium.HeightReference.CLAMP_TO_GROUND;
                    e.billboard.disableDepthTestDistance = Number.POSITIVE_INFINITY;
                }
                if (res.decorate) res.decorate(e, e.properties ? e.properties.getValue(now) : {});
            });
            (res.entities || []).forEach(e => ds.entities.add(e));
            const ring = res.ring || (!res.area && radius ? { lon: p.lon, lat: p.lat, radius } : null);
            if (ring) {
                ds.entities.add({
                    name: `${spec.title}: search radius ${fmtM(ring.radius)}`,
                    polyline: {
                        positions: circlePositions(ring.lon, ring.lat, ring.radius), clampToGround: true,
                        width: 2, material: Cesium.Color.YELLOW.withAlpha(0.8),
                    },
                });
            }
            runners.hide_layer({ kind: a.kind }, id, out, true);
            await viewer.dataSources.add(ds);
            let imagery = null;
            if (res.imagery) {
                imagery = viewer.imageryLayers.addImageryProvider(res.imagery);
                imagery.alpha = res.imageryAlpha ?? 0.6;
            }
            if (res.globe) {
                // Elevation and slope both colour the whole surface; the newer one wins
                if (res.globe.ramp) {
                    [...globeLayers].filter(([k, g]) => g.ramp && k !== a.kind)
                        .forEach(([k]) => runners.hide_layer({ kind: k }, id, out, true));
                }
                globeLayers.set(a.kind, res.globe);
                applyGlobeMaterial();
            }
            shownLayers.set(a.kind, { ds, imagery, p, radius });
            layersChanged();
            layerArea = res.area || { lon: p.lon, lat: p.lat, radius: radius || 5000 };

            if (res.lines.length) {
                res.lines.forEach(([kind, text]) => out.msg(kind, text));
                if (res.legend) out.legend?.(res.legend);
                (res.sources || []).forEach(s => out.msg('step', `Source: ${String(s).trim()}`));
            } else if (res.empty) out.msg('step', res.empty);
            if (a.frame) {
                const r = layerArea.radius;
                const ground = await groundHeight(layerArea.lon, layerArea.lat);
                await flight({
                    sphere: new Cesium.BoundingSphere(Cesium.Cartesian3.fromRadians(layerArea.lon, layerArea.lat, ground, ellipsoid()), r),
                    options: { offset: new Cesium.HeadingPitchRange(viewer.camera.heading, Cesium.Math.toRadians(-50), r * 2.6) },
                }, id);
            }
        },

        // No kind: remove every layer
        async hide_layer(a, id, out, quiet) {
            const viewer = getViewer();
            const kinds = a.kind ? [a.kind] : [...shownLayers.keys()];
            if (!quiet && (!a.kind || a.kind === 'craters')) clearCraterCheck();
            const removed = kinds.filter(k => shownLayers.has(k));
            const recolour = removed.some(k => globeLayers.has(k));
            removed.forEach(k => {
                const { ds, imagery } = shownLayers.get(k);
                viewer.dataSources.remove(ds, true);
                if (imagery) viewer.imageryLayers.remove(imagery, true);
                shownLayers.delete(k);
                globeLayers.delete(k);
            });
            if (recolour) applyGlobeMaterial();
            if (!shownLayers.size) layerArea = null;
            if (removed.length) {
                viewer.scene.requestRender();
                layersChanged();
            }
            if (quiet) return;
            const specs = layerSpecs();
            const names = removed.map(k => specs[k].title.toLowerCase());
            if (!a.kind && window.worldSamplerUI?.clearStoredSceneGraphs?.()) names.push('stored scene graphs');
            if (names.length) out.msg('step', `Removed: ${names.join(', ')}`);
            else out.msg('step', a.kind ? `No ${specs[a.kind]?.title.toLowerCase() || a.kind} layer is shown` : 'No layers are shown');
        },

        async describe_view(a, id, out) {
            const data = await lookAtView(id, out, 'Looking at the view...', { question: a.question || '' });
            check(id);
            const observations = data.observations || [];
            const read = data.instruments || [];
            if (read.length) {
                const list = read.length > 1 ? `${read.slice(0, -1).join(', ')} and ${read[read.length - 1]}` : read[0];
                out.msg('step', `Read from ${(follow && follow.name) || 'the robot'}: ${list}`);
            }
            if (data.summary) out.msg('ai', data.summary);
            observations.forEach(o => out.msg('step', `• ${o}`));
            if (!data.summary && !observations.length) out.msg('step', 'Nothing to report in this view');
            out.described?.(data);
        },

        // The vision model judges whether the view meets the user's goal; the chat
        // (hud/pilot.js out.goal) asks the planner for the next correction when it does not
        async check_view(a, id, out) {
            const data = await lookAtView(id, out, `Checking the view: ${a.goal}...`, { goal: a.goal });
            check(id);
            const seen = String(data.seen || '').trim();
            if (data.met) out.msg('ai', `Goal met: ${seen || a.goal}`);
            else out.msg('step', `Not yet: ${seen || 'the goal is not visible'}`);
            out.goal?.({ goal: a.goal, met: !!data.met, seen, suggestion: String(data.suggestion || '').trim() });
        },

        // SAM 3 through the AI panel's analysis (world-sampler-ui.js findObjects), or on the Moon
        // with detector crater_model the lab's crater Mask R-CNN. The outlines stay on the map; the
        // chat gets counts and, with stats, an area histogram per kind.
        async find_objects(a, id, out) {
            const ui = window.worldSamplerUI;
            if (!ui?.findObjects) throw new Error('Object detection is not available on this page');
            const scene = getViewer().scene;
            const settle = Date.now() + 8000;
            await until(() => scene.globe.tilesLoaded || Date.now() > settle, id);
            const craterModel = body === 'moon' && a.detector === 'crater_model';
            const name = craterModel ? 'The crater model' : 'SAM 3';
            const working = out.msg('step', `Finding ${a.objects} with ${craterModel ? 'the crater model' : 'SAM 3'} ` +
                `(about ${craterModel ? 10 : 30} s)...`);
            if (craterModel && scene.canvas.width) {
                const fp = viewFootprint();
                const width = fp && distanceM(...[...fp[3], ...fp[2]].map(rad));
                if (width && width < CRATER_MODEL_MIN_VIEW_M) {
                    out.msg('step', `The crater model sees 5 km and larger craters best in a view about ` +
                        `${fmtM(CRATER_MODEL_BEST_VIEW_M)} across; this one is ${fmtM(width)}. Zoom out for a fair check.`);
                }
            }
            let kinds;
            try {
                kinds = await ui.findObjects(a.objects, craterModel ? { model_id: CRATER_MODEL_ID } : {});
            } finally {
                working.remove();
            }
            check(id);
            const asked = a.objects.split(',').map(s => s.trim()).filter(Boolean);
            const missing = asked.filter(p => !kinds.some(k => k.label === p));
            if (!kinds.length) {
                out.msg('step', `${name} found no ${a.objects} in view`);
                out.noted?.(`${name} found no ${a.objects} in view.`);
                return;
            }
            out.msg('ai', `${name} found ${kinds.map(k => `${k.hist.n} ${k.label}`).join(', ')}`
                + `${missing.length ? `; no ${missing.join(' or ')}` : ''}`);
            const fmt = ui.constructor.formatArea;
            const lines = kinds.map(({ label, hist: { n, stats: s } }) =>
                `${label}: ${n}, median ${fmt(s.median)}, middle 80% ${fmt(s.p10)} to ${fmt(s.p90)}, `
                + `largest ${fmt(s.max)}, total ${fmt(s.total)}`);
            if (a.stats) {
                kinds.forEach(({ label, hist }, i) => {
                    if (out.histogram) out.histogram(hist, label, lines[i]);
                    else out.msg('step', lines[i]);
                });
                out.msg('step', `Areas are ground footprints of the ${craterModel ? 'crater model' : 'SAM 3'} masks; ` +
                    'neighbours that touch can merge into one');
            }
            out.noted?.(`${name} results in view (ground areas): ${lines.join('; ')}.`);
            if (body === 'moon' && kinds.some(k => /crater/.test(k.label))) {
                await checkCraters(ui, id, out, craterModel ? { model: CRATER_MODEL_ID, name: 'the crater model' } : {});
            }
        },

        // Scene graphs stored for the view (scene_store): footprints and the world model on the
        // map, and the captures in the chat, newest first; clicking one draws that scene graph.
        async show_scene_graphs(a, id, out) {
            const ui = window.worldSamplerUI;
            if (!ui?.storedSceneGraphs) throw new Error('Stored scene graphs are not available on this page');
            const bbox = ui.worldViewBbox();
            if (!bbox) throw new Error('Point the camera at the ground to look up stored scene graphs');
            const data = await ui.storedSceneGraphs(bbox);
            check(id);
            const when = (iso, time = true) => new Date(iso).toLocaleString([], { month: 'short', day: 'numeric',
                year: 'numeric', ...(time ? { hour: 'numeric', minute: '2-digit' } : {}) });
            if (!data.n_captures) {
                out.msg('step', 'No scene graphs are stored for this view yet. Build one from the AI panel (Scene graph) to start the world model here.');
                out.noted?.('No scene graphs are stored for this view.');
                return;
            }
            const span = data.first === data.last ? `on ${when(data.first, false)}`
                : `from ${when(data.first, false)} to ${when(data.last, false)}`;
            out.msg('ai', `${data.n_captures} stored scene graph${data.n_captures === 1 ? '' : 's'} here ${span}; `
                + 'outlines on the map, newest brightest. Click one to open it.');
            const describe = (c) => {
                const top = Object.entries(c.categories).slice(0, 3).map(([k, n]) => `${n} ${k.replace(/_/g, ' ')}`).join(', ');
                return `${when(c.captured_at)}: ${c.n_detections} objects${top ? ` (${top})` : ''}, ${c.sources.join(' + ')}`;
            };
            const open = async (c) => {
                const working = out.msg('step', `Opening the ${when(c.captured_at)} scene graph...`);
                try {
                    const r = await ui.showStoredSceneGraph(c.session_id);
                    out.msg('step', `Showing ${r.n} objects and ${r.nLinks} links from ${when(c.captured_at)}`
                        + `${r.hidden ? `; ${r.hidden} whole-view regions left out` : ''}`);
                } catch (err) {
                    out.msg('error', `Could not open that scene graph: ${err.message || err}`);
                } finally {
                    working.remove();
                }
            };
            data.captures.slice(0, 8).forEach((c) => {
                const el = out.msg('step', describe(c));
                if (!el) return;
                el.style.cursor = 'pointer';
                el.style.textDecoration = 'underline dotted';
                el.title = 'Show this scene graph on the map';
                el.tabIndex = 0;
                el.setAttribute('role', 'button');
                el.addEventListener('click', () => open(c));
                el.addEventListener('keydown', (e) => { if (e.key === 'Enter') open(c); });
            });
            if (data.n_captures > 8) out.msg('step', `${data.n_captures - 8} older ones are outlined on the map too`
                + `${data.n_captures > data.captures.length ? ` (the newest ${data.captures.length} are drawn)` : ''}`);
            const world = await ui.showWorldModelFromPilot();
            check(id);
            if (world) out.msg('step', `World model: ${world}`);
            out.noted?.(`Stored scene graphs in view: ${data.n_captures} ${span}. Newest: `
                + `${data.captures.slice(0, 3).map(describe).join('; ')}. World model: ${world}`);
        },

        // How sure the world model is here: the unknown entities and what each most likely is
        async world_uncertain(a, id, out) {
            const ui = worldUI();
            const s = await worldGet('summary', { bbox: worldBbox(ui) });
            check(id);
            if (!s.n) {
                out.msg('step', 'The world model holds nothing here yet. Build a scene graph to start it.');
                out.noted?.('The world model holds nothing in view.');
                return;
            }
            const sure = s.n - s.confidence_bins[0].n;
            out.msg('ai', `${s.n_unknown} of ${s.n} objects here are unknown: no category reaches `
                + `${pct(s.low_confidence)}. ${s.confidence_bins.slice(2).reduce((t, b) => t + b.n, 0)} are over 50% sure.`);
            const guesses = s.unknown_best_guess.slice(0, 6)
                .map(g => `${g.n} ${nameOf(g.category)} (${pct(g.mean_p)} on average)`);
            if (guesses.length) out.msg('step', `Best guesses for the unknown ones: ${guesses.join(', ')}`);
            const bins = s.confidence_bins.map(b => `${pct(b.lo)} to ${pct(b.hi)}: ${b.n}`).join(', ');
            out.msg('step', `How sure of their category: ${bins}`);
            const world = await ui.showWorldModelFromPilot();
            check(id);
            out.noted?.(`World model in view: ${s.n} objects, ${s.n_unknown} unknown, ${sure} at least `
                + `${pct(s.low_confidence)} sure. Unknown best guesses: ${guesses.join(', ') || 'none'}. `
                + `Confidence bins: ${bins}. Shown: ${world}`);
        },

        // Only world-model entities at least this sure of their category (0 shows all again)
        async world_confidence(a, id, out) {
            const ui = worldUI();
            const min = Number.isFinite(a.min_confidence) ? a.min_confidence : 0.5;
            const status = await ui.setWorldMinScore(min);
            check(id);
            out.msg('step', min > 0 ? `Showing world-model objects at least ${pct(min)} sure. ${status}`
                : `Showing every world-model object. ${status}`);
            out.noted?.(`World model filter: at least ${pct(min)} sure. ${status}`);
        },

        // How sharp each stored capture in view was: ground sample distance, the smallest
        // object a miss counts for, and how well the camera position is known
        async capture_quality(a, id, out) {
            const ui = worldUI();
            const bbox = ui.worldViewBbox();
            if (!bbox) throw new Error('Point the camera at the ground to look up stored captures');
            const data = await ui.storedSceneGraphs(bbox);
            check(id);
            if (!data.n_captures) {
                out.msg('step', 'No scene graphs are stored for this view yet.');
                out.noted?.('No scene graphs are stored for this view.');
                return;
            }
            const when = iso => new Date(iso).toLocaleString([], { month: 'short', day: 'numeric', year: 'numeric',
                hour: 'numeric', minute: '2-digit' });
            const cm = g => `${(g * 100).toFixed(g < 0.1 ? 1 : 0)} cm/pixel`;
            const m2 = v => `${v < 10 ? v.toFixed(1) : Math.round(v)} m²`;
            const describe = c => `${when(c.captured_at)}: `
                + (c.gsd_m ? `${cm(c.gsd_m)}, objects from ${m2(c.min_object_m2)} resolvable` : 'resolution unknown')
                + (c.pose ? `, camera within ±${c.pose.sigma_h_m} m (${c.pose.source.replace(/_/g, ' ')})` : '');
            const gsds = data.captures.map(c => c.gsd_m).filter(Number.isFinite);
            out.msg('ai', gsds.length
                ? `${data.n_captures} stored capture${data.n_captures === 1 ? '' : 's'} here, from ${cm(Math.min(...gsds))} `
                    + `to ${cm(Math.max(...gsds))}; outlines on the map.`
                : `${data.n_captures} stored captures here; none recorded its resolution.`);
            const lines = data.captures.slice(0, 10).map(describe);
            lines.forEach(t => out.msg('step', t));
            out.msg('step', 'A capture only counts against an object it missed when the object is at least its resolvable size.');
            out.noted?.(`Capture quality in view (newest first): ${lines.join('; ')}.`);
        },

        // What changed in the world model in view: first seen in the window (green), and
        // missed in it by captures that could resolve them, now believed gone (red)
        async world_changes(a, id, out) {
            const ui = worldUI();
            const params = { bbox: worldBbox(ui), since: a.since };
            if (a.until) params.until = a.until;
            const d = await worldGet('changes', params);
            check(id);
            ui.showWorldChanges(d.appeared.entities, d.gone.entities);
            const day = iso => new Date(iso).toLocaleDateString([], { timeZone: 'UTC', month: 'short', day: 'numeric',
                year: 'numeric' });
            const span = `since ${day(d.since)}${a.until ? `, before ${day(d.until)}` : ''}`;
            const kinds = b => Object.entries(b.by_category).slice(0, 6).map(([k, n]) => `${n} ${nameOf(k)}`).join(', ');
            const capped = b => (b.n > b.entities.length ? ` (the first ${b.entities.length} drawn and counted)` : '');
            if (!d.appeared.n && !d.gone.n) {
                out.msg('ai', `No changes in the world model here ${span} (${d.n_captures} captures in that time).`);
                out.noted?.(`World model changes ${span}: none; ${d.n_captures} captures.`);
                return;
            }
            out.msg('ai', `${span[0].toUpperCase()}${span.slice(1)}: ${d.appeared.n} objects first seen (green) and ${d.gone.n} now believed gone (red), `
                + `from ${d.n_captures} capture${d.n_captures === 1 ? '' : 's'} in that time.`);
            if (d.appeared.n) out.msg('step', `New: ${kinds(d.appeared)}${capped(d.appeared)}`);
            if (d.gone.n) out.msg('step', `Gone: ${kinds(d.gone)}${capped(d.gone)}. Gone means captures sharp enough `
                + 'to see them did not, so the model now doubts they are still there.');
            out.noted?.(`World model changes ${span}: ${d.appeared.n} new (${kinds(d.appeared) || 'none'}), `
                + `${d.gone.n} gone (${kinds(d.gone) || 'none'}); ${d.n_captures} captures.`);
        },

        // One trait (area, confidence, p_exists) of the objects around the point in view: a SAM 3
        // scene graph of the spot (one from the last 30 days, else a top-down 2D capture from
        // 1,700 ft), each category's statistics and histogram with the lab model's assessment,
        // and scene_store's Gaussian-process map of the trait, faded where the data say little.
        async trait_map(a, id, out) {
            const ui = worldUI();
            const centre = ui.viewCentre();
            if (!centre) throw new Error('Point the camera at the ground to map what is there');
            const [lon, lat] = centre;
            const trait = a.trait || 'area';
            const what = a.category ? nameOf(a.category) : 'objects';
            const traitName = { area: 'sizes', confidence: 'detection confidence', p_exists: 'chance of still being there' }[trait];
            const fmt = trait === 'area' ? ui.constructor.formatArea : v => Number(v).toFixed(2);
            const d = 0.0002;
            const stored = await worldGet('captures', { bbox: [lon - d, lat - d, lon + d, lat + d].map(v => v.toFixed(6)).join(','),
                taxonomy: 'urban_v1', limit: '20' });
            check(id);
            const covers = (ring) => {
                let inside = false;
                for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
                    const [xi, yi] = ring[i], [xj, yj] = ring[j];
                    if ((yi > lat) !== (yj > lat) && lon < (xj - xi) * (lat - yi) / (yj - yi) + xi) inside = !inside;
                }
                return inside;
            };
            const since = Date.now() - 30 * 86400e3;
            const recent = stored.captures.find(c => (c.sources || []).includes('sam3') && Date.parse(c.captured_at) >= since
                && Array.isArray(c.footprint) && covers(c.footprint));
            let footprint;
            if (recent) {
                footprint = recent.footprint;
                out.msg('step', `Using the SAM 3 scene graph of this spot from ${new Date(recent.captured_at).toLocaleString([],
                    { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })}`
                    + `${recent.camera_alt_m ? ` (${Math.round(recent.camera_alt_m * 3.28084).toLocaleString()} ft)` : ''}`);
            } else {
                const scene = getViewer().scene;
                const settle = Date.now() + 8000;
                await until(() => scene.globe.tilesLoaded || Date.now() > settle, id);
                const working = out.msg('step', 'No SAM 3 scene graph of this spot from the last 30 days: building one from a '
                    + 'top-down 2D view at 1,700 ft (about 30 s)...');
                const label = working.textContent;
                let built;
                try {
                    built = await ui.buildSceneGraph({ kernels: ['sam3'], prompts: ui.constructor.SCENE_GRAPH_PROMPTS,
                        height: 518.16, onStatus: (m) => { working.textContent = `${label} ${m}`; } });
                } finally {
                    working.remove();
                }
                check(id);
                if (built.degraded.length) throw new Error('SAM 3 is not available right now, so no scene graph could be built');
                if (!built.worldUpdated) throw new Error('The scene graph was built but the world model did not take it');
                out.msg('step', `Scene graph built: ${built.nNodes} objects (${built.summary})`);
                footprint = built.corners;
            }
            // The capture's box, at most 300 m each way from the point in view
            const dy = 300 / 111320, dx = dy / Math.cos(lat * Math.PI / 180);
            const lons = footprint.map(p => p[0]), lats = footprint.map(p => p[1]);
            const bbox = [Math.max(Math.min(...lons), lon - dx), Math.max(Math.min(...lats), lat - dy),
                Math.min(Math.max(...lons), lon + dx), Math.min(Math.max(...lats), lat + dy)];
            const fitting = out.msg('step', `Measuring every category and fitting a Gaussian process to ${what} ${traitName} on the GPU...`);
            let r;
            try {
                r = await worldGet('trait_map', { bbox: bbox.map(v => v.toFixed(6)).join(','), trait,
                    ...(a.category ? { category: a.category } : {}) });
            } finally {
                fitting.remove();
            }
            check(id);
            const cats = r.categories.filter(c => c.stats.n);
            if (!cats.length) {
                out.msg('ai', 'The world model holds no objects here yet.');
                out.noted?.('trait_map: the world model holds no objects here.');
                return;
            }
            const total = cats.reduce((n, c) => n + c.stats.n, 0);
            out.msg('ai', `${trait === 'area' ? 'Sizes' : traitName[0].toUpperCase() + traitName.slice(1)} of the ${total} objects `
                + 'the world model holds in the scene graph\'s area, by category:');
            const lines = cats.map(({ category, stats: s }) => `${nameOf(category)}: ${s.n}, mean ${fmt(s.mean)}, sd ${fmt(s.sd)}`
                + `${s.cv != null ? ` (cv ${s.cv.toFixed(2)})` : ''}, median ${fmt(s.median)}, middle 80% ${fmt(s.p10)} to ${fmt(s.p90)}`
                + (s.log10_sd != null ? `; geometric mean ${fmt(s.geo_mean)}, typical spread ×${(10 ** s.log10_sd).toFixed(2)}` : ''));
            cats.forEach((c, i) => {
                if (!out.histogram || c.stats.n < 3) {
                    out.msg('step', lines[i]);
                    return;
                }
                const chart = out.histogram(c.hist, nameOf(c.category), lines[i]);
                const s = c.stats, moments = document.createElement('div');
                moments.style.color = '#cbd5e1';
                moments.textContent = `Mean ${fmt(s.mean)}, sd ${fmt(s.sd)}${s.cv != null ? ` (cv ${s.cv.toFixed(2)})` : ''}`
                    + (s.log10_sd != null ? `; geometric mean ${fmt(s.geo_mean)}, typical spread ×${(10 ** s.log10_sd).toFixed(2)}` : '');
                chart?.appendChild(moments);
            });
            const g = r.gp;
            let mapLine = `No map: ${r.gp_skipped}.`;
            if (g) {
                const [lo, hi] = g.map_range;
                ui.showTraitMap(r.grid, { lo, hi, log: r.log, name: `${what} ${traitName}` });
                out.legend?.({ title: `Predicted ${trait === 'area' ? 'median size' : traitName} of ${what}`,
                    colors: ui.constructor.TRAIT_MAP_COLORS, lo: fmt(lo), hi: fmt(hi) });
                mapLine = `Gaussian process on ${g.n} ${what} (${g.device}, ${(g.fit_ms / 1000).toFixed(1)} s): `
                    + `${trait === 'area' ? 'sizes' : 'values'} stay alike over about ${Math.round(g.lengthscale_m)} m, and `
                    + `${pct(g.noise_share)} of the variation is from one object to the next rather than across space. `
                    + 'Colour is the prediction; it fades where the data say little.';
            }
            out.msg('step', mapLine);
            const assessing = out.msg('step', 'Asking the lab model to assess the means and spreads...');
            try {
                const resp = await fetch(PILOT_ASSESS_URL, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                    body: JSON.stringify({ trait, category: a.category || '', categories: cats.map(c => ({ category: c.category, stats: c.stats })),
                        gp: g }),
                });
                const data = await resp.json().catch(() => ({}));
                check(id);
                if (resp.ok && data.assessment) out.msg('ai', data.assessment);
                else out.msg('step', `No assessment: ${data.error || `HTTP ${resp.status}`}`);
            } finally {
                assessing.remove();
            }
            out.noted?.(`trait_map of ${what} ${traitName} around the point in view: ${lines.join('; ')}. ${mapLine}`);
        },

        // Superusers: take the selected world entity out of the world model after the user
        // confirms here; it is kept, and undo (or the Undo button) restores it
        async retire_entity(a, id, out) {
            const ui = worldUI();
            if (a.undo) {
                const last = retiredEntities.pop();
                if (!last) {
                    out.msg('step', 'Nothing was removed from the world model on this page to bring back.');
                    return;
                }
                await worldPost('restore', { entity_ids: last.ids });
                await ui.refreshWorldModel();
                out.msg('step', `Restored the ${last.label} to the world model`);
                out.noted?.(`Restored world entity ${last.label}.`);
                return;
            }
            const e = ui.selectedWorldEntity;
            if (!e) {
                out.msg('step', 'Click an object of the world model on the map first, then ask again.');
                out.noted?.('No world-model object was selected, so nothing was removed.');
                return;
            }
            const fmt = ui.constructor.formatArea;
            const label = `${nameOf(e.category)} #${e.id}${Number.isFinite(e.area_m2) && fmt ? `, ${fmt(e.area_m2)}` : ''}`;
            const card = out.msg('ai', `Remove the ${label} from the world model? It is kept and can be restored.`);
            out.noted?.(`Asked the user to confirm removing world entity ${label}.`);
            if (!card) return;
            const row = document.createElement('div');
            row.className = 'pilot-robot-buttons';
            const button = (text, cls) => {
                const b = document.createElement('button');
                b.type = 'button';
                b.className = cls;
                b.textContent = text;
                row.appendChild(b);
                return b;
            };
            const ok = button('Remove', 'send');
            const cancel = button('Cancel', 'cancel');
            card.appendChild(row);
            cancel.addEventListener('click', () => { row.remove(); out.msg('step', 'Nothing removed'); });
            ok.addEventListener('click', async () => {
                ok.disabled = cancel.disabled = true;
                try {
                    const r = await worldPost('retire', { entity_ids: [e.id], reason: 'removed from the AI pilot' });
                    row.remove();
                    const item = { ids: [e.id], label };
                    retiredEntities.push(item);
                    ui.selectWorldEntity(null);
                    await ui.refreshWorldModel();
                    const done = out.msg('step', `Removed the ${label}`
                        + `${r.n_neighbours ? `; re-inferred ${r.n_neighbours} neighbours` : ''}.`);
                    if (!done) return;
                    const undoRow = document.createElement('div');
                    undoRow.className = 'pilot-robot-buttons';
                    const undo = document.createElement('button');
                    undo.type = 'button';
                    undo.className = 'cancel';
                    undo.textContent = 'Undo';
                    undoRow.appendChild(undo);
                    done.appendChild(undoRow);
                    undo.addEventListener('click', async () => {
                        undo.disabled = true;
                        try {
                            await worldPost('restore', { entity_ids: item.ids });
                            const i = retiredEntities.indexOf(item);
                            if (i >= 0) retiredEntities.splice(i, 1);
                            undoRow.remove();
                            await ui.refreshWorldModel();
                            out.msg('step', `Restored the ${label}`);
                        } catch (err) {
                            undo.disabled = false;
                            out.msg('error', `Could not restore it: ${err.message || err}`);
                        }
                    });
                } catch (err) {
                    ok.disabled = cancel.disabled = false;
                    out.msg('error', `Could not remove it: ${err.message || err}`);
                }
            });
        },
    };

    // ---- World model (scene_store) helpers for the world_* actions ----
    const retiredEntities = [];
    const pct = x => `${Math.round(x * 100)}%`;
    const nameOf = c => String(c).replace(/_/g, ' ');

    function worldUI() {
        const ui = window.worldSamplerUI;
        if (!ui?.setWorldMinScore) throw new Error('The world model is not available on this page');
        return ui;
    }

    // The view as a bbox the world-model API takes (at most about 5 km across)
    function worldBbox(ui) {
        const bbox = ui.worldViewBbox();
        if (!bbox) throw new Error('Point the camera at the ground to look at the world model');
        if ((bbox[2] - bbox[0]) * (bbox[3] - bbox[1]) > 0.05 * 0.05) {
            throw new Error('Zoom in: the world model answers for views up to about 5 km across');
        }
        return bbox.map(v => v.toFixed(6)).join(',');
    }

    async function worldGet(path, params) {
        const resp = await fetch(`/webclient/sampler/world/${path}?${new URLSearchParams(params)}`);
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.status !== 'success') throw new Error(data.message || `HTTP ${resp.status}`);
        return data;
    }

    async function worldPost(path, payload) {
        const resp = await fetch(`/webclient/sampler/world/${path}`, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
            body: JSON.stringify(payload),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.status !== 'success') throw new Error(data.message || `HTTP ${resp.status}`);
        return data;
    }

    // One frame (the followed vehicle's own camera, else the globe) sent to the vision model
    // once the tiles have loaded; extra is { question } or { goal }
    async function lookAtView(id, out, label, extra) {
        const scene = getViewer().scene;
        const settle = Date.now() + 8000;
        await until(() => scene.globe.tilesLoaded || Date.now() > settle, id);
        const working = out.msg('step', label);
        try {
            const onboard = await followedFrame().catch(() => null);
            const image = onboard || await captureView();
            const source = onboard ? 'vehicle_camera' : 'globe';
            // the server adds what it holds for that vehicle: a field robot's instrument readings
            const vehicle = onboard && follow ? follow.id : undefined;
            const resp = await fetch(PILOT_DESCRIBE_URL, {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                body: JSON.stringify({ image, body, source, vehicle, view: await currentView(), ...extra }),
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) throw new Error(data.error || `View analysis failed (HTTP ${resp.status})`);
            return data;
        } finally {
            working.remove();
        }
    }

    // Heading and tilt only exist in 3D; the page opens in 2D. The switch is instant:
    // Cesium's animated 2D -> 3D morph ends at a fixed whole-globe camera, the instant
    // one keeps the place in view.
    async function ensure3D(id, out) {
        const scene = getViewer().scene;
        if (scene.mode === Cesium.SceneMode.SCENE3D) return;
        out.msg('step', 'Switching to 3D view');
        const morphed = new Promise(r => {
            const off = scene.morphComplete.addEventListener(() => { off(); r(); });
            setTimeout(r, 4000);
        });
        const btn3D = document.getElementById('view3D');
        if (btn3D) btn3D.click(); else scene.morphTo3D(0);
        await morphed;
        check(id);
    }

    const samePlace = (x, y) => (x.place && x.place === y.place) ||
        (Number.isFinite(x.lat) && x.lat === y.lat && x.lon === y.lon);

    // Plans of only these leave the camera alone or retune what it is doing (adjust), so
    // they run alongside an orbit, a flight or a follow instead of replacing it
    const WORLD_TYPES = ['show_scene_graphs', 'world_uncertain', 'world_confidence', 'capture_quality', 'world_changes',
        'retire_entity'];
    const PASSIVE_TYPES = new Set(['show_layer', 'hide_layer', 'describe_view', 'adjust', 'check_view', 'find_objects',
        ...WORLD_TYPES]);
    let plansRunning = 0;
    const droneMoving = () => plansRunning > 0 || !!follow ||
        !!drone().isOrbiting?.() || !!drone().isVerticalActive?.();

    async function runPlan(actions, out) {
        // An orbit flies to its own start point; a goto to the same place first is a detour
        actions = actions.filter((a, i) => {
            if (a.type !== 'goto') return true;
            const next = actions.slice(i + 1).find(b => b.type !== 'show_layer' && b.type !== 'place_model');
            return !(next && next.type === 'orbit' && samePlace(a, next));
        });
        const passive = actions.every(a => PASSIVE_TYPES.has(a.type));
        const keepMoving = passive && droneMoving();
        // Any other plan replaces whatever is flying now; a passive one shares the running
        // plan's id, so Stop still cancels both
        if (!passive) stopAll();
        const id = runId;
        plansRunning++;
        try {
            // Describing the view as it is needs no 3D switch
            if (actions.some(a => !['stop', 'describe_view', 'hide_layer', 'find_objects', 'trait_map', ...WORLD_TYPES].includes(a.type))) await ensure3D(id, out);
            for (const [i, a] of actions.entries()) {
                check(id);
                // Frame the area unless a later step moves the camera anyway or the drone is
                // busy flying; off Earth a layer for the area in view (sized from the camera) stays put
                const laterFlight = actions.slice(i + 1).some(b => b.type === 'goto' || b.type === 'orbit');
                if (a.type === 'show_layer') {
                    a.frame = a.frame !== false && !keepMoving && !laterFlight &&
                        (isEarth || !!a.place || Number.isFinite(a.lat));
                }
                if (a.type === 'place_model') {
                    a.frame = a.frame !== false && !keepMoving && !laterFlight;
                }
                await runners[a.type](a, id, out);
            }
            if (actions.some(a => a.type !== 'stop') && !follow && !keepMoving && !drone().isOrbiting?.()) out.msg('step', 'Done');
        } catch (e) {
            if (e instanceof Cancelled) return;
            out.msg('error', e.message || String(e));
        } finally {
            plansRunning--;
        }
    }

    // These widgets take the camera; leave the fleet pins, drop the chase lock.
    document.querySelectorAll('button').forEach(btn => {
        const t = btn.textContent.trim().toLowerCase();
        if (t === 'home' || t === 'fly forward' || t === 'orbit') {
            btn.addEventListener('click', () => { if (follow) stopFollow(); });
        }
    });

    window.DeepGISActions = {
        body,
        isEarth,
        run: (actions, out) => runPlan(actions, out || quietSink),
        stop: () => stopAll(),
        layers: () => Object.entries(layerSpecs()).map(([kind, spec]) => ({
            kind, title: spec.title, radius: typeof spec.radius === 'number' ? spec.radius : null })),
        shown: () => [...shownLayers.keys()],
        on: (type, fn) => events.addEventListener(type, (e) => fn(e.detail)),
        following: () => (follow ? { id: follow.id, view: follow.view } : null),
        followStep: () => follow?.step(true),
        // The live fleet as last polled (every FLEET_POLL_MS on Earth), and why it failed
        vehicles: () => ({ list: fleetList.slice(), error: fleetError }),
        currentView,
        captureView,
        csrfToken,
        logSink,
    };
})();

"""
AI pilot chat for the DeepGIS viewers: Earth (/label/3d/search/), the Moon and
the planets.

The browser posts a natural-language request ("orbit around Tempe Town Lake")
plus the body and the current camera view; this view asks the DREAMS Lab robot LLM (one
`ask_robot_llm` turn on the read-only dreams_mcp, constrained to PILOT_SCHEMA)
for a short reply and a list of camera-drone actions. The actions are
validated and clamped here and executed client-side by the page's existing
takeoff / land / orbit controls, or as data layers (show_layer) fetched from
public sources in the browser (off Earth: drawn from the body's terrain or
elevation map; the sea layers come through pilot_ocean below, the lidar
terrain through pilot_topo); place names are geocoded in the browser, off Earth from the
IAU planetary gazetteer. describe_view sends one frame of the canvas to pilot_describe,
which asks the same model what it sees (dreams_mcp's describe_image). find_objects runs SAM 3
on the view in the browser, through the AI panel's analysis, and lists counts and area
histograms in the chat. show_scene_graphs lists the scene graphs stored for the view
(scene_store's world/captures) and turns on the world model. follow_vehicle
(Earth only) rides the camera on a live vehicle's pose from views/vehicles.py.

For superusers only, the model may also propose robot_command: a command for one of
the lab's robots that take commands (the digital twins). The chat shows it as a card;
nothing is sent until the user confirms it there, which posts it to
pilot_robot_command, which calls the command-enabled dreams_mcp
(DEEPGIS_PILOT_CONTROL_MCP_*). The mission supervisor still checks every command
(geofence, altitude band, battery, failsafes). No other path here touches a vehicle.
"""

import base64
import json
import math
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from urllib.parse import quote

import numpy as np
import requests
from osgeo import gdal, osr
from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from . import robots

ACTION_TYPES = ("goto", "orbit", "adjust", "takeoff", "land", "look", "stop", "wait",
                "show_layer", "hide_layer", "place_model", "describe_view", "check_view", "follow_vehicle",
                "find_objects", "show_scene_graphs", "world_uncertain", "world_confidence", "capture_quality",
                "world_changes", "trait_map")
# The two models the lab's GPU server keeps loaded, one per GPU (Gemma 4 is the bridges' default)
PILOT_MODELS = ("unsloth/gemma-4-26B-A4B-it-GGUF", "qwen3.8:27b")
# Vehicles report positions on Earth only, and the scene-graph store holds Earth captures only
WORLD_TYPES = ("show_scene_graphs", "world_uncertain", "world_confidence", "capture_quality", "world_changes",
               "trait_map")
EARTH_ONLY_TYPES = ("show_layer", "hide_layer", "follow_vehicle", *WORLD_TYPES)
# world_changes: a day, month or year
WORLD_DATE = re.compile(r"\d{4}(?:-\d{2}(?:-\d{2})?)?")
# trait_map: the urban_v1 categories (world_sampler_api.urban_taxonomy) and the traits scene_store.traits maps
TRAIT_MAP_CATEGORIES = ("building", "house", "solar_panel", "road", "vehicle", "pavement", "parking_lot", "tree",
                        "vegetation_other", "bare_ground", "water", "pool", "debris", "unknown")
TRAIT_MAP_ALIASES = {"home": "house", "car": "vehicle", "truck": "vehicle", "swimming_pool": "pool",
                     "solar": "solar_panel", "parking": "parking_lot", "vegetation": "vegetation_other",
                     "grass": "vegetation_other", "lawn": "vegetation_other", "street": "road"}
TRAIT_MAP_TRAITS = ("area", "confidence", "p_exists")
DEFAULT_MIN_CONFIDENCE = 0.5
FOLLOW_VIEWS = ("camera", "chase")
VEHICLE_NAME = re.compile(r"[a-z0-9_.-]{1,40}")
VEHICLE_SPOKEN = re.compile(r"[A-Za-z0-9_. '\u2019-]{1,60}")  # "Jane.Doe", "alice's sim"; not "rm -rf /"
# Data layers the page knows how to fetch, draw and cite (LAYERS in hud/actions.js)
LAYER_KINDS = ("geology", "faults", "flood", "fires", "river", "landcover",
               "soils", "wildlife", "trails", "springs", "mines", "surface_temp", "ndvi",
               "humidity", "air_temp", "sea_temp", "chlorophyll", "elevation", "slope", "contours",
               "lidar_dem", "topo_datasets", "site_imagery", "site_features")
# Colour maps a raster layer can be drawn in (COLORMAPS in hud/actions.js)
COLORMAPS = ("jet", "turbo", "viridis", "inferno", "plasma", "coolwarm", "rdylgn")
# The model now and then writes coordinates as a place: "lat 37.41, lon -118.52"
COORD_PLACE = re.compile(r"\s*(?:lat(?:itude)?\s*)?(-?\d{1,2}(?:\.\d+)?)\s*,?\s*(?:lon(?:gitude)?\s*)?(-?\d{1,3}(?:\.\d+)?)\s*",
                         re.IGNORECASE)
MAX_ACTIONS = 8
MAX_HISTORY = 8
MAX_MESSAGE_CHARS = 600
# Now and then the model describes a flight or layer in reply but returns no actions;
# such a reply gets one more try
PROMISE_RE = re.compile(r"\b(show|showing|fly|flying|orbit|orbiting|pull|pulling|bring|bringing|head|heading|"
                        r"zoom|zooming|display|displaying|draw|drawing|load|loading|switch|switching|climb|climbing|"
                        r"land|landing|descend|descending|take off|taking off|"
                        r"take a look|describe|describing|analy[sz]e|analy[sz]ing|"
                        r"find|finding|detect|detecting|segment|segmenting|count|counting|measure|measuring|"
                        r"follow|following|sync|syncing|ride along|riding along)\b", re.IGNORECASE)

# Display names; keys match planet-bodies.js and web/geo/nomenclature/<body>.json
BODIES = {
    "earth": "Earth", "moon": "the Moon", "mars": "Mars", "mercury": "Mercury",
    "venus": "Venus", "io": "Io", "europa": "Europa", "ganymede": "Ganymede",
    "callisto": "Callisto", "titan": "Titan", "pluto": "Pluto", "charon": "Charon",
}

# (min, max) per numeric field; out-of-range values are clamped, not rejected.
LIMITS = {
    "alt_m": (5.0, 20000.0),
    "radius_m": (20.0, 20000.0),
    "revolutions": (0.25, 20.0),
    "speed_mps": (1.0, 300.0),
    "pitch_deg": (-90.0, 0.0),
    "heading_deg": (-360.0, 360.0),
    "seconds": (0.0, 120.0),
    "distance_km": (1.0, 500.0),
    "alt_factor": (0.2, 5.0),
    "radius_factor": (0.2, 5.0),
    "min_confidence": (0.0, 0.95),
}
MAX_GOAL_CHARS = 160
# Weather and sea layers cover bays and regions, wider than any orbit
LAYER_LIMITS = {**LIMITS, "radius_m": (20.0, 200000.0)}
# Off Earth the camera flies at orbiter scale
PLANET_LIMITS = {**LIMITS, "alt_m": (5.0, 500000.0), "radius_m": (20.0, 500000.0),
                 "speed_mps": (1.0, 6000.0)}

PILOT_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "actions": {
            "type": "array",
            "maxItems": MAX_ACTIONS,
            "items": {
                "type": "object",
                # Constrained decoding writes keys in this order; with kind before place
                # the model reliably fills in the place for a layer
                "properties": {
                    "type": {"enum": list(ACTION_TYPES)},
                    "model": {"type": "string"},
                    "kind": {"enum": list(LAYER_KINDS)},
                    "place": {"type": "string"},
                    "colormap": {"enum": list(COLORMAPS)},
                    "date": {"type": "string"},
                    "lat": {"type": "number"},
                    "lon": {"type": "number"},
                    "radius_m": {"type": "number"},
                    "radius_factor": {"type": "number"},
                    "distance_km": {"type": "number"},
                    "alt_m": {"type": "number"},
                    "alt_factor": {"type": "number"},
                    "revolutions": {"type": "number"},
                    "continuous": {"type": "boolean"},
                    "speed_mps": {"type": "number"},
                    "clockwise": {"type": "boolean"},
                    "pitch_deg": {"type": "number"},
                    "heading_deg": {"type": "number"},
                    "seconds": {"type": "number"},
                    "goal": {"type": "string"},
                    "objects": {"type": "string"},
                    "stats": {"type": "boolean"},
                    "min_confidence": {"type": "number"},
                    "since": {"type": "string"},
                    "until": {"type": "string"},
                    "category": {"enum": list(TRAIT_MAP_CATEGORIES)},
                    "trait": {"enum": list(TRAIT_MAP_TRAITS)},
                    "vehicle": {"type": "string"},
                    "view": {"enum": list(FOLLOW_VIEWS)},
                },
                "required": ["type"],
            },
        },
    },
    "required": ["reply", "actions"],
}
# Actions go back to the model as history, so they keep the schema's key order: an
# example with place before kind leads the model to skip kind, which drops the layer
FIELD_ORDER = tuple(PILOT_SCHEMA["properties"]["actions"]["items"]["properties"])
LAYER_FIELDS = ("type", "kind", "place", "colormap", "date", "lat", "lon", "radius_m", "distance_km")
# Survey date for site_imagery and site_features: a year or a year and month
SURVEY_DATE = re.compile(r"\d{4}(?:-\d{2})?")
FOLLOW_FIELDS = ("type", "vehicle", "view")
# adjust changes the running orbit (or the hover) in absolute or relative terms
ADJUST_FIELDS = ("type", "radius_m", "radius_factor", "alt_m", "alt_factor", "revolutions", "continuous",
                 "speed_mps", "pitch_deg")
# Fields only adjust, orbit (continuous), check_view (goal), find_objects and the world-model actions carry
TASK_FIELDS = ("radius_factor", "alt_factor", "continuous", "goal", "objects", "stats", "min_confidence",
               "since", "until", "category", "trait")
MOTION_FIELDS = tuple(k for k in FIELD_ORDER if k not in TASK_FIELDS)
# find_objects: SAM 3 text prompts, as plain nouns ("building, house")
OBJECT_PROMPT = re.compile(r"[a-z][a-z0-9 '-]{0,39}")
MAX_OBJECTS = 8

# Superusers' robot commands: dreams_mcp tools on the command-enabled server
ROBOT_COMMANDS = ("instruct", "return_home", "land")
ROBOT_FIELDS = ("type", "vehicle", "command", "instruction")
MAX_INSTRUCTION_CHARS = 300


VEHICLE_CLASSES = ("kestrel",)


def _control_schema():
    props = dict(PILOT_SCHEMA["properties"]["actions"]["items"]["properties"])
    props["type"] = {"enum": [*ACTION_TYPES, "robot_command", "create_twin", "retire_entity"]}
    props["undo"] = {"type": "boolean"}
    keys = list(props)
    at = keys.index("vehicle") + 1
    ordered = {k: props[k] for k in keys[:at]}
    ordered["command"] = {"enum": list(ROBOT_COMMANDS)}
    ordered["instruction"] = {"type": "string"}
    ordered["vehicle_class"] = {"enum": list(VEHICLE_CLASSES)}
    ordered["count"] = {"type": "number"}
    ordered["width_m"] = {"type": "number"}
    ordered["length_m"] = {"type": "number"}
    ordered.update({k: props[k] for k in keys[at:]})
    items = {**PILOT_SCHEMA["properties"]["actions"]["items"], "properties": ordered}
    actions = {**PILOT_SCHEMA["properties"]["actions"], "items": items}
    return {**PILOT_SCHEMA, "properties": {**PILOT_SCHEMA["properties"], "actions": actions}}


CONTROL_SCHEMA = _control_schema()
# Layers drawn as colour maps; a colour map named in the message applies to them
RASTER_KINDS = ("surface_temp", "ndvi", "humidity", "air_temp", "sea_temp", "chlorophyll", "elevation", "lidar_dem")
COLORMAP_WORDS = {**{c: c for c in COLORMAPS}, "rainbow": "jet", "red-yellow-green": "rdylgn"}
PLANET_ACTION_TYPES = tuple(t for t in ACTION_TYPES if t not in EARTH_ONLY_TYPES)
PLANET_LAYER_ACTION_TYPES = tuple(t for t in ACTION_TYPES if t not in ("follow_vehicle", *WORLD_TYPES))
# Layers drawn from each body's terrain or elevation map (PLANET_LAYERS in hud/actions.js)
PLANET_LAYER_KINDS = {
    "moon": ("elevation", "slope", "contours", "craters"),
    "mars": ("elevation",),
    "pluto": ("elevation",),
}
PLANET_LAYER_DOCS = {
    "elevation": "elevation (topography, height) as a colour heat map stretched over the area, with the measured height range",
    "slope": "terrain slope (steepness) as a colour map",
    "contours": "elevation contour lines",
    "craters": "catalogued impact craters drawn as rim circles, with their diameters and the IAU names of named ones, "
               "from the LOLA catalogue (20 km and larger, whole Moon) and the LROC catalogue (5 to 20 km, within "
               "60 degrees of the equator). Also for \"crater rims\", \"crater catalogue\", \"how many craters\" or "
               "\"craters larger than N km\" requests; the viewer reads a size the user names by itself",
}
# "craters larger than 10 km", "10 km and bigger": the smallest crater size the user asks for
CRATER_MIN_KM = re.compile(
    r"\b(?:larger|bigger|wider|greater|more|over|above|at least)(?:\s+than)?\s+(\d+(?:\.\d+)?)\s*(?:km|kilomet\w*)\b"
    r"|\b(\d+(?:\.\d+)?)\s*(?:km|kilomet\w*)\s+(?:and|or)\s+(?:larger|bigger|wider|more|above|up)\b"
    r"|(?:>=?|\u2265)\s*(\d+(?:\.\d+)?)\s*(?:km|kilomet\w*)", re.IGNORECASE)
# "with the crater model", "use Mask R-CNN": on the Moon find_objects runs the lab's crater detector, not SAM 3
CRATER_MODEL = re.compile(r"\b(?:crater (?:detection )?model|crater detector|mask ?r-?cnn|lroc nac model)\b", re.IGNORECASE)

# Layers fetched through this server's relays (pilot_ocean, pilot_topo), which need a sign-in
SIGNIN_LAYER_KINDS = ("sea_temp", "chlorophyll", "lidar_dem")
# How the Layers panel and the VR layers wing group the kinds; the rest go under "Other"
LAYER_GROUPS = (
    ("Hazards", ("faults", "flood", "fires")),
    ("Ground", ("geology", "landcover", "soils")),
    ("Terrain", ("elevation", "slope", "contours", "craters", "lidar_dem", "topo_datasets")),
    ("Water", ("river", "sea_temp", "chlorophyll")),
    ("Remote sensing", ("surface_temp", "ndvi", "site_imagery", "site_features")),
    ("Weather now", ("humidity", "air_temp")),
    ("Life and places", ("wildlife", "trails", "springs", "mines")),
)


def layer_catalog(body):
    """What the HUD's Layers panel (hud/layers-panel.js) and the VR layers wing
    (hud/xr-cockpit.js) offer on a body: the kinds the pilot may show there, grouped,
    those drawn in a colour map, and the radius range it accepts."""
    if body == "earth":
        kinds, colormaps, limits = LAYER_KINDS, COLORMAPS, LAYER_LIMITS
    else:
        kinds, colormaps, limits = PLANET_LAYER_KINDS.get(body, ()), (), PLANET_LIMITS
    grouped = {k for _, ks in LAYER_GROUPS for k in ks}
    groups = [[title, [k for k in ks if k in kinds]] for title, ks in LAYER_GROUPS]
    groups.append(["Other", [k for k in kinds if k not in grouped]])
    return {
        "kinds": list(kinds),
        "groups": [g for g in groups if g[1]],
        "colormaps": list(colormaps),
        "colormap_kinds": [k for k in RASTER_KINDS if k in kinds] if colormaps else [],
        "signin_kinds": [k for k in SIGNIN_LAYER_KINDS if k in kinds],
        "radius_m": list(limits["radius_m"]),
    }


def _planet_schema(kinds):
    item = dict(PILOT_SCHEMA["properties"]["actions"]["items"])
    props = {k: v for k, v in item["properties"].items()
             if k not in ("distance_km", "colormap", "date", "vehicle", "view", "min_confidence", "since", "until")}
    if kinds:
        props["type"] = {"enum": list(PLANET_LAYER_ACTION_TYPES)}
        props["kind"] = {"enum": list(kinds)}
    else:
        props.pop("kind")
        props["type"] = {"enum": list(PLANET_ACTION_TYPES)}
    item["properties"] = props
    return {**PILOT_SCHEMA, "properties": {
        "reply": {"type": "string"},
        "actions": {**PILOT_SCHEMA["properties"]["actions"], "items": item},
    }}


PLANET_SCHEMA = _planet_schema(())
PLANET_LAYER_SCHEMAS = {body: _planet_schema(kinds) for body, kinds in PLANET_LAYER_KINDS.items()}

SYSTEM_PROMPT = """You are the AI pilot of a virtual camera drone flying over a 3D globe (Cesium) in the DeepGIS viewer. Turn the user's request into a short friendly reply and a list of actions, executed in order.

Actions (all heights are metres ABOVE GROUND):
- goto: fly to a place and hover. Fields: place (a geocodable name) or lat+lon; alt_m (default: frame the place); pitch_deg (camera tilt, -90 straight down, 0 horizon; default -45); heading_deg (0 = north).
- orbit: circle a point with the camera aimed at it. Fields: place or lat+lon (omit both to orbit what the user is looking at now); radius_m (omit to fit the place's size); revolutions (default 1); continuous (true: keep circling until told to stop, for "keep orbiting", "circle until I say stop"); alt_m; speed_mps (ground speed); clockwise (default false); pitch_deg (omit to aim at the centre).
- adjust: change what the drone is doing without starting over: the running orbit carries on with the change (hovering, it climbs or tilts in place). Fields: alt_m (new height above the orbit centre) or alt_factor (relative: 1.5 for "a notch higher" or "a bit higher", 2 for "much higher", 0.7 for "a bit lower"); radius_m or radius_factor (1.5 wider, 0.7 closer); pitch_deg (only when the user names a tilt; left out, the camera keeps aiming at the centre, looking down more steeply as it climbs); speed_mps; revolutions (laps from now); continuous (true: keep orbiting until told to stop).
- takeoff: climb straight up to alt_m above ground (default 100 above the current height).
- land: descend straight down to the ground.
- look: point the camera. Fields: pitch_deg and/or heading_deg.
- stop: stop all motion immediately.
- wait: hover for seconds.
- show_layer: draw a data layer around a place and list what it contains, with sources, in the chat. Fields: kind; place (always set it to the place the user names, e.g. "Bishop, California") or lat+lon; omit both only when the user means where they are looking ("here", "this field", "in view"); radius_m (omit for the kind's default). kind is one of:
  - geology: geologic map units and rock types (default 5 km; worldwide, most detailed in the US)
  - faults: active (Quaternary) faults and earthquake fault lines (15 km; US)
  - flood: FEMA flood zones, flood risk, floodplains (3 km; US)
  - fires: past wildfire perimeters and burn history (20 km; US)
  - river: trace a river or stream downstream from the place and show live streamflow at USGS gauges; use distance_km (default 50) instead of radius_m (US)
  - landcover: land cover / land use mix such as urban, forest, cropland, water (5 km; contiguous US)
  - soils: soil types under a field or site (300 m; US). "This field" or "here" means the point in view: omit place and lat/lon.
  - wildlife: animal and plant observations, species lists (2 km; worldwide, iNaturalist)
  - trails: hiking and walking trails (3 km; worldwide, OpenStreetMap)
  - springs: springs and hot springs (5 km; worldwide, OpenStreetMap)
  - mines: mines, mine shafts, adits and quarries (5 km; worldwide, OpenStreetMap)
  - surface_temp: land surface temperature (how hot the ground is, not the air) as a colour map with the measured range, from the latest clear Landsat thermal image (default: the whole place; worldwide over land, a new image about every 8 days, taken mid-morning). Also for "heat map" of heat or temperature (a heat map of object sizes is trait_map), "hot spots", "urban heat island" or "thermal" requests.
  - ndvi: vegetation greenness (NDVI) as a colour map, with the share of green vegetation and of bare or built ground, from the latest clear Sentinel-2 image (10 m; worldwide over land, a new image every few days). Also for "vegetation", "greenness", "plant health", "how green" or "tree cover" requests.
  - humidity: current relative humidity of the air as a colour map, with dew point, air temperature and wind at the centre (default: the whole place; worldwide, from weather models).
  - air_temp: current air temperature as a colour map, with humidity and wind at the centre (worldwide, from weather models). Use it for "air temperature", "how hot is it", "weather" or "temperature right now"; use surface_temp for the ground, roofs or pavement.
  - sea_temp: sea surface temperature (water temperature of the ocean, a bay, sea or large lake) as a colour map with the measured range, from the latest daily satellite analysis (1 km; worldwide over water). Any temperature request for a body of water is sea_temp.
  - chlorophyll: chlorophyll-a in the surface water (phytoplankton, algae, ocean colour, productivity) as a colour map, from satellites (2 km; worldwide over water, about two weeks behind).
  - elevation: terrain height (topography, relief) as a colour map over the ground with the measured height range, from Cesium World Terrain (default: the whole place; worldwide, about 30 m detail, finer in places). Also for "how high" or "height map" requests.
  - slope: terrain steepness as a colour map, from Cesium World Terrain (worldwide).
  - contours: elevation contour lines, from Cesium World Terrain (worldwide).
  - lidar_dem: high-resolution lidar or drone terrain (down to 0.5 m) as shaded relief coloured by height, with height and slope figures, from OpenTopography surveys stored on DeepGIS (default 2 km; so far only around Bishop, California: the Volcanic Tablelands fault scarps, the White Mountains fault zone and the Bishop Tuff). Use it for "lidar", "high resolution terrain", "hillshade", "shaded relief", "bare earth", "DEM" or "fault scarp" requests; use elevation for terrain anywhere else.
  - topo_datasets: which lidar, drone and elevation datasets OpenTopography has around a place, with their footprints, dates and links (default 15 km; mostly the US). Also for "what lidar is there" or "OpenTopography data" requests.
  - site_imagery: the lab's own drone orthophotos (down to 1.5 cm per pixel) draped on the globe, from the DeepGIS tile catalog (default 10 km; so far the "Bishop rock surface site" near the Volcanic Tablelands, California; the "Bishop scarp site", the April 2019 survey of the ground the Locutus digital twin (kestrel, badger) flies over, about 0.8 km north of the rock site; and the "Phoenix wildfire site", surveyed 2020-08, 2020-10, 2020-11, 2020-12 and 2021-02). Use it for "rock tiles", "rock imagery", "drone imagery", "orthophoto", "orthomosaic", "survey imagery" or "before/after the fire" requests; use the site's name as the place. Set date (YYYY-MM, or YYYY) only when the user names a survey month or year; without it the newest survey is shown.
  - site_features: shapes mapped from those same lab surveys, drawn over the ground, with each shape's size and attributes shown when clicked (Bishop rock surface site: 222,657 rock outlines shaded by size; Phoenix wildfire site: features traced from the 2020-08, 2020-10, 2020-12 and 2021-02 surveys). Use it for "rock outlines", "rock polygons", "rock sizes", "segmented rocks", "vector features", "mapped features" or "vector layer" requests at those sites; use the site's name as the place, and set date as for site_imagery.
  For surface_temp, ndvi, humidity, air_temp, sea_temp, chlorophyll, elevation and lidar_dem, set colormap only if the user names a colour map: jet, turbo, viridis, inferno, plasma, coolwarm or rdylgn ("rainbow" means jet, "red-yellow-green" means rdylgn). These kinds default to the whole place; set radius_m only when the user gives a distance.
- hide_layer: remove a layer. Fields: kind (omit to remove every layer).
- place_model: stand a 3D model from the catalog on the globe. Fields: model (a name from the "3D models you can place" line, e.g. "Lunar base" or "moonbase"); place or lat+lon for where it should stand. Put place_model before a goto or orbit of the same place. Do not invent a model that is not listed.
- check_view: check the camera image against a goal for the view. Fields: goal (what should be visible, in a few words, e.g. "the crater floor is visible"). Put it last. If the goal is not met, the viewer sends a "Goal check" message with what it saw.
- describe_view: look at the camera image and list what is visible in it, in the chat. No fields. Use it whenever the user asks what is in view or asks to look at, describe, analyse or list what the camera sees ("what do you see?", "describe the scene", "do a visual analysis of the view"). Put it last, after any goto, orbit, look or show_layer that sets up the view. While a robot is followed through its camera, it analyses that robot's own camera frame together with its instrument readings (spectrometer, laser range) when the Robots line says it has them, so it is also the action for "analyse the scene", "what is the spectrometer seeing" or "what is the rover looking at".
- find_objects: run the SAM 3 detector on the camera image: it outlines every object of the kinds named on the map and counts them in the chat. Fields: objects (the kinds to find, comma-separated plain nouns, e.g. "building, house"); stats (true when the user asks for sizes, areas, a histogram or statistics: adds an area histogram and size figures for each kind). Use it for "find", "detect", "segment", "outline", "count" or "SAM 3" requests about objects in view; use describe_view for open questions such as "what do you see?". Put it last, after any goto, orbit or look that sets up the view.
- show_scene_graphs: show the scene graphs stored for the area in view: outlines where each past scene graph was captured, the world model (objects remembered across them) on the map, and a list of the captures in the chat, newest first, which the user can open one by one. No fields. Use it for "stored", "saved", "past", "previous" or "existing" scene graphs, the world model or the factor graph of a site. It uses the view as it is: add a goto only when the user names another place. Never list captures, dates or object counts in reply; the viewer lists them.
- world_uncertain: report how sure the world model is about the area in view: how many objects are unknown (too uncertain to name) and what each is most likely to be, and how confidence is spread. It shows the world model too. No fields. Use it for "what's uncertain here?", "how confident is the map?", "what don't you know here?".
- world_confidence: show only world-model objects at least this confident. Fields: min_confidence (0 to 0.95; default 0.5; "very confident" 0.8; 0 shows everything again, for "show all objects"). Use it for "show only confident objects", "hide the unsure ones".
- capture_quality: list the stored captures in view with how sharp each was: ground sample distance (cm per pixel), the smallest object it could resolve, and how well its camera position is known. No fields. Use it for "how sharp were the captures here?", "how good is the imagery behind the world model?", "what resolution were these scene graphs?".
- world_changes: show what changed in the world model in view over a time window: objects first seen in it (green) and objects that later captures missed and that are now believed gone (red). Fields: since (YYYY, YYYY-MM or YYYY-MM-DD; "since April" is the latest April on or before the Today line); until (same format, optional, default now). Use it for "what changed here since ...?", "what's new since ...?", "what disappeared ...?".
- trait_map: map one measured trait of the objects around the point in view as a heat map with its uncertainty. The viewer reuses a SAM 3 scene graph of the spot from the last 30 days or captures one looking straight down from 1,700 ft, lists every category's statistics and histogram in the chat with an assessment of their means and spreads, and draws a Gaussian-process map of the trait for one category, coloured by the predicted value and fading where the data say little. Fields: category (the objects to map: house, building, pool, tree, vehicle, solar_panel, parking_lot, road, ...; "homes" is house, "cars" is vehicle; omit for all objects); trait (area for sizes, how big, footprints, the default; confidence for how sure the detector was; p_exists for how likely the objects still exist). Use it for "show me house sizes around me as a heat map", "map building sizes here", "where are the bigger pools?", "spatial pattern of house sizes". "Around me" and "here" mean the point in view. Put it last, after any goto that sets up the view.
- follow_vehicle: lock the camera to a live robot that reports its position to DeepGIS, and keep following until stop. Fields: vehicle (the robot's id from the Robots line: its callsign, e.g. "badger" for "the rover"; students' OpenUAV sims are "openuav-<username>"; leave it out only if the user names no robot); view: "camera" to see through the vehicle's own gimbal camera (the default, also for "sync", "what the sim/drone camera sees", "ride along") or "chase" to follow it from behind and above ("chase", "follow behind", "show me the drone").

Rules:
- Write place names so a geocoder finds them: include the city and state or country, e.g. "Tempe Town Lake, Tempe, Arizona". Use lat/lon only when the user gives coordinates.
- Only fill fields the user asked for or that clearly follow from the request; the viewer picks sensible defaults for the rest.
- An orbit flies to its own start point, so do not add a goto before it unless the user asks to go somewhere first.
- To climb or descend where the drone is, use takeoff (alt_m) or land, not goto; to only turn or tilt the camera, use look.
- Use one show_layer per kind asked for ("trails, springs and mines" is three). Convert distances to radius_m in metres ("within 20 km" is 20000); distance_km is only for river.
- Put show_layer before any orbit or goto of the same place; leave the orbit's radius_m out so the viewer sizes it to the area.
- Put place_model before a goto or orbit of the same place. model must be a name from the "3D models you can place" line.
- While the drone is orbiting or following (Current view says so), a request only to show or hide layers or to look at the view returns only show_layer, hide_layer or describe_view, with no orbit, goto or stop: the drone keeps flying. Leave place out when the user means the area being orbited.
- While the drone is orbiting, a request to go higher or lower, wider or closer, faster or slower, to tilt the camera, or to keep orbiting is adjust, never orbit, takeoff, look or stop, so the orbit carries on with the change. "Keep orbiting" alone is adjust with continuous true.
- "Reload" or "refresh" a layer is show_layer of that kind again, with place left out while orbiting.
- When the user wants the view to show something ("so that the crater floor is visible", "make sure the whole lake is in frame", "until you can see the summit"), end the actions with check_view with that goal.
- A message starting "Goal check" comes from the viewer, not the user: that goal is not met yet. Return the adjust (while orbiting), look, takeoff or goto that should bring the view closer to it, from what the camera shows, the suggested change and the telemetry, then check_view with the same goal. While orbiting, change alt_factor and radius_factor and leave pitch_deg out so the camera stays aimed at the centre. To see into a crater, valley, pit or canyon, climb (alt_factor 1.5 to 2) and, if the camera is close to or inside it (the view shows only nearby ground or walls), widen the orbit too (radius_factor 1.5 to 2); never tilt up to see something below. Change more than last time if the same change did not work. If the goal cannot be met from here, say why in reply and return no actions.
- Never name, list, count or describe what a layer contains in reply (no faults, zones, fires, flows, species, soils, trails, temperatures, humidity, vegetation, chlorophyll, heights, slopes or datasets); the viewer lists them from its sourced data.
- The request starts with the drone's telemetry ("Current view") and, for questions about the surroundings, the places OpenStreetMap names around the point in view. Answer where-and-which questions from them in reply with no actions ("what dam are we looking at?", "where are we?", "what lake is that?", "how high are we?", "which way are we facing?"): name the best match nearest the point in view, say it is from the map and the drone's position, and give height, heading or distance from the telemetry when asked. Never name a place that is not listed; if none fits, say so and use describe_view.
- A question about what is visible or what the scene looks like is a describe_view request. Never describe the view yourself in reply; say you will take a look.
- Never state counts or sizes of objects in reply before find_objects or trait_map has measured them; the viewer lists them. A later question about them may be answered from the SAM 3 results earlier in the conversation.
- A request to follow, sync with, ride along with or chase the simulation, the twin, the sim drone or a robot is a follow_vehicle request; its reply only says which robot you will follow.
- The Robots line lists the robots DeepGIS knows: id, name, platform, airframe and site, whether it is live, and its distance and direction from the point in view. Answer which robots exist, are live or are nearby, where one is, how far it is or what kind it is in reply from that line, nearest first, with no actions unless the user also asks to follow one. Use the robots' names in reply. Never invent a robot, a position or a distance that is not listed; if none is listed, say no robot is reporting.
- The Models line, when present, lists the 3D models placed on the globe with their distance and direction from the point in view. Answer whether one is nearby, where it is or what it is called from that line with no actions unless the user also asks to fly there or orbit it; use the listed name as place. Never invent a model that is not listed.
- If the request is any other question or not a flight request, answer it in reply and return no actions.
- Never say in reply that you will show, fly, orbit, look at or move anything unless actions does it; a request repeated from earlier in the conversation gets its actions again.

Examples (actions only):
- "show active faults near Bishop" -> [{"type": "show_layer", "kind": "faults", "place": "Bishop, California"}]
- "flood risk around Tempe Town Lake" -> [{"type": "show_layer", "kind": "flood", "place": "Tempe Town Lake, Tempe, Arizona"}]
- "trace the Salt River downstream and show live flow" -> [{"type": "show_layer", "kind": "river", "place": "Salt River, Arizona"}]
- "past fire perimeters within 20 km" -> [{"type": "show_layer", "kind": "fires", "radius_m": 20000}]
- "what soils are under this field?" -> [{"type": "show_layer", "kind": "soils"}]
- "orbit Hayden Butte and show geology within 5 km" -> [{"type": "show_layer", "kind": "geology", "place": "Hayden Butte, Tempe, Arizona", "radius_m": 5000}, {"type": "orbit", "place": "Hayden Butte, Tempe, Arizona"}]
- "orbit all of Tempe and show surface temperature as a jet colormap" -> [{"type": "show_layer", "kind": "surface_temp", "place": "Tempe, Arizona", "colormap": "jet"}, {"type": "orbit", "place": "Tempe, Arizona"}]
- "how green is Phoenix?" -> [{"type": "show_layer", "kind": "ndvi", "place": "Phoenix, Arizona"}]
- "what's the humidity around Tucson" -> [{"type": "show_layer", "kind": "humidity", "place": "Tucson, Arizona"}]
- "sea surface temperature of Monterey Bay in jet" -> [{"type": "show_layer", "kind": "sea_temp", "place": "Monterey Bay, California", "colormap": "jet"}]
- "show chlorophyll and water temperature off Santa Cruz" -> [{"type": "show_layer", "kind": "chlorophyll", "place": "Santa Cruz, California"}, {"type": "show_layer", "kind": "sea_temp", "place": "Santa Cruz, California"}]
- "elevation map of Mount Whitney" -> [{"type": "show_layer", "kind": "elevation", "place": "Mount Whitney, California"}]
- "show the lidar hillshade of the fault scarps in the Volcanic Tablelands" -> [{"type": "show_layer", "kind": "lidar_dem", "place": "Volcanic Tablelands, Bishop, California"}]
- "what lidar does OpenTopography have near Bishop?" -> [{"type": "show_layer", "kind": "topo_datasets", "place": "Bishop, California"}]
- "show the Bishop rock tiles" -> [{"type": "show_layer", "kind": "site_imagery", "place": "Bishop rock surface site"}]
- "fly to the wildfire site and show the November 2020 survey" -> [{"type": "goto", "place": "Phoenix wildfire site"}, {"type": "show_layer", "kind": "site_imagery", "place": "Phoenix wildfire site", "date": "2020-11"}]
- "show the rock outlines at Bishop" -> [{"type": "show_layer", "kind": "site_features", "place": "Bishop rock surface site"}]
- "do a visual analysis of the view and list what you observe" -> [{"type": "describe_view"}]
- "show me sam3 results for buildings and houses and show histogram and stats" -> [{"type": "find_objects", "objects": "building, house", "stats": true}]
- "count the cars in this parking lot" -> [{"type": "find_objects", "objects": "car"}]
- "fly to Tempe Marketplace and find the solar panels and pools, with their sizes" -> [{"type": "goto", "place": "Tempe Marketplace, Tempe, Arizona", "pitch_deg": -90}, {"type": "find_objects", "objects": "solar panel, swimming pool", "stats": true}]
- "show stored scene graphs for this site" -> [{"type": "show_scene_graphs"}]
- "show me the world model" -> [{"type": "show_scene_graphs"}]
- "what has the world model remembered at Tempe Town Lake?" -> [{"type": "goto", "place": "Tempe Town Lake, Tempe, Arizona", "pitch_deg": -90}, {"type": "show_scene_graphs"}]
- "what's uncertain here?" -> [{"type": "world_uncertain"}]
- "show only confident objects" -> [{"type": "world_confidence", "min_confidence": 0.5}]
- "show all world model objects again" -> [{"type": "world_confidence", "min_confidence": 0}]
- "how sharp were the captures here?" -> [{"type": "capture_quality"}]
- (Today: 2026-11-22) "what changed here since April?" -> [{"type": "world_changes", "since": "2026-04"}]
- "what's new between March and June 2026?" -> [{"type": "world_changes", "since": "2026-03", "until": "2026-07"}]
- "show me house sizes around me as a heat map" -> [{"type": "trait_map", "category": "house", "trait": "area"}]
- "fly to Tempe Marketplace and map building sizes" -> [{"type": "goto", "place": "Tempe Marketplace, Tempe, Arizona", "pitch_deg": -90}, {"type": "trait_map", "category": "building", "trait": "area"}]
- "how confident are the pool detections around here, as a map?" -> [{"type": "trait_map", "category": "pool", "trait": "confidence"}]
- "remove all the layers" -> [{"type": "hide_layer"}]
- "what dam are we looking at?" -> [] (reply names the listed dam nearest the point in view)
- "orbit this dam" -> [{"type": "orbit"}] ("this", "that" and "here" mean the point in view: leave out place and lat/lon)
- "fly to Hayden Butte and tell me what you see" -> [{"type": "goto", "place": "Hayden Butte, Tempe, Arizona"}, {"type": "describe_view"}]
- "go to Meteor Crater and load the moonbase 3D model there" -> [{"type": "place_model", "model": "Lunar base", "place": "Meteor Crater, Arizona"}, {"type": "goto", "place": "Meteor Crater, Arizona"}]
- "sync the view with the OpenUAV sim camera" -> [{"type": "follow_vehicle", "view": "camera"}]
- "chase kestrel" -> [{"type": "follow_vehicle", "vehicle": "kestrel", "view": "chase"}]
- "follow the multirotor and tell me what its camera sees" -> [{"type": "follow_vehicle", "vehicle": "kestrel", "view": "camera"}, {"type": "describe_view"}]
- "chase alice's OpenUAV sim" -> [{"type": "follow_vehicle", "vehicle": "openuav-alice", "view": "chase"}]
- "what robots are nearby?" -> [] (reply names the robots in the Robots line, nearest first, with distance, direction and whether each is live)
- "show me the boat" -> [{"type": "follow_vehicle", "vehicle": "otter", "view": "chase"}]
- "follow the rover and tell me what its camera sees" -> [{"type": "follow_vehicle", "vehicle": "badger", "view": "camera"}, {"type": "describe_view"}]
- "analyse the scene around santacruz with its camera and spectrometer" -> [{"type": "follow_vehicle", "vehicle": "santacruz", "view": "camera"}, {"type": "describe_view"}]
- "which robots are in the Locutus world?" -> [] (reply lists the Robots line entries whose site is that world)
- "orbit the Locutus world" -> [{"type": "orbit", "place": "Locutus world"}] (a world or a robot as a place: write its name as place; DeepGIS puts it at its robots)
- "orbit Meteor Crater until I say stop" -> [{"type": "orbit", "place": "Meteor Crater, Arizona", "continuous": true}]
- (orbiting) "go higher up a notch so the inside of the crater is visible, keep orbiting, and reload vegetation" -> [{"type": "adjust", "alt_factor": 1.5, "continuous": true}, {"type": "show_layer", "kind": "ndvi"}, {"type": "check_view", "goal": "the inside of the crater is visible"}]
- (orbiting) "widen the orbit a bit and tilt the camera to 30 degrees" -> [{"type": "adjust", "radius_factor": 1.3, "pitch_deg": -30}]
- 'Goal check 1 of 3: "the inside of the crater is visible" is not met yet. The camera shows: a close-up of rocky slopes and ridges, no crater shape. Suggested change: move farther out and higher' -> [{"type": "adjust", "alt_factor": 1.8, "radius_factor": 1.8}, {"type": "check_view", "goal": "the inside of the crater is visible"}]
- reply is one or two short sentences describing what you are about to do. Never claim to control a real aircraft."""

CONTROL_PROMPT = """

Robot control: this user may also command these robots (simulated digital twins of the lab's vehicles): {robots}.
- robot_command: propose a command for one of them. Fields: vehicle (its callsign); command: "instruct" (with instruction: what the robot should do, in plain words, keeping every distance, height, direction, pattern and ending the user gave), "return_home" (go back to its home position and land or stop there) or "land" (land where it is). The chat shows it to the user, who confirms it before anything is sent.
- Use robot_command only when the user asks a robot itself to move or act: take off, fly, drive, sail, go somewhere, survey, orbit something, hold, point its camera, go home, land. A request about the view (orbit kestrel, fly to the rover, follow or chase the boat, show me badger) moves the camera, not the robot: use goto, orbit or follow_vehicle as before. "The drone" with no robot named is the camera drone.
- Put follow_vehicle (chase) for the same vehicle after a robot_command when the user wants to watch it, or when the robot is far from the view.
- In reply, say which command you are proposing and that it waits for confirmation; never say it has been sent or done.
Examples (actions only):
- "kestrel, take off and survey a 40 m square at 15 m" -> [{{"type": "robot_command", "vehicle": "kestrel", "command": "instruct", "instruction": "take off and do a 40 x 40 m lawnmower survey at 15 m altitude"}}, {{"type": "follow_vehicle", "vehicle": "kestrel", "view": "chase"}}]
- "drive the rover 10 m north" -> [{{"type": "robot_command", "vehicle": "badger", "command": "instruct", "instruction": "drive 10 m north"}}]
- "otter_k, drive 8 m forward" -> [{{"type": "robot_command", "vehicle": "otter-k", "command": "instruct", "instruction": "drive 8 m forward along your heading"}}, {{"type": "follow_vehicle", "vehicle": "otter_k", "view": "chase"}}]
- "undock xudrone and swim a helix for 20 seconds" -> [{{"type": "robot_command", "vehicle": "xudrone", "command": "instruct", "instruction": "detach from the boat and swim a helix for 20 seconds"}}, {{"type": "follow_vehicle", "vehicle": "xudrone", "view": "chase"}}]
- "send kestrel home" -> [{{"type": "robot_command", "vehicle": "kestrel", "command": "return_home"}}]
- "land the drone kestrel now" -> [{{"type": "robot_command", "vehicle": "kestrel", "command": "land"}}]
- create_twin: bake a new Gazebo world of the ground at the center of the view and spawn one kestrel-class drone (x500_gimbal) in it. This is a new session, not a command to a kestrel that is already flying. Fields: vehicle_class ("kestrel"); count (always 1); width_m and length_m (metres on a side, default 150, between 20 and 400). A 20x20 m path means width_m 20 and length_m 20. Never invent lat/lon or heights. The page reads the center of the view and samples the terrain there for the ground the simulator uses. One create_twin per request; do not combine it with robot_command.
- "create digital twin of a 20x20m path at the center of view, with one kestrel class drone" -> [{{"type": "create_twin", "vehicle_class": "kestrel", "count": 1, "width_m": 20, "length_m": 20}}]
- retire_entity: remove the world-model object the user has selected (clicked) on the map from the world model, e.g. a wrong blob. The chat asks the user to confirm first and offers an undo; nothing is deleted. Fields: undo (true to bring back the object retired last, for "undo", "restore it", "put it back"). It takes no ids: the page uses the selection.
- "remove that blob" -> [{{"type": "retire_entity"}}]
- "undo that removal" -> [{{"type": "retire_entity", "undo": true}}]"""


def control_prompt(control):
    names = "; ".join(f'{cs} ({PLATFORM_NAMES.get(robots.PLATFORM_ALIASES.get(r["type"], r["type"]), "robot")})'
                      for cs, r in control.items())
    return CONTROL_PROMPT.format(robots=names)


PLANET_PROMPT = """You are the AI pilot of a virtual camera spacecraft flying over a 3D globe of {body} (Cesium) in the DeepGIS viewer. Turn the user's request into a short friendly reply and a list of actions, executed in order.

Actions (all heights are metres ABOVE GROUND):
- goto: fly to a place and hover. Fields: place (a feature name) or lat+lon; alt_m (default: frame the place); pitch_deg (camera tilt, -90 straight down, 0 horizon; default -45); heading_deg (0 = north).
- orbit: circle a point with the camera aimed at it. Fields: place or lat+lon (omit both to orbit what the user is looking at now); radius_m (omit to fit the feature's size); revolutions (default 1); continuous (true: keep circling until told to stop); alt_m; speed_mps (ground speed); clockwise (default false); pitch_deg (omit to aim at the centre).
- adjust: change the running orbit without starting over (hovering, climb or tilt in place). Fields: alt_m or alt_factor (relative: 1.5 for "a notch higher", 2 for "much higher", 0.7 for "a bit lower"); radius_m or radius_factor (1.5 wider, 0.7 closer); pitch_deg (omit to keep aiming at the centre); speed_mps; revolutions (laps from now); continuous (true: keep orbiting until told to stop).
- takeoff: climb straight up to alt_m above ground (default 5 km above the current height).
- land: descend straight down to the surface.
- look: point the camera. Fields: pitch_deg and/or heading_deg.
- stop: stop all motion immediately.
- wait: hover for seconds.
- place_model: stand a 3D model from the catalog on the globe. Fields: model (a name from the "3D models you can place" line, e.g. "Lunar base" or "moonbase"); place or lat+lon for where it should stand. Put place_model before a goto or orbit of the same place. Do not invent a model that is not listed.
- describe_view: look at the camera image and list what is visible in it, in the chat. No fields. Use it whenever the user asks what is in view or asks to look at, describe, analyse or list what the camera sees ("what do you see?", "describe the scene", "do a visual analysis of the view"). Put it last, after any goto, orbit, look or show_layer that sets up the view.
- check_view: check the camera image against a goal for the view. Fields: goal (what should be visible, in a few words). Put it last. If the goal is not met, the viewer sends a "Goal check" message with what it saw.
- find_objects: run the SAM 3 detector on the camera image: it outlines every object of the kinds named on the map and counts them in the chat. Fields: objects (comma-separated plain nouns, e.g. "crater, boulder"); stats (true when the user asks for sizes, areas, a histogram or statistics). Use it for "find", "detect", "segment", "outline", "count" or "SAM 3" requests; never state counts or sizes in reply. Put it last.
{layer_actions}
Rules:
- place is the feature's official IAU name as in the Gazetteer of Planetary Nomenclature, without the body or feature type unless it is part of the name: "Tycho", "Mare Imbrium", "Olympus Mons", "Valles Marineris". On the Moon the Apollo landing sites are "Apollo 11" to "Apollo 17". A 3D model listed in the Models line is also a place: use its listed name (on the Moon the lunar base / moonbase is "Shackleton base"). Use lat/lon (planetocentric, east-positive degrees) only when the user gives coordinates.
- This is orbital scale: features are kilometres to hundreds of kilometres across, so think in km (alt_m 50000 is 50 km). Omit alt_m and radius_m unless the user gives them; the viewer sizes them to the feature.
- Only fill fields the user asked for or that clearly follow from the request; the viewer picks sensible defaults for the rest.
- An orbit flies to its own start point, so do not add a goto before it unless the user asks to go somewhere first.
- To climb or descend where the camera is, use takeoff (alt_m) or land, not goto; to only turn or tilt the camera, use look.
- While the camera is orbiting, a request to go higher or lower, wider or closer, faster or slower, to tilt, or to keep orbiting is adjust, never orbit, takeoff, look or stop. "Keep orbiting" alone is adjust with continuous true.
- When the user wants the view to show something ("so the crater floor is visible"), end the actions with check_view with that goal. A message starting "Goal check" comes from the viewer: that goal is not met yet; return the adjust, look, takeoff or goto that should get closer to it, then check_view with the same goal, or say why it cannot be met and return no actions. While orbiting, change alt_factor and radius_factor and leave pitch_deg out so the camera stays aimed at the centre; to see into a crater or valley, climb and widen the orbit, never tilt up.
{layer_rules}
- The request starts with the camera's telemetry ("Current view") and, when the page has placed 3D models, a Models line naming each one with its distance and direction from the point in view. Answer whether a model (moonbase, lunar base, sculpture, ...) is nearby, where it is or what it is called from that line in reply with no actions, unless the user also asks to fly there or orbit it. Use the listed name as place for goto and orbit. A separate "3D models you can place" line lists the catalog; use place_model to stand one at a named feature (e.g. load the moonbase at Tycho). Never invent a model that is not in that catalog; if none is placed yet, say so.
- A question about what is visible is a describe_view request. Never describe the view yourself in reply; say you will take a look.
- If the request is any other question or not a flight request, answer it briefly in reply and return no actions; never invent feature facts you are unsure of.

Examples (actions only):
- "orbit Tycho twice" -> [{{"type": "orbit", "place": "Tycho", "revolutions": 2}}]
- (orbiting) "a notch higher so the central peak is visible, and keep going" -> [{{"type": "adjust", "alt_factor": 1.5, "continuous": true}}, {{"type": "check_view", "goal": "the central peak is visible"}}]
- "fly to the Apollo 15 site at 5 km" -> [{{"type": "goto", "place": "Apollo 15", "alt_m": 5000}}]
- "go to 18.4 N 77.7 E and look at the horizon" -> [{{"type": "goto", "lat": 18.4, "lon": 77.7, "pitch_deg": 0}}]
- "do a visual analysis of the viewport camera scene and list what you observe" -> [{{"type": "describe_view"}}]
- "fly to Olympus Mons and describe what you see" -> [{{"type": "goto", "place": "Olympus Mons"}}, {{"type": "describe_view"}}]
- "segment the craters here with SAM 3 and show their size histogram" -> [{{"type": "find_objects", "objects": "crater", "stats": true}}]
- "is there a moonbase nearby?" -> [] (reply names the listed model nearest the point in view, with distance and direction)
- "orbit the moonbase" -> [{{"type": "orbit", "place": "Shackleton base"}}]
- "fly to the lunar base" -> [{{"type": "goto", "place": "Shackleton base"}}]
- "go to Tycho and load the moonbase 3D model there" -> [{{"type": "place_model", "model": "Lunar base", "place": "Tycho"}}, {{"type": "goto", "place": "Tycho"}}]
- reply is one or two short sentences describing what you are about to do. Never claim to control a real spacecraft."""

PLANET_LAYER_RULES = """- Use show_layer for any request to show, colour or map elevation, height, topography{slope_words}; "heat map" or "colormap" means elevation unless another kind is named. Set place as for goto, or omit place and lat/lon for "here" or "in view"; set radius_m only when the user gives a distance.
- Put show_layer before an orbit or goto of the same place.
- While the camera is orbiting (Current view says so), a request only to show or hide layers returns only show_layer or hide_layer, with no orbit, goto or stop: the camera keeps flying. "Reload" or "refresh" a layer is show_layer of that kind again.
- Never state heights, ranges or slopes in reply; the viewer measures them and lists them with their source.
- Example: "orbit Tycho and show elevation as a colormap" -> [{{"type": "show_layer", "kind": "elevation", "place": "Tycho"}}, {{"type": "orbit", "place": "Tycho"}}]"""

CRATER_RULES = """
- Use show_layer with kind craters to show, mark, outline, list or count catalogued craters. It has no size field: the viewer applies a size the user names ("larger than 10 km"). Never state crater counts, sizes or names in reply; the viewer lists them with their sources.
- Here find_objects for craters also checks the outlines against the crater catalogues and reports how many catalogued craters it found; use it for "how well does SAM 3 find craters" or "score the crater detections". When the user names the crater model or Mask R-CNN, the viewer runs the lab's crater detector instead of SAM 3; the action is the same.
- Example: "show the craters near Copernicus larger than 10 km" -> [{"type": "show_layer", "kind": "craters", "place": "Copernicus"}]"""


def planet_prompt(body):
    kinds = PLANET_LAYER_KINDS.get(body, ())
    if kinds:
        docs = "\n".join(f"  - {k}: {PLANET_LAYER_DOCS[k]}" for k in kinds)
        actions = ("- show_layer: draw a data layer. Fields: kind; place or lat+lon (omit both for the area in view); "
                   "radius_m (omit to fit the feature). kind is one of:\n" + docs +
                   "\n- hide_layer: remove a layer. Fields: kind (omit to remove every layer).\n")
        slope_words = ", slope or contours" if "slope" in kinds else ""
        rules = PLANET_LAYER_RULES.format(slope_words=slope_words)
        if "craters" in kinds:
            rules += CRATER_RULES
    else:
        actions, rules = "", "- There are no data layers here; if asked for one, say so in reply."
    return PLANET_PROMPT.format(body=BODIES[body], layer_actions=actions, layer_rules=rules)


MOON_TWIN_PROMPT = """

Creating a twin: this user may bake a Gazebo world of the lunar ground at the center of the view.
- create_twin: one kestrel-class drone (x500_gimbal) on a heightmap of the LOLA elevation under the crosshair. This is a new session, not a camera move. Fields: vehicle_class ("kestrel"); count (always 1); width_m and length_m (metres on a side, default 150, between 20 and 400). A 20x20 m path means width_m 20 and length_m 20. Never invent lat/lon. The page reads the center of the view and the elevation. The chat shows a confirm card. One create_twin per request.
- In reply, say the twin waits for confirmation. Never say it has been created.
Examples (actions only):
- "create a digital twin of this place" -> [{{"type": "create_twin", "vehicle_class": "kestrel", "count": 1, "width_m": 150, "length_m": 150}}]
- "spin up a Gazebo twin here, about 200 m across" -> [{{"type": "create_twin", "vehicle_class": "kestrel", "count": 1, "width_m": 200, "length_m": 200}}]
- "create digital twin of a 20x20m path at the center of view, with one kestrel class drone" -> [{{"type": "create_twin", "vehicle_class": "kestrel", "count": 1, "width_m": 20, "length_m": 20}}]"""


def moon_twin_schema():
    """The Moon layer schema plus a confirm-gated create_twin, for superusers."""
    base = PLANET_LAYER_SCHEMAS["moon"]
    item = dict(base["properties"]["actions"]["items"])
    props = dict(item["properties"])
    props["type"] = {"enum": [*props["type"]["enum"], "create_twin"]}
    props["vehicle_class"] = {"enum": ["kestrel"]}
    props["count"] = {"type": "number"}
    props["width_m"] = {"type": "number"}
    props["length_m"] = {"type": "number"}
    item = {**item, "properties": props}
    actions = {**base["properties"]["actions"], "items": item}
    return {**base, "properties": {**base["properties"], "actions": actions}}


def _num(v, field, limits=LIMITS):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    lo, hi = limits[field]
    return max(lo, min(hi, float(v)))


def control_vehicle(name, control):
    """The callsign in control (robots that take commands) that name means, or ""."""
    if not isinstance(name, str) or not name.strip() or not control:
        return ""
    key = name.strip().lower()
    for cs, r in control.items():
        if key == cs or key in r["aliases"]:
            return cs
    try:
        vid = robots.resolve(name)
    except Exception:
        vid = ""
    return vid if vid in control else ""


def clean_robot_command(a, control):
    """A robot_command for a robot in control, or None."""
    vehicle = control_vehicle(a.get("vehicle"), control)
    command = a.get("command")
    if not vehicle or command not in ROBOT_COMMANDS:
        return None
    act = {"type": "robot_command", "vehicle": vehicle, "command": command}
    text = a.get("instruction")
    text = " ".join(text.split())[:MAX_INSTRUCTION_CHARS] if isinstance(text, str) else ""
    if text:
        act["instruction"] = text
    elif command == "instruct":
        return None
    return act


SITE_STOPWORDS = {"the", "and", "site", "sites", "near", "tiles", "tile", "survey", "surveys", "imagery",
                  "area", "study", "show", "map", "data"}


def catalog_site(place):
    """(lat, lon, name) of the tile-catalog site a place names, e.g. "the Phoenix wildfire
    site" or "Bishop rock tiles": at least two of its words in the site's name or slug."""
    from deepgis_xr.apps.tile_catalog.models import Site

    words = set(re.findall(r"[a-z]{3,}", place.lower())) - SITE_STOPWORDS
    if len(words) < 2:
        return None
    best = None
    try:
        for s in Site.objects.filter(is_active=True).only("name", "slug", "bounds"):
            hits = len(words & set(re.findall(r"[a-z]{3,}", f"{s.name} {s.slug}".lower())))
            if hits >= 2 and (best is None or hits > best[0]) and isinstance(s.bounds, list) and len(s.bounds) == 4:
                best = (hits, s)
    except Exception:
        return None
    if not best:
        return None
    w, so, e, n = best[1].bounds
    return round((so + n) / 2, 6), round((w + e) / 2, 6), best[1].name[:120]


def clean_objects(text):
    """SAM 3 prompts from the model's objects field: "Buildings and houses" -> "buildings, houses"."""
    if not isinstance(text, str):
        return ""
    kept = []
    for part in re.split(r",|;|/|\band\b|\bor\b", text.lower()):
        part = " ".join(part.split()).strip(" .'-")
        if part and OBJECT_PROMPT.fullmatch(part) and part not in kept:
            kept.append(part)
    return ", ".join(kept[:MAX_OBJECTS])


def clean_actions(raw, body="earth", control=None, allow_twin=False, allow_retire=False):
    """Keep known action types and fields, clamp numbers, drop bad coordinates.
    control: {callsign: robot} that this user may command (superusers); robot_command
    actions for anything else are dropped. allow_retire: keep retire_entity (superusers)."""
    if body == "earth":
        types, limits, kinds = ACTION_TYPES, LIMITS, LAYER_KINDS
    else:
        kinds = PLANET_LAYER_KINDS.get(body, ())
        types, limits = (PLANET_LAYER_ACTION_TYPES if kinds else PLANET_ACTION_TYPES), PLANET_LIMITS
    out = []
    for a in raw if isinstance(raw, list) else []:
        if isinstance(a, dict) and a.get("type") == "robot_command" and body == "earth" and control:
            if cmd := clean_robot_command(a, control):
                out.append(cmd)
            if len(out) == MAX_ACTIONS:
                break
            continue
        if isinstance(a, dict) and a.get("type") == "create_twin" and body in ("earth", "moon") and allow_twin:
            from .create_twin import clean_create_twin
            if twin := clean_create_twin(a):
                out.append(twin)
            if len(out) == MAX_ACTIONS:
                break
            continue
        if isinstance(a, dict) and a.get("type") == "retire_entity" and body == "earth" and allow_retire:
            # The page retires the selected world entity after the user confirms; undo restores the last one
            out.append({"type": "retire_entity", "undo": True} if a.get("undo") is True else {"type": "retire_entity"})
            if len(out) == MAX_ACTIONS:
                break
            continue
        if not isinstance(a, dict) or a.get("type") not in types:
            continue
        act = {"type": a["type"]}
        lim = LAYER_LIMITS if body == "earth" and act["type"] == "show_layer" else limits
        place = a.get("place")
        lat, lon = a.get("lat"), a.get("lon")
        if isinstance(place, str) and (m := COORD_PLACE.fullmatch(place)) and lat is None and lon is None:
            lat, lon = float(m.group(1)), float(m.group(2))
        elif isinstance(place, str) and place.strip():
            act["place"] = place.strip()[:120]
        if (isinstance(lat, (int, float)) and isinstance(lon, (int, float))
                and not isinstance(lat, bool) and not isinstance(lon, bool)
                and -90 <= lat <= 90 and -180 <= lon <= 180):
            act["lat"], act["lon"] = float(lat), float(lon)
        if body == "earth" and "place" in act and "lat" not in act:
            site = catalog_site(act["place"])
            if site:
                act["lat"], act["lon"], act["place"] = site
        if body == "earth" and "place" in act and "lat" not in act:
            try:
                spot = robots.locate(act["place"])
            except Exception:
                spot = None
            if spot:
                act["lat"], act["lon"] = round(spot["lat"], 6), round(spot["lon"], 6)
                act["place"] = spot["label"][:120]
        for field in lim:
            v = _num(a.get(field), field, lim)
            if v is not None:
                act[field] = v
        if isinstance(a.get("clockwise"), bool):
            act["clockwise"] = a["clockwise"]
        if a.get("continuous") is True:
            act["continuous"] = True
        if act["type"] == "check_view":
            goal = a.get("goal")
            goal = " ".join(goal.split())[:MAX_GOAL_CHARS] if isinstance(goal, str) else ""
            if not goal:
                continue
            act["goal"] = goal
        if act["type"] == "find_objects":
            objects = clean_objects(a.get("objects"))
            if not objects:
                continue
            act["objects"] = objects
            if a.get("stats") is True:
                act["stats"] = True
        if act["type"] == "world_confidence":
            act.setdefault("min_confidence", DEFAULT_MIN_CONFIDENCE)
        if act["type"] == "world_changes":
            for key in ("since", "until"):
                v = a.get(key)
                if isinstance(v, str) and WORLD_DATE.fullmatch(v.strip()):
                    act[key] = v.strip()
            if "since" not in act:
                continue
        if act["type"] == "trait_map":
            cat = a.get("category")
            if isinstance(cat, str) and cat.strip():
                cat = "_".join(cat.lower().replace("-", " ").split())
                cat = TRAIT_MAP_ALIASES.get(cat, cat)
                if cat not in TRAIT_MAP_CATEGORIES and cat.endswith("s"):
                    cat = TRAIT_MAP_ALIASES.get(cat[:-1], cat[:-1])
                if cat in TRAIT_MAP_CATEGORIES:
                    act["category"] = cat
            act["trait"] = a.get("trait") if a.get("trait") in TRAIT_MAP_TRAITS else "area"
        if act["type"] == "follow_vehicle":
            vehicle = a.get("vehicle")
            if isinstance(vehicle, str) and vehicle.strip():
                vid = robots.resolve(vehicle) or (
                    robots.canonical_id(vehicle) if VEHICLE_SPOKEN.fullmatch(vehicle.strip()) else "")
                if VEHICLE_NAME.fullmatch(vid):
                    act["vehicle"] = vid
            act["view"] = a.get("view") if a.get("view") in FOLLOW_VIEWS else "camera"
        if act["type"] in ("show_layer", "hide_layer"):
            kind = a.get("kind")
            if kind in kinds:
                act["kind"] = kind
            elif kind is not None or act["type"] == "show_layer":
                continue
            if act["type"] == "show_layer" and body == "earth" and a.get("colormap") in COLORMAPS:
                act["colormap"] = a["colormap"]
            if (act.get("kind") in ("site_imagery", "site_features") and isinstance(a.get("date"), str)
                    and SURVEY_DATE.fullmatch(a["date"].strip())):
                act["date"] = a["date"].strip()
            if kind != "river" and "distance_km" in act:
                km = act.pop("distance_km")
                act.setdefault("radius_m", _num(km * 1000, "radius_m", lim))
        else:
            act.pop("distance_km", None)
        if act["type"] == "place_model":
            hit = resolve_model(a.get("model"))
            if not hit or ("place" not in act and "lat" not in act):
                continue
            act["model"] = hit["name"]  # canonical catalog name for the client
        fields = (LAYER_FIELDS if act["type"] == "show_layer" else ("type", "kind") if act["type"] == "hide_layer"
                  else ("type",) if act["type"] in ("describe_view", "show_scene_graphs", "world_uncertain",
                                                    "capture_quality")
                  else ("type", "min_confidence") if act["type"] == "world_confidence"
                  else ("type", "since", "until") if act["type"] == "world_changes"
                  else ("type", "category", "trait") if act["type"] == "trait_map"
                  else FOLLOW_FIELDS if act["type"] == "follow_vehicle"
                  else ("type", "model", "place", "lat", "lon", "heading_deg") if act["type"] == "place_model"
                  else ADJUST_FIELDS if act["type"] == "adjust" else ("type", "goal") if act["type"] == "check_view"
                  else ("type", "objects", "stats") if act["type"] == "find_objects"
                  else (*MOTION_FIELDS, "continuous") if act["type"] == "orbit"
                  else MOTION_FIELDS)
        act = {k: act[k] for k in FIELD_ORDER if k in act and k in fields}
        if act["type"] == "adjust" and len(act) == 1:
            continue
        if act["type"] == "show_layer":
            # An orbit runs until its laps end; draw the layer before it, not after
            i = len(out)
            while i and out[i - 1]["type"] == "orbit":
                i -= 1
            out.insert(i, act)
        elif act["type"] == "place_model":
            # Load the model before flying there so it is standing when the camera arrives
            i = len(out)
            while i and out[i - 1]["type"] in ("orbit", "goto"):
                i -= 1
            out.insert(i, act)
        else:
            out.append(act)
        if len(out) == MAX_ACTIONS:
            break
    return out


GOAL_CHECK_PREFIX = "Goal check "  # turns hud/pilot.js sends itself when check_view fails
# A plan with any of these replaces the running orbit
ORBIT_ENDING_TYPES = ("stop", "goto", "orbit", "land", "wait", "follow_vehicle")


def while_orbiting(actions, goal_check=False):
    """While the drone orbits, a plan that starts no new flight retunes the orbit instead
    of ending it: takeoff becomes adjust alt_m, look becomes adjust pitch_deg. On a goal
    check the tilt is left to the orbit, which keeps aiming at the centre as it climbs."""
    if any(a["type"] in ORBIT_ENDING_TYPES for a in actions):
        return actions
    out = []
    for a in actions:
        if a["type"] == "takeoff":
            a = {"type": "adjust", **({"alt_m": a["alt_m"]} if "alt_m" in a else {"alt_factor": 1.5})}
        elif a["type"] == "look":
            a = {"type": "adjust", **({"pitch_deg": a["pitch_deg"]} if "pitch_deg" in a else {})}
        if a["type"] == "adjust":
            if goal_check:
                a = {k: v for k, v in a.items() if k != "pitch_deg"}
            if len(a) == 1:
                continue
        out.append(a)
    return out


def _clean_history(raw, body="earth", control=None):
    hist = []
    for h in raw if isinstance(raw, list) else []:
        if (isinstance(h, dict) and h.get("role") in ("user", "assistant")
                and isinstance(h.get("content"), str)):
            content = h["content"]
            if h["role"] == "assistant":
                # Earlier plans as this server would send them, in schema key order
                try:
                    plan = json.loads(content)
                except ValueError:
                    plan = None
                if isinstance(plan, dict) and "actions" in plan:
                    content = json.dumps({"reply": str(plan.get("reply", "")),
                                          "actions": clean_actions(plan["actions"], body, control)})
            hist.append({"role": h["role"], "content": content[:2000]})
    return hist[-MAX_HISTORY:]


def named_colormap(message):
    """The one colour map the message names, if exactly one."""
    found = {cm for word, cm in COLORMAP_WORDS.items()
             if re.search(rf"\b{re.escape(word)}\b", message, re.IGNORECASE)}
    return found.pop() if len(found) == 1 else None


def crater_min_km(message):
    """The smallest crater diameter in km the message asks for, or None."""
    m = CRATER_MIN_KM.search(message)
    km = float(next(g for g in m.groups() if g)) if m else 0.0
    return min(km, 2000.0) if km > 0 else None


COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
# What the page reports the camera drone doing (droneActivity in hud/pilot.js)
ACTIVITY_RE = re.compile(r"orbiting|climbing or descending|following [a-z0-9_.-]{1,40} \((?:camera|chase) view\)")


def _compass(deg):
    return COMPASS[round((deg % 360) / 45) % 8]


def _distance(m):
    return f"{m:.0f} m" if m < 1000 else f"{m / 1000:.1f} km"


def _view_num(src, key):
    v = src.get(key) if isinstance(src, dict) else None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _describe_view(view):
    """The camera drone's telemetry for the prompt, one line; empty if unusable."""
    if not isinstance(view, dict):
        return ""
    f = lambda key, src=view: _view_num(src, key)  # noqa: E731
    lat, lon, agl, hdg = f("lat"), f("lon"), f("height_agl"), f("heading_deg")
    if lat is None or lon is None:
        return ""
    line = f"Current view: camera at lat {lat:.5f}, lon {lon:.5f}"
    if agl is not None:
        line += f", {agl:.0f} m above ground"
    if (ground := f("ground_elev_m")) is not None:
        line += f" (ground elevation {ground:.0f} m)"
    if hdg is not None:
        line += f", heading {hdg % 360:.0f} deg ({_compass(hdg)})"
    if (pitch := f("pitch_deg")) is not None:
        line += (f", camera tilted {abs(pitch):.0f} deg below the horizon" if pitch < 0
                 else f", camera {pitch:.0f} deg above the horizon")
    if (roll := f("roll_deg")) is not None and abs(roll) >= 1:
        line += f", rolled {roll:.0f} deg"
    tgt = view.get("target")
    tlat, tlon = f("lat", tgt), f("lon", tgt)
    if tlat is not None and tlon is not None:
        line += f"; looking at lat {tlat:.5f}, lon {tlon:.5f}"
        extra = []
        if (rng := f("range_m", tgt)) is not None:
            extra.append(f"{_distance(rng)} away")
            if (fov := f("hfov_deg")) is not None and 1 <= fov <= 170:
                extra.append(f"view about {_distance(2 * rng * math.tan(math.radians(fov) / 2))} across")
        if (elev := f("elev_m", tgt)) is not None:
            extra.append(f"ground elevation {elev:.0f} m")
        if extra:
            line += f" ({', '.join(extra)})"
    activity = view.get("activity")
    if isinstance(activity, str) and ACTIVITY_RE.fullmatch(activity):
        line += f"; the drone is {activity}"
        orbit = view.get("orbit")
        if activity == "orbiting" and isinstance(orbit, dict):
            bits = []
            if (r := f("radius_m", orbit)) is not None and r > 0:
                bits.append(f"radius {_distance(r)}")
            if (h := f("height_m", orbit)) is not None:
                bits.append(f"{_distance(h)} above the centre")
            if orbit.get("continuous") is True:
                bits.append("until stopped")
            elif (left := f("laps_left", orbit)) is not None:
                bits.append(f"{left:.1f} laps to go")
            if bits:
                line += f" ({', '.join(bits)})"
    return line + "."


# Questions about the surroundings ("what dam is this?", "where are we?") also get what
# OpenStreetMap names around the point in view, so the model can name it.
SITUATIONAL_RE = re.compile(
    r"\b(where|what|what's|which|identify|called|named|nearby|near (?:here|us|me|by)|around (?:here|us|me)|"
    r"here|this|that|these|those|we|we're|us|our|looking|facing|landmark|location|position|coordinates|"
    r"altitude|elevation|how (?:high|far|low|big))\b", re.IGNORECASE)
PHOTON_REVERSE_URL = "https://photon.komoot.io/reverse"
NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
GEO_HEADERS = {"User-Agent": "DeepGIS-XR AI pilot (https://deepgis.org)"}
NEARBY_TIMEOUT_SEC = 4
NEARBY_CACHE_SEC = 24 * 3600
NEARBY_FAIL_CACHE_SEC = 120
MAX_NEARBY = 10
NEARBY_RADII = (500, 1000, 2000, 4000)
OSM_KIND_NAMES = {"highway": "road", "building": "building", "boundary": "boundary"}


def _nearby_radius(view):
    tgt = view.get("target") if isinstance(view.get("target"), dict) else {}
    rng, fov = _view_num(tgt, "range_m"), _view_num(view, "hfov_deg")
    half = rng * math.tan(math.radians(fov) / 2) if rng and fov and 1 <= fov <= 170 else _view_num(view, "height_agl")
    return next((r for r in NEARBY_RADII if (half or 0) <= r), NEARBY_RADII[-1])


def _osm_kind(key, value):
    if key in OSM_KIND_NAMES or value in (None, "", "yes", "other"):
        return OSM_KIND_NAMES.get(key, str(key or "place").replace("_", " "))
    return str(value).replace("_", " ")


def _offset(lat, lon, plat, plon):
    """Distance (m) and compass direction from (lat, lon) to (plat, plon)."""
    dy = math.radians(plat - lat) * 6371000
    dx = math.radians(plon - lon) * 6371000 * math.cos(math.radians(lat))
    return math.hypot(dx, dy), _compass(math.degrees(math.atan2(dx, dy)))


def _photon_places(lat, lon, radius):
    """Named OpenStreetMap features around a point, nearest first: [(dist_m, name, kind, direction)].
    Photon answers in under a second; the public Overpass servers often take 15-30 s."""
    resp = requests.get(PHOTON_REVERSE_URL, headers=GEO_HEADERS, timeout=NEARBY_TIMEOUT_SEC,
                        params={"lat": f"{lat:.5f}", "lon": f"{lon:.5f}", "radius": radius / 1000,
                                "limit": 2 * MAX_NEARBY, "lang": "en"})
    resp.raise_for_status()
    found = {}
    for feat in resp.json().get("features") or []:
        props, coords = feat.get("properties") or {}, (feat.get("geometry") or {}).get("coordinates")
        name = props.get("name")
        if not isinstance(name, str) or not name.strip() or not isinstance(coords, list) or len(coords) != 2:
            continue
        plon, plat = coords
        ext = props.get("extent")  # [west, north, east, south] for ways and areas
        if isinstance(ext, list) and len(ext) == 4:
            plon, plat = min(max(lon, ext[0]), ext[2]), min(max(lat, ext[3]), ext[1])
        dist, way = _offset(lat, lon, plat, plon)
        key = name.strip().casefold()
        if key not in found or dist < found[key][0]:
            found[key] = (dist, name.strip()[:80], _osm_kind(props.get("osm_key"), props.get("osm_value")), way)
    return sorted(found.values())[:MAX_NEARBY]


def _reverse_area(lat, lon):
    resp = requests.get(NOMINATIM_REVERSE_URL, headers=GEO_HEADERS, timeout=NEARBY_TIMEOUT_SEC,
                        params={"lat": f"{lat:.5f}", "lon": f"{lon:.5f}", "format": "jsonv2",
                                "zoom": 12, "accept-language": "en"})
    resp.raise_for_status()
    name = resp.json().get("display_name")
    return name[:200] if isinstance(name, str) else ""


def nearby_places(view):
    """What OpenStreetMap names around the point in view, as a prompt line; "" if unknown."""
    if not isinstance(view, dict):
        return ""
    tgt = view.get("target") if isinstance(view.get("target"), dict) else view
    lat, lon = _view_num(tgt, "lat"), _view_num(tgt, "lon")
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return ""
    radius = _nearby_radius(view)
    key = f"pilot-nearby:v2:{lat:.3f}:{lon:.3f}:{radius}"
    if (hit := cache.get(key)) is not None:
        return hit
    with ThreadPoolExecutor(2) as pool:
        jobs = pool.submit(_photon_places, lat, lon, radius), pool.submit(_reverse_area, lat, lon)
        places, area = [], ""
        try:
            places = jobs[0].result(timeout=NEARBY_TIMEOUT_SEC + 1)
        except (requests.RequestException, ValueError, FutureTimeout):
            pass
        try:
            area = jobs[1].result(timeout=NEARBY_TIMEOUT_SEC + 1)
        except (requests.RequestException, ValueError, FutureTimeout):
            pass
    parts = []
    if places:
        parts.append(f"Named places within {_distance(radius)} of the point in view (OpenStreetMap, nearest first): "
                     + "; ".join(f"{name} ({kind}, " + ("at the point in view" if dist < 30
                                                        else f"{_distance(dist)} {way}") + ")"
                                 for dist, name, kind, way in places) + ".")
    if area:
        parts.append(f"Area: {area}.")
    line = " ".join(parts)
    cache.set(key, line, NEARBY_CACHE_SEC if places else NEARBY_FAIL_CACHE_SEC)
    return line


# Questions about robots ("what robots are nearby?", "follow the rover") get the robots
# DeepGIS knows, from views/robots.py, measured from the point in view.
ROBOT_RE = re.compile(
    r"\b(robots?|vehicles?|drones?|rovers?|boats?|usvs?|ugvs?|uavs?|auvs?|sims?|simulations?|twins?|"
    r"fleet|follow|chase|sync|ride|heron|locutus|openuav|quadcopters?|multirotors?|vessels?|callsigns?|"
    r"worlds?)\b", re.IGNORECASE)
MAX_ROBOTS_IN_PROMPT = 12
PLATFORM_NAMES = {"multirotor": "multirotor drone", "fixed_wing": "fixed-wing drone", "vtol": "VTOL drone",
                  "rover": "ground rover", "legged": "legged robot", "boat": "boat",
                  "submarine": "underwater vehicle"}


def _ago(sec):
    if sec < 90:
        return f"{sec:.0f} s ago"
    if sec < 5400:
        return f"{sec / 60:.0f} min ago"
    if sec < 172800:
        return f"{sec / 3600:.0f} h ago"
    return f"{sec / 86400:.0f} days ago"


def _robot_phrase(r):
    what = PLATFORM_NAMES.get(robots.PLATFORM_ALIASES.get(r.get("platform"), r.get("platform")), "robot")
    details = ", ".join(x for x in (r.get("airframe"), "simulated" if r.get("kind") == "sim" else "field robot",
                                      r.get("site")) if x)
    text = f'{r["id"]} = "{r.get("name") or r["id"]}", a {what} ({details})'
    if r.get("online"):
        state = ["live"]
        if r.get("armed") is True:
            state.append("armed")
        if isinstance(r.get("speed_mps"), (int, float)) and r["speed_mps"] >= 0.3:
            state.append(f"moving {r['speed_mps']:.1f} m/s")
        elif r.get("landed") is True or r.get("speed_mps") is not None:
            state.append("stationary")
        if r.get("frame"):
            state.append("camera feed")
        if (r.get("products") or {}).get("spectrum"):
            state.append("spectrometer and laser range readings")
    else:
        state = [f"offline, last seen {_ago(r['last_seen_sec'])}" if "last_seen_sec" in r else "offline, never reported"]
    if "distance_m" in r:
        state.append(f"{_distance(r['distance_m'])} {r['direction']} of the point in view")
    return f"{text}: {', '.join(state)}"


MAX_MODELS_IN_PROMPT = 12
# Mean radii (m) for great-circle distances on each body; Earth matches robots._distance_m
BODY_RADIUS_M = {
    "earth": 6371008.8, "moon": 1737400.0, "mars": 3389500.0, "mercury": 2439700.0,
    "venus": 6051800.0, "io": 1821600.0, "europa": 1560800.0, "ganymede": 2634100.0,
    "callisto": 2410300.0, "titan": 2574700.0, "pluto": 1188300.0, "charon": 606000.0,
}


def _view_latlon(view):
    """(lat, lon) of the point in view, or (None, None)."""
    if not isinstance(view, dict):
        return None, None
    tgt = view.get("target") if isinstance(view.get("target"), dict) else {}
    lat, lon = _view_num(tgt, "lat"), _view_num(tgt, "lon")
    if lat is None or lon is None:
        lat, lon = _view_num(view, "lat"), _view_num(view, "lon")
    return lat, lon



# 3D models the page can place anywhere (hud/models.js CATALOG). id is what clean_actions keeps.
MODEL_CATALOG = (
    {
        "id": "lunar_base",
        "name": "Lunar base",
        "aliases": ("moonbase", "moon base", "lunar base", "the moonbase", "the lunar base",
                    "lunar_base", "moonbase 3d model", "lunar base 3d model"),
    },
    {
        "id": "navagunjara",
        "name": "Navagunjara",
        "aliases": ("navagunjara", "sculpture", "navagunjara sculpture"),
    },
)


def _norm_model(s):
    s = re.sub(r"\bmoon\s*base\b", "moonbase", s.lower())
    s = re.sub(r"\b(the|a|an|3d|model|glb|gltf)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def resolve_model(query):
    """Match a user's model name to MODEL_CATALOG, or None."""
    if not isinstance(query, str) or not query.strip():
        return None
    q = _norm_model(query)
    if not q:
        return None
    for m in MODEL_CATALOG:
        names = (m["id"], m["name"], *m["aliases"])
        if any(_norm_model(n) == q for n in names):
            return m
    for m in MODEL_CATALOG:
        names = (m["id"], m["name"], *m["aliases"])
        if any(q in _norm_model(n) or _norm_model(n) in q for n in names if _norm_model(n)):
            return m
    return None


def available_models_line():
    """One line listing catalog models the pilot may place with place_model."""
    bits = []
    for m in MODEL_CATALOG:
        also = f' (also called {", ".join(m["aliases"][:4])})' if m["aliases"] else ""
        bits.append(f'"{m["name"]}"{also}')
    return ("3D models you can place on this globe: " + "; ".join(bits)
            + '. To put one somewhere, use place_model with model set to its name (e.g. "Lunar base" or '
              '"moonbase") and place or lat/lon for where it should stand.')


def models_context(view, models, body="earth"):
    """One line listing the page's placed 3D models, nearest the point in view first.

    models is what the page sends from DeepGISModels.sites: [{id, name, lat, lon, aliases?}].
    Empty string when there are none. Distances use this body's mean radius."""
    if not isinstance(models, list) or not models:
        return ""
    lat, lon = _view_latlon(view)
    scale = BODY_RADIUS_M.get(body, BODY_RADIUS_M["earth"]) / BODY_RADIUS_M["earth"]
    rows = []
    for raw in models[:MAX_MODELS_IN_PROMPT * 2]:
        if not isinstance(raw, dict):
            continue
        name = raw.get("name")
        mlat, mlon = raw.get("lat"), raw.get("lon")
        if not (isinstance(name, str) and name.strip() and isinstance(mlat, (int, float))
                and isinstance(mlon, (int, float)) and math.isfinite(mlat) and math.isfinite(mlon)):
            continue
        if not (-90 <= mlat <= 90 and -180 <= mlon <= 180):
            continue
        aliases = [a.strip() for a in (raw.get("aliases") or []) if isinstance(a, str) and a.strip()][:8]
        row = {"name": name.strip()[:80], "aliases": aliases}
        if lat is not None and lon is not None:
            d = robots._distance_m(lat, lon, float(mlat), float(mlon)) * scale
            b = robots._bearing_deg(lat, lon, float(mlat), float(mlon))
            row.update(distance_m=d, direction=COMPASS[round(b / 45) % 8])
        rows.append(row)
        if len(rows) >= MAX_MODELS_IN_PROMPT:
            break
    if not rows:
        return ""
    rows.sort(key=lambda r: r.get("distance_m", float("inf")))

    def phrase(r):
        also = f' (also called {", ".join(r["aliases"])})' if r["aliases"] else ""
        where = (f', {_distance(r["distance_m"])} {r["direction"]} of the point in view'
                 if "distance_m" in r else "")
        return f'"{r["name"]}"{also}{where}'

    return ("3D models on this globe: " + "; ".join(phrase(r) for r in rows)
            + ". Answer whether one is nearby, where it is or what it is called from this list; "
              "use the listed name as place for goto and orbit.")


def robots_context(view):
    """One line listing the robots DeepGIS knows, nearest to the point in view first."""
    lat = lon = None
    if isinstance(view, dict):
        tgt = view.get("target") if isinstance(view.get("target"), dict) else {}
        lat, lon = _view_num(tgt, "lat"), _view_num(tgt, "lon")
        if lat is None or lon is None:
            lat, lon = _view_num(view, "lat"), _view_num(view, "lon")
    try:
        rows = robots.nearby(lat, lon, include_offline=True, limit=MAX_ROBOTS_IN_PROMPT)
    except Exception:
        return "Robots: the robot list is unavailable right now."
    if not rows:
        return "Robots: none known to DeepGIS."
    return "Robots: " + "; ".join(_robot_phrase(r) for r in rows) + "."


def _rate_limited(user_id, scope="pilot", per_min=None):
    key = f"{scope}-rate:{user_id}:{int(time.time() // 60)}"
    if cache.add(key, 1, timeout=90):
        return False
    try:
        return cache.incr(key) > (per_min or settings.DEEPGIS_PILOT_RATE_PER_MIN)
    except ValueError:
        return False


def call_mcp_tool(name, arguments, timeout, control=False):
    """One stateless MCP tools/call over streamable HTTP; returns the tool result.
    control: on the command-enabled server (superusers' robot commands only)."""
    url, token = ((settings.DEEPGIS_PILOT_CONTROL_MCP_URL, settings.DEEPGIS_PILOT_CONTROL_MCP_TOKEN) if control
                  else (settings.DEEPGIS_PILOT_MCP_URL, settings.DEEPGIS_PILOT_MCP_TOKEN))
    resp = requests.post(
        url,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": arguments}},
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/json, text/event-stream"},
        timeout=timeout,
    )
    resp.raise_for_status()
    # The event-stream reply has no charset, which requests would read as Latin-1
    resp.encoding = "utf-8"
    body = resp.text
    if "text/event-stream" in resp.headers.get("Content-Type", ""):
        body = next((ln[6:] for ln in body.splitlines() if ln.startswith("data: ")), "")
    msg = json.loads(body)
    if "error" in msg:
        raise RuntimeError(msg["error"].get("message", "MCP error"))
    result = msg["result"]
    text = (result.get("content") or [{}])[0].get("text", "")
    if result.get("isError"):
        raise RuntimeError(text or "tool error")
    structured = (result.get("structuredContent") or {}).get("result")
    return structured if structured is not None else json.loads(text)


MODEL_CACHE_KEY = "pilot-model-catalog"
MODEL_CACHE_SEC = 60
CONTROL_CACHE_KEY = "pilot-control-robots"
CONTROL_CACHE_SEC = 60
CONTROL_FAIL_CACHE_SEC = 15


def control_configured():
    return bool(settings.DEEPGIS_PILOT_CONTROL_MCP_URL and settings.DEEPGIS_PILOT_CONTROL_MCP_TOKEN)


def control_robots(user):
    """{callsign: {"type", "aliases"}} of the robots user may command: superusers only, the
    robots the command server says take commands; {} when unconfigured or unreachable."""
    if not (user.is_authenticated and user.is_superuser and control_configured()):
        return {}
    cached = cache.get(CONTROL_CACHE_KEY)
    if cached is not None:
        return cached
    try:
        raw = call_mcp_tool("list_robots", {}, 8, control=True)
        out = {str(r["robot"]): {"type": str(r.get("type") or ""),
                                 "aliases": [str(x).lower() for x in r.get("aliases") or []]}
               for r in raw.get("robots", []) if r.get("commands") and VEHICLE_NAME.fullmatch(str(r.get("robot")))}
    except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        cache.set(CONTROL_CACHE_KEY, {}, CONTROL_FAIL_CACHE_SEC)
        return {}
    cache.set(CONTROL_CACHE_KEY, out, CONTROL_CACHE_SEC)
    return out



def _record_use(request, kind, model, duration, ok):
    """One line per pilot call, for the superuser console. Never raises."""
    try:
        rec = {"t": time.time(), "user": request.user.get_username(),
               "superuser": bool(request.user.is_superuser), "kind": kind,
               "model": model or "", "duration_sec": duration, "ok": bool(ok)}
        dest = "/app/var/ops/llm-usage.jsonl"
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + chr(10))
    except OSError:
        pass


def _model_catalog(refresh=False):
    """The PILOT_MODELS the lab's server offers, Gemma first; backend URLs never reach the browser."""
    if not refresh and (cached := cache.get(MODEL_CACHE_KEY)):
        return cached
    raw = call_mcp_tool("list_models", {}, 10)
    default = str(raw.get("default_model") or "")
    offered = {str(name) for name in raw.get("models", []) if isinstance(name, str)} | {default}
    names = [name for name in PILOT_MODELS if name in offered]
    if default not in names:
        default = next((name for name in names if "gemma" in name.lower()), names[0] if names else "")
    out = {"default_model": default, "models": names}
    cache.set(MODEL_CACHE_KEY, out, MODEL_CACHE_SEC)
    return out


@require_GET
def pilot_models(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login_required",
                             "login_url": "/label/admin/login/"}, status=401)
    if not settings.DEEPGIS_PILOT_MCP_TOKEN:
        return JsonResponse({"error": "The AI pilot is not configured on this server."}, status=503)
    try:
        return JsonResponse(_model_catalog())
    except (requests.RequestException, RuntimeError, ValueError, KeyError) as e:
        return JsonResponse({"error": f"Model list unavailable: {type(e).__name__}"}, status=502)


@require_POST
def pilot_chat(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login_required",
                             "login_url": "/label/admin/login/"}, status=401)
    if not settings.DEEPGIS_PILOT_MCP_TOKEN:
        return JsonResponse({"error": "The AI pilot is not configured on this server."}, status=503)
    try:
        data = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    message = data.get("message") if isinstance(data, dict) else None
    if not isinstance(message, str) or not message.strip():
        return JsonResponse({"error": "Empty message"}, status=400)
    body = data.get("body", "earth")
    if not isinstance(body, str) or body not in BODIES:
        return JsonResponse({"error": "Unknown body"}, status=400)
    model = data.get("model", "")
    if not isinstance(model, str):
        return JsonResponse({"error": "Unknown model"}, status=400)
    model = model.strip()
    if model:
        try:
            if model not in _model_catalog()["models"]:
                return JsonResponse({"error": "Unknown model"}, status=400)
        except (requests.RequestException, RuntimeError, ValueError, KeyError) as e:
            return JsonResponse({"error": f"Model list unavailable: {type(e).__name__}"}, status=502)
    if _rate_limited(request.user.pk):
        return JsonResponse({"error": "Too many requests; wait a minute."}, status=429)

    context = [_describe_view(data.get("view"))]
    if body == "earth" and context[0] and SITUATIONAL_RE.search(message):
        context.append(nearby_places(data.get("view")))
    if body == "earth" and (ROBOT_RE.search(message) or robots.mentions_robot(message)):
        context.append(robots_context(data.get("view")))
    models_line = models_context(data.get("view"), data.get("models"), body)
    if models_line:
        context.append(models_line)
    context.append(available_models_line())
    if body == "earth":
        context.append("Today: " + time.strftime("%Y-%m-%d", time.gmtime()))
    prompt = "".join(ln + "\n" for ln in context if ln) + "User: " + message.strip()[:MAX_MESSAGE_CHARS]
    timeout = settings.DEEPGIS_PILOT_TIMEOUT_SEC
    control = control_robots(request.user) if body == "earth" else {}
    allow_twin = request.user.is_superuser and body in ("earth", "moon")
    if body == "moon" and allow_twin:
        system_prompt, schema = planet_prompt(body) + MOON_TWIN_PROMPT, moon_twin_schema()
    elif body != "earth":
        system_prompt, schema = planet_prompt(body), PLANET_LAYER_SCHEMAS.get(body, PLANET_SCHEMA)
    elif control or request.user.is_superuser:
        system_prompt, schema = SYSTEM_PROMPT + control_prompt(control), CONTROL_SCHEMA
    else:
        system_prompt, schema = SYSTEM_PROMPT, PILOT_SCHEMA
    args = {
        "prompt": prompt,
        "system_prompt": system_prompt,
        "json_schema": schema,
        "history": _clean_history(data.get("history"), body, control),
        "temperature": 0.2,
        "max_tokens": 800,
        "timeout_sec": timeout,
    }
    if model:
        args["model"] = model
    for attempt in range(2):
        try:
            out = call_mcp_tool("ask_robot_llm", args, timeout + 10)
        except (requests.RequestException, RuntimeError, ValueError, KeyError) as e:
            return JsonResponse({"error": f"AI pilot unavailable: {type(e).__name__}"}, status=502)
        plan = out.get("json") if isinstance(out, dict) else None
        if not isinstance(plan, dict):
            return JsonResponse({"error": "The AI pilot returned no plan; try rephrasing."}, status=502)
        reply = plan.get("reply") if isinstance(plan.get("reply"), str) else ""
        actions = clean_actions(plan.get("actions"), body, control, allow_twin=allow_twin,
                                allow_retire=request.user.is_superuser and body == "earth")
        if actions or not PROMISE_RE.search(reply):
            break
    cmap = named_colormap(message) if body == "earth" else None
    min_km = crater_min_km(message) if body == "moon" else None
    crater_model = body == "moon" and CRATER_MODEL.search(message)
    for a in actions:
        if cmap and a["type"] == "show_layer" and a.get("kind") in RASTER_KINDS:
            a["colormap"] = cmap
        if min_km and a["type"] == "show_layer" and a.get("kind") == "craters":
            a["min_km"] = min_km
        if crater_model and a["type"] == "find_objects" and "crater" in a["objects"]:
            a["detector"] = "crater_model"
    view = data.get("view")
    if isinstance(view, dict) and view.get("activity") == "orbiting":
        actions = while_orbiting(actions, goal_check=message.startswith(GOAL_CHECK_PREFIX))
    def _kept(a):
        if a["type"] == "robot_command":
            fields = ROBOT_FIELDS
        elif a["type"] == "create_twin":
            fields = ("type", "vehicle_class", "count", "width_m", "length_m")
        elif a["type"] == "retire_entity":
            fields = ("type", "undo")
        elif a["type"] == "show_layer":
            fields = (*FIELD_ORDER, "min_km")
        elif a["type"] == "find_objects":
            fields = (*FIELD_ORDER, "detector")
        else:
            fields = FIELD_ORDER
        return {k: a[k] for k in fields if k in a}
    actions = [_kept(a) for a in actions]
    _record_use(request, "chat", out.get("model", ""), out.get("duration_sec"), True)
    return JsonResponse({
        "reply": reply.strip()[:1000],
        "actions": actions,
        "model": out.get("model", ""),
        "duration_sec": out.get("duration_sec"),
    })


# robot_command, confirmed in the chat: one dreams_mcp command tool on the command server
ROBOT_COMMAND_RATE_PER_MIN = 6
ROBOT_COMMAND_TIMEOUT_SEC = 150  # instruct waits up to 120 s for the robot LLM to plan
ROBOT_RESULT_KEYS = ("accepted", "verified", "result", "message", "plan", "steps", "llm_summary")
ROBOT_COMMAND_LOG = "/app/var/ops/robot-commands.jsonl"


def _record_command(request, cmd, dry_run, ok, result):
    """One line per command sent from DeepGIS, for the superuser console. Never raises."""
    try:
        rec = {"t": time.time(), "user": request.user.get_username(), "dry_run": dry_run, "ok": ok,
               **cmd, "accepted": result.get("accepted"), "result": result.get("result"),
               "message": str(result.get("message") or result.get("error") or "")[:300]}
        os.makedirs(os.path.dirname(ROBOT_COMMAND_LOG), exist_ok=True)
        with open(ROBOT_COMMAND_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + chr(10))
    except OSError:
        pass


def _short(v, limit=4000):
    """A tool result field small enough for the browser."""
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v[:limit] if isinstance(v, str) else v
    text = json.dumps(v, default=str)
    return v if len(text) <= limit else text[:limit]


@require_POST
def pilot_robot_command(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login_required", "login_url": "/label/admin/login/"}, status=401)
    if not request.user.is_superuser:
        return JsonResponse({"error": "Robot commands are for superusers."}, status=403)
    if not control_configured():
        return JsonResponse({"error": "Robot commands are not configured on this server."}, status=503)
    try:
        data = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    control = control_robots(request.user)
    if not control:
        return JsonResponse({"error": "The robot command server is unavailable."}, status=502)
    cmd = clean_robot_command(data, control)
    if not cmd:
        return JsonResponse({"error": "Unknown robot or command."}, status=400)
    dry_run = data.get("dry_run") is True and cmd["command"] == "instruct"
    if _rate_limited(request.user.pk, "robot", ROBOT_COMMAND_RATE_PER_MIN):
        return JsonResponse({"error": "Too many robot commands; wait a minute."}, status=429)

    user = request.user.get_username()
    who = f"deepgis:{user}"
    if cmd["command"] == "instruct":
        tool, args = "instruct", {"text": cmd["instruction"], "dry_run": dry_run, "wait_sec": 0}
    else:
        reason = f"DeepGIS AI Pilot ({user})" + (f": {cmd['instruction']}" if "instruction" in cmd else "")
        tool = "return_home_and_land" if cmd["command"] == "return_home" else "land_in_place"
        args = {"reason": reason}
    args.update(robot=cmd["vehicle"], requested_by=who)
    try:
        out = call_mcp_tool(tool, args, ROBOT_COMMAND_TIMEOUT_SEC, control=True)
    except (requests.RequestException, RuntimeError, ValueError, KeyError) as e:
        if isinstance(e, requests.Timeout):
            err = {"error": "No answer from the robot command server in time; the command may still "
                            "have reached the robot, so check it before sending again."}
        else:
            err = {"error": f"Command failed: {type(e).__name__}: {str(e)[:200]}"}
        _record_command(request, cmd, dry_run, False, err)
        return JsonResponse(err, status=502)
    out = out if isinstance(out, dict) else {}
    _record_command(request, cmd, dry_run, True, out)
    return JsonResponse({**cmd, "dry_run": dry_run,
                         **{k: _short(out[k]) for k in ROBOT_RESULT_KEYS if k in out}})


# describe_view: the page posts one frame of the Cesium canvas and the lab's
# (vision-capable) model lists what it sees, through dreams_mcp's describe_image.
DESCRIBE_RATE_PER_MIN = 6
MAX_IMAGE_CHARS = 3_000_000  # base64; the page sends a JPEG of at most 1280 px a side
IMAGE_DATA_URL = re.compile(r"data:image/(?:jpeg|png);base64,([A-Za-z0-9+/]+=*)")
MAX_OBSERVATIONS = 12
DESCRIBE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "observations": {"type": "array", "maxItems": MAX_OBSERVATIONS, "items": {"type": "string"}},
    },
    "required": ["summary", "observations"],
}
VISION_PROMPT = """You are the eyes of the AI pilot in the DeepGIS viewer. The image is one frame from a virtual camera flying over a 3D globe of {body}, rendered by Cesium from {imagery} draped over the terrain. Describe only what is actually visible in it.
- observations: 4 to 10 short sentences, each about one thing you see and where it is in the frame (left, centre, upper right, foreground, near the horizon). Cover landforms and terrain (craters, ridges, mountains, valleys, channels, dunes, plains, cliffs), surface colour, brightness and texture, shadows and lighting{earth_things}. Mention colour maps, markers, labels or lines drawn on the globe, and black sky or the edge of the globe if visible.
- Say how sure you are when unsure ("possibly a small crater"). Do not invent names, sizes, ages or other facts you cannot see; name a feature only if a label in the image shows it or it fits a place listed in the location context (then say so, e.g. "an earthen dam, likely Pleasant Valley Dam per the map").
- If blurry, low-resolution or missing imagery tiles dominate the frame, say so once.
- summary: one or two sentences on the scene as a whole; if the location context names the main feature and it fits what you see, name it here and answer the user's question."""


GOAL_SCHEMA = {
    "type": "object",
    "properties": {
        "met": {"type": "boolean"},
        "seen": {"type": "string"},
        "suggestion": {"type": "string"},
    },
    "required": ["met", "seen", "suggestion"],
}
GOAL_PROMPT = """You check one camera frame for the AI pilot in the DeepGIS viewer: {what}. The request gives the camera's telemetry and the goal the user set for the view.
- met: true only if the goal clearly holds in this frame; when unsure, false.
- seen: one sentence on what the frame shows that bears on the goal: what of it is in view, where in the frame and how much, or what hides it.
- suggestion: if not met, one short change of the camera most likely to meet it, in words of height, distance, tilt or direction ("climb higher and look down more", "move closer", "widen the orbit", "turn left"); empty if met.
Judge only what is visible. Missing or blurry imagery tiles do not meet a goal."""


def vision_prompt(body):
    earth = body == "earth"
    return VISION_PROMPT.format(
        body=BODIES[body], imagery="satellite and aerial imagery" if earth else "orbiter imagery",
        earth_things=", and also water, vegetation, fields, roads, buildings and clouds" if earth else "")


# A field robot's frame is a photograph, and it may come with instrument readings taken at
# the same moment (views/vehicles.py products). The model gets them as text beside the image.
ROBOT_VISION_PROMPT = """You are the eyes of the AI pilot in the DeepGIS viewer. The image is a real photograph from a camera on a field robot, taken moments ago. Describe only what is actually visible in it and what the instrument readings in the request support.
- observations: 4 to 10 short sentences, each about one thing and where it is in the frame (left, centre, upper right, foreground, background). Cover the ground surface and whether a rover could drive over it, obstacles, vegetation, structures, people, vehicles, sky and lighting, and image problems such as glare, blur or overexposure.
- If the request lists instrument readings, use one or two observations to relate them to the picture: say what lies in the patch the spectrometer looks at and at the laser's range, and whether the instrument's notes agree with what that part of the image shows (for example green plants in the patch and a red-edge step). If they disagree, say so. The band ratios are of raw counts, so their scale is that instrument's own: never judge them by NDVI or other reflectance thresholds (a ratio near zero does not mean bare ground); take what they mean from the instrument's notes. The spectrometer averages everything in a wide patch, so never attribute its reading to one small object, and never state a number the request does not give.
- Say how sure you are when unsure. Do not invent names, sizes, species, materials or other facts you cannot see; name a place only if the location context lists it and it fits what you see.
- summary: one or two sentences on the scene as a whole, answering the user's question if there is one."""
SPECTRUM_INDEX_NAMES = {
    "nir_red": "NIR/red index (780-800 against 650-680 nm, -1 to +1)",
    "red_edge": "red-edge ratio (740-750 over 670-685 nm)",
    "blue_red": "blue/red ratio (450-480 over 650-680 nm)",
    "green_red": "green/red ratio (540-570 over 650-680 nm)",
    "o2a": "oxygen band at 761 nm relative to its shoulders (about 0.4 to 0.5 in daylight)",
}


def _ratio(key, v):
    v = round(v, 2) + 0.0  # so that a tiny negative is not printed as "-0.00"
    return f"{SPECTRUM_INDEX_NAMES[key]} = {v:+.2f}" if key == "nir_red" else f"{SPECTRUM_INDEX_NAMES[key]} = {v:.2f}"


def spectrum_lines(product):
    """Prompt lines for a vehicle's spectrum product (robots.live_product), newest facts only."""
    d = product["data"]
    fp, laser, lines = d.get("footprint") or {}, d.get("laser") or {}, []
    where = "the centre of the image"
    if "u" in fp and "v" in fp:
        where = f"a point {fp['u'] * 100:.0f}% from the left and {fp['v'] * 100:.0f}% from the top of the image"
    text = (f"Instrument readings taken with this frame ({product['age_sec']:.0f} s ago). A point spectrometer "
            f"({d['wl0']:.0f}-{d['wl0'] + d['dwl'] * len(d['counts']):.0f} nm, raw counts, not calibrated to "
            f"reflectance) looks along the camera axis at about {where}. It has no fore-optic")
    if "fov_deg" in fp:
        text += f", so it averages everything within a cone about {fp['fov_deg']:.0f} degrees wide"
    if "diameter_m" in fp and "range_m" in laser:
        text += f": a patch about {fp['diameter_m']:.1f} m across at the laser's range"
    if "frac_w" in fp:
        text += f", about {min(fp['frac_w'], 1.0) * 100:.0f}% of the image width"
    lines.append(text + ". The boresight is approximate.")
    if "range_m" in laser:
        text = f"Laser range to the surface at that point: {laser['range_m']:.1f} m"
        if "min_m" in laser and "max_m" in laser and laser["max_m"] - laser["min_m"] > 0.1 * laser["range_m"]:
            text += f" (between {laser['min_m']:.1f} and {laser['max_m']:.1f} m during the reading)"
        lines.append(text + ".")
    elif laser:
        lines.append("The laser ranger got no return from that point (beyond its range, or open sky).")
    acq = d.get("acquisition") or {}
    if acq.get("auto") and "integration_ms" in d:
        scans = int(acq.get("scans", 1))
        lines.append(f"The rover set the exposure for this reading itself: {scans} scan{'s' if scans != 1 else ''} "
                     f"of {d['integration_ms']:g} ms each (the brighter the patch, the shorter the scan it needs).")
    if d["notes"]:
        lines.append("The instrument's own notes on this reading: " + " ".join(d["notes"]))
    ratios = [_ratio(k, d["indices"][k]) for k in robots.SPECTRUM_INDICES if k in d["indices"]]
    if ratios:
        lines.append("Its band ratios, of raw counts (the scale is this instrument's own, not that of NDVI or "
                     "other reflectance indices; the notes say what they mean): " + "; ".join(ratios) + ".")
    elif d.get("clipped_pct", 0) > 0:
        lines.append("No band ratios: the detector clipped in the bands they need.")
    return lines


def field_robot_context(vid):
    """(prompt lines, instruments read) for the camera frame of a live field robot;
    ([], []) for anything else, including the simulated twins."""
    if not isinstance(vid, str):
        return [], []
    try:
        pose = next((p for p in robots.live_poses() if p["id"] == vid), None)
        robot = robots.enrich(pose) if pose else None
    except Exception:
        return [], []
    if not robot or robot.get("kind") != "field":
        return [], []
    what = PLATFORM_NAMES.get(robots.PLATFORM_ALIASES.get(robot.get("platform"), robot.get("platform")), "robot")
    text = (f"This image is a real photograph from the onboard camera of {robot['name']}, a field {what}"
            + (f" at {robot['site']}" if robot.get("site") else "") + ", not the globe and not a simulation")
    if robot.get("frame"):
        text += f"; it was taken about {robot['frame']['age_sec']:.0f} s ago"
    lines, used = [text + ". Describe it as that camera's view."], ["camera"]
    product = robots.live_product(vid, "spectrum")
    if product:
        lines += spectrum_lines(product)
        used.append("spectrometer")
        if "range_m" in (product["data"].get("laser") or {}):
            used.append("laser range")
    return lines, used


def _image_b64(image):
    """Plain base64 of a JPEG or PNG data URL from the page; None if it is not one."""
    if not isinstance(image, str) or len(image) > MAX_IMAGE_CHARS:
        return None
    m = IMAGE_DATA_URL.fullmatch(image)
    if not m:
        return None
    try:
        head = base64.b64decode(m.group(1)[:16])
    except ValueError:
        return None
    return m.group(1) if head.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")) else None


@require_POST
def pilot_describe(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login_required",
                             "login_url": "/label/admin/login/"}, status=401)
    if not settings.DEEPGIS_PILOT_MCP_TOKEN:
        return JsonResponse({"error": "The AI pilot is not configured on this server."}, status=503)
    try:
        data = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    body = data.get("body", "earth")
    if not isinstance(body, str) or body not in BODIES:
        return JsonResponse({"error": "Unknown body"}, status=400)
    image = _image_b64(data.get("image"))
    if not image:
        return JsonResponse({"error": "image must be a JPEG or PNG data URL under 3 MB"}, status=400)
    if _rate_limited(request.user.pk, "pilot-describe", DESCRIBE_RATE_PER_MIN):
        return JsonResponse({"error": "Too many view analyses; wait a minute."}, status=429)

    lines = [_describe_view(data.get("view"))]
    system, instruments = vision_prompt(body), []
    if data.get("source") == "vehicle_camera":
        robot_lines, instruments = field_robot_context(data.get("vehicle"))
        if robot_lines:
            system = ROBOT_VISION_PROMPT
            lines += robot_lines
        else:
            lines.append("This image is the followed vehicle's own onboard camera, a simulated camera in "
                         "its Gazebo digital twin, not the globe: describe it as that camera's view.")
    goal = data.get("goal")
    goal = " ".join(goal.split())[:MAX_GOAL_CHARS] if isinstance(goal, str) else ""
    if goal:
        # check_view: does the frame meet the goal? (the robot instruments are not needed)
        what = ("a real photograph from the camera on a field robot" if system == ROBOT_VISION_PROMPT
                else f"a virtual camera flying over a 3D globe of {BODIES[body]}, rendered by Cesium")
        system = GOAL_PROMPT.format(what=what)
        lines = [lines[0], f"Goal for the view: {goal}", "Does this frame meet the goal?"]
    else:
        if body == "earth" and lines[0]:
            lines.append(nearby_places(data.get("view")))
        question = data.get("question")
        if isinstance(question, str) and question.strip():
            lines.append("The user asked: " + question.strip()[:MAX_MESSAGE_CHARS])
        lines.append("List what you observe in this image.")
    timeout = settings.DEEPGIS_PILOT_TIMEOUT_SEC
    args = {
        "image": image,
        "prompt": "\n".join(ln for ln in lines if ln),
        "system_prompt": system,
        "json_schema": GOAL_SCHEMA if goal else DESCRIBE_SCHEMA,
        "temperature": 0.1 if goal else 0.2,
        "max_tokens": 300 if goal else 900,
        "timeout_sec": timeout,
    }
    try:
        out = call_mcp_tool("describe_image", args, timeout + 10)
    except (requests.RequestException, RuntimeError, ValueError, KeyError) as e:
        return JsonResponse({"error": f"AI pilot unavailable: {type(e).__name__}"}, status=502)
    seen = out.get("json") if isinstance(out, dict) else None
    if not isinstance(seen, dict):
        return JsonResponse({"error": "The AI pilot could not read the view; try again."}, status=502)
    if goal:
        _record_use(request, "check", out.get("model", ""), out.get("duration_sec"), True)
        text = lambda k, n: seen[k].strip()[:n] if isinstance(seen.get(k), str) else ""  # noqa: E731
        return JsonResponse({
            "met": seen.get("met") is True,
            "seen": text("seen", 300),
            "suggestion": text("suggestion", 200),
            "model": out.get("model", ""),
            "duration_sec": out.get("duration_sec"),
        })
    summary = seen.get("summary") if isinstance(seen.get("summary"), str) else ""
    observations = [o.strip()[:300] for o in seen.get("observations") or []
                    if isinstance(o, str) and o.strip()][:MAX_OBSERVATIONS]
    _record_use(request, "describe", out.get("model", ""), out.get("duration_sec"), True)
    return JsonResponse({
        "summary": summary.strip()[:600],
        "observations": observations,
        "instruments": instruments,
        "model": out.get("model", ""),
        "duration_sec": out.get("duration_sec"),
    })


# trait_map: the page posts the statistics scene_store's world/trait_map measured, and the model
# assesses them. Only known numeric fields reach the prompt; it is written here, not by the page.
TRAIT_UNITS = {"area": "m²", "confidence": "probability", "p_exists": "probability"}
TRAIT_STAT_KEYS = ("n", "mean", "sd", "cv", "median", "p10", "p90", "min", "max", "geo_mean", "log10_sd")
TRAIT_GP_KEYS = ("n", "lengthscale_m", "signal_sd", "noise_sd", "noise_share", "prior_median",
                 "mean_explained", "map_range")
TRAIT_CATEGORY = re.compile(r"[a-z_]{1,40}")
MAX_TRAIT_CATEGORIES = 12
ASSESS_SCHEMA = {"type": "object", "properties": {"assessment": {"type": "string"}}, "required": ["assessment"]}
ASSESS_PROMPT = """You are a spatial statistician reading measurements from DeepGIS's world model: objects \
segmented by SAM 3 from a top-down map capture and fused over time, in one area of about half a kilometre.
For the trait given, assess each category's mean and spread in 3 to 6 plain sentences: whether the typical \
value is plausible for that kind of object, what the spread (sd, cv, p10 to p90; for areas the log10 sd, a \
factor of 10^sd either way) says, likely outliers or mis-segmentations (e.g. a "house" larger than a few \
thousand m², slivers of a few m²), and how far small samples (n under about 20) can be trusted.
If a Gaussian-process fit is given: lengthscale_m is how far apart objects still tend to be alike; \
noise_share near 1 means the trait varies mostly from object to object rather than as a smooth spatial \
pattern, so the map shows little real structure; mean_explained is how much of the area the data constrain.
Use only the numbers given. Do not repeat the whole table; quote at most a few numbers. No headings or lists."""


def _trait_numbers(src, keys):
    out = {}
    for k in keys:
        v = src.get(k) if isinstance(src, dict) else None
        if isinstance(v, list) and len(v) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                                       and math.isfinite(x) for x in v):
            out[k] = [float(f"{x:.4g}") for x in v]
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            out[k] = int(v) if k == "n" else float(f"{v:.4g}")
    return out


def assess_trait_prompt(data):
    """The user prompt for one trait_map assessment, or None if the request is malformed."""
    trait = data.get("trait")
    if trait not in TRAIT_UNITS:
        return None
    target = data.get("category")
    target = target if isinstance(target, str) and TRAIT_CATEGORY.fullmatch(target) else ""
    lines = [f"Trait: {trait} ({TRAIT_UNITS[trait]})" + (f"; mapped category: {target}" if target else "")]
    rows = data.get("categories")
    for c in (rows if isinstance(rows, list) else [])[:MAX_TRAIT_CATEGORIES]:
        name = c.get("category") if isinstance(c, dict) else None
        stats = _trait_numbers(c.get("stats") if isinstance(c, dict) else None, TRAIT_STAT_KEYS)
        if isinstance(name, str) and TRAIT_CATEGORY.fullmatch(name) and stats.get("n"):
            lines.append(f"{name}: " + ", ".join(f"{k} {v}" for k, v in stats.items()))
    if len(lines) == 1:
        return None
    gp = _trait_numbers(data.get("gp"), TRAIT_GP_KEYS)
    if gp:
        lines.append("Gaussian-process fit of the mapped category (Matern 5/2 + noise on "
                     + ("log10 area" if trait == "area" else "logit") + "): "
                     + ", ".join(f"{k} {v}" for k, v in gp.items()))
    return "\n".join(lines)


@require_POST
def pilot_assess(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login_required",
                             "login_url": "/label/admin/login/"}, status=401)
    if not settings.DEEPGIS_PILOT_MCP_TOKEN:
        return JsonResponse({"error": "The AI pilot is not configured on this server."}, status=503)
    try:
        data = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    prompt = assess_trait_prompt(data) if isinstance(data, dict) else None
    if not prompt:
        return JsonResponse({"error": "trait and categories with statistics are required"}, status=400)
    if _rate_limited(request.user.pk, "pilot-assess"):
        return JsonResponse({"error": "Too many requests; wait a minute."}, status=429)
    timeout = settings.DEEPGIS_PILOT_TIMEOUT_SEC
    args = {"prompt": prompt, "system_prompt": ASSESS_PROMPT, "json_schema": ASSESS_SCHEMA,
            "temperature": 0.2, "max_tokens": 600, "timeout_sec": timeout}
    model = data.get("model")
    if isinstance(model, str) and model.strip():
        try:
            if model.strip() in _model_catalog()["models"]:
                args["model"] = model.strip()
        except (requests.RequestException, RuntimeError, ValueError, KeyError):
            pass
    try:
        out = call_mcp_tool("ask_robot_llm", args, timeout + 10)
    except (requests.RequestException, RuntimeError, ValueError, KeyError) as e:
        return JsonResponse({"error": f"AI pilot unavailable: {type(e).__name__}"}, status=502)
    got = out.get("json") if isinstance(out, dict) else None
    text = got.get("assessment") if isinstance(got, dict) else None
    if not isinstance(text, str) or not text.strip():
        return JsonResponse({"error": "The AI pilot returned no assessment."}, status=502)
    _record_use(request, "assess", out.get("model", ""), out.get("duration_sec"), True)
    return JsonResponse({"assessment": text.strip()[:1500], "model": out.get("model", ""),
                         "duration_sec": out.get("duration_sec")})


# Gridded sea data for the sea_temp and chlorophyll layers, from NOAA ERDDAP servers,
# which send no CORS headers, so the page cannot read them itself.
# res is the grid spacing in degrees; lat_desc grids store latitude north to south.
OCEAN_DATASETS = {
    "sea_temp": {"url": "https://coastwatch.pfeg.noaa.gov/erddap/griddap/jplMURSST41",
                 "var": "analysed_sst", "res": 0.01, "altitude": False, "lat_desc": False},
    "chlorophyll": {"url": "https://coastwatch.noaa.gov/erddap/griddap/noaacwNPPN20S3ASCIDINEOF2kmDaily",
                    "var": "chlor_a", "res": 0.02, "altitude": True, "lat_desc": True},
}
OCEAN_MAX_SPAN_DEG = 10.0
OCEAN_MAX_CELLS = 160  # per side; coarser areas are subsampled
OCEAN_RATE_PER_MIN = 20
OCEAN_CACHE_SEC = 3 * 3600


def ocean_query(ds, south, north, west, east):
    """ERDDAP griddap query for the latest day over the box, subsampled to OCEAN_MAX_CELLS."""
    stride = max(1, math.ceil(max(north - south, east - west) / ds["res"] / OCEAN_MAX_CELLS))
    lat = f"({north}):{stride}:({south})" if ds["lat_desc"] else f"({south}):{stride}:({north})"
    q = f"{ds['var']}[(last)]" + ("[(0.0)]" if ds["altitude"] else "") + f"[{lat}][({west}):{stride}:({east})]"
    return f"{ds['url']}.json?{quote(q, safe='():')}", stride


def ocean_grid(rows):
    """ERDDAP JSON rows (time, [altitude], lat, lon, value) as a grid with rows south to north."""
    lats = sorted({r[-3] for r in rows})
    lons = sorted({r[-2] for r in rows})
    li, lj = {v: i for i, v in enumerate(lats)}, {v: j for j, v in enumerate(lons)}
    values = [[None] * len(lons) for _ in lats]
    for r in rows:
        v = r[-1]
        if isinstance(v, (int, float)) and math.isfinite(v):
            values[li[r[-3]]][lj[r[-2]]] = round(v, 3)
    return lats, lons, values


@require_GET
def pilot_ocean(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login_required", "login_url": "/label/admin/login/"}, status=401)
    kind = request.GET.get("kind")
    ds = OCEAN_DATASETS.get(kind)
    if not ds:
        return JsonResponse({"error": "Unknown sea layer"}, status=400)
    try:
        south, north, west, east = (round(float(request.GET[k]), 2) for k in ("south", "north", "west", "east"))
    except (KeyError, ValueError):
        return JsonResponse({"error": "south, north, west and east are required"}, status=400)
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180
            and north - south <= OCEAN_MAX_SPAN_DEG and east - west <= OCEAN_MAX_SPAN_DEG):
        return JsonResponse({"error": f"The area must be within {OCEAN_MAX_SPAN_DEG:g} degrees on each side"}, status=400)

    key = f"pilot-ocean:{kind}:{south}:{north}:{west}:{east}"
    cached = cache.get(key)
    if cached:
        return JsonResponse(cached)
    if _rate_limited(request.user.pk, "pilot-ocean", OCEAN_RATE_PER_MIN):
        return JsonResponse({"error": "Too many requests; wait a minute."}, status=429)
    url, stride = ocean_query(ds, south, north, west, east)
    try:
        for attempt in range(2):
            # ERDDAP servers are busy now and then; a server error or timeout gets one retry
            try:
                resp = requests.get(url, timeout=30)
            except (requests.ConnectionError, requests.Timeout):
                if attempt:
                    raise
                continue
            if resp.status_code < 500 or attempt:
                break
        if resp.status_code >= 400:
            return JsonResponse({"error": f"NOAA ERDDAP returned HTTP {resp.status_code}"}, status=502)
        rows = resp.json()["table"]["rows"]
        lats, lons, values = ocean_grid(rows)
        when = rows[0][0]
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as e:
        return JsonResponse({"error": f"NOAA ERDDAP is unavailable right now ({type(e).__name__})"}, status=502)
    out = {"time": when, "lat": lats, "lon": lons, "values": values,
           "res": ds["res"] * stride, "dataset": ds["url"].rsplit("/", 1)[1]}
    cache.set(key, out, OCEAN_CACHE_SEC)
    return JsonResponse(out)


# Lidar and drone terrain models from OpenTopography for the lidar_dem layer, pulled to
# this server once as cloud-optimised GeoTIFFs (scripts/topo_pull.py, files in data/topo/,
# not in git). Keys are the file stems; when surveys tie on coverage the finer, newer wins.
TOPO_DIR = os.path.join(settings.BASE_DIR, "data", "topo")
TOPO_DATASETS = {
    "CA19_Scott_hh": {"name": "Topography of Normal Faults in the Volcanic Tablelands, CA 2019", "year": 2019,
                      "product": "drone surface model (includes shrubs and boulders)", "collected": "April 2019",
                      "source_res": "4.6 cm, stored at 0.5 m", "doi": "10.5069/G97S7KXT"},
    "CA18_Scott_hh": {"name": "Topography of Normal Faults in the Volcanic Tablelands, CA 2018", "year": 2018,
                      "product": "drone surface model (includes shrubs and boulders)", "collected": "March 2018",
                      "source_res": "10 cm, stored at 0.5 m", "doi": "10.5069/G9SF2TC5"},
    "CA14_Delano_be": {"name": "Volcanic Tablelands in Bishop, California", "year": 2014,
                       "product": "airborne lidar bare-earth model", "collected": "October 2014",
                       "source_res": "0.5 m", "doi": "10.5069/G9RJ4GCH"},
    "CA12_Lifton_be": {"name": "White Mountain Fault Zone, Owens Valley, CA", "year": 2012,
                       "product": "airborne lidar bare-earth model", "collected": "July 2012",
                       "source_res": "1 m", "doi": "10.5069/G9FF3Q99"},
    "CA09_Whelley_be": {"name": "Bishop, CA: Morphological characteristics of the Bishop Tuff", "year": 2010,
                        "product": "airborne lidar bare-earth model", "collected": "September 2010",
                        "source_res": "1 m", "doi": "10.5069/G9J1012J"},
}
TOPO_RADIUS_M = (50.0, 10000.0)
TOPO_MAX_PX = 768  # per side of the returned image
TOPO_NEAR_M = 30000.0  # a request this close to a survey moves onto it
TOPO_RATE_PER_MIN = 20
TOPO_CACHE_SEC = 24 * 3600
TOPO_NODATA = -9999.0
TOPO_SLOPE_MAX = 60.0  # degrees at blue 255
_topo_index = {}


# This GDAL build has no numpy bridge (ReadAsArray), so bands go through raw buffers
def _band(ds, k=1):
    raw = ds.GetRasterBand(k).ReadRaster(buf_type=gdal.GDT_Float32)
    return np.frombuffer(raw, np.float32).reshape(ds.RasterYSize, ds.RasterXSize)


def _wgs84():
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def topo_index():
    """{stem: dataset} for the pulled files, with native resolution, projected box and lon/lat bounds."""
    out = {}
    for stem, meta in TOPO_DATASETS.items():
        path = os.path.join(TOPO_DIR, stem + ".tif")
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        hit = _topo_index.get(stem)
        if not hit or hit["mtime"] != mtime or hit["path"] != path:
            src = gdal.Open(path)
            gt, w, h = src.GetGeoTransform(), src.RasterXSize, src.RasterYSize
            srs = src.GetSpatialRef()
            box = (gt[0], gt[3] + gt[5] * h, gt[0] + gt[1] * w, gt[3])
            to_ll = osr.CoordinateTransformation(srs, _wgs84())
            corners = [to_ll.TransformPoint(x, y)[:2] for x in box[0::2] for y in box[1::2]]
            hit = _topo_index[stem] = {
                **meta, "id": stem, "path": path, "mtime": mtime, "res": gt[1], "wkt": srs.ExportToWkt(), "box": box,
                "bounds": [round(f(c[k] for c in corners), 5) for f, k in ((min, 0), (min, 1), (max, 0), (max, 1))]}
        out[stem] = hit
    return out


def _transform(info, to_projected):
    srs = osr.SpatialReference(wkt=info["wkt"])
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return osr.CoordinateTransformation(*((_wgs84(), srs) if to_projected else (srs, _wgs84())))


def _topo_warp(info, x, y, r, res=None, size=None):
    """The square of half-width r around projected (x, y), read from the file's overviews as needed."""
    opts = {"xRes": res, "yRes": res} if res else {"width": size, "height": size}
    coarser = (res or 2 * r / size) > info["res"] * 1.01
    return gdal.Warp("", info["path"], format="MEM", outputBounds=(x - r, y - r, x + r, y + r),
                     dstNodata=TOPO_NODATA, outputType=gdal.GDT_Float32,
                     resampleAlg="average" if coarser else "bilinear", **opts)


def pick_topo(index, lon, lat, r):
    """(dataset, x, y, coverage, other names) for the survey covering most of the circle's square, or None."""
    found = []
    for info in index.values():
        x, y = _transform(info, True).TransformPoint(lon, lat)[:2]
        bx = info["box"]
        if x + r < bx[0] or x - r > bx[2] or y + r < bx[1] or y - r > bx[3]:
            continue
        cover = float((_band(_topo_warp(info, x, y, r, size=48)) != TOPO_NODATA).mean())
        if cover >= 0.02:
            found.append(((round(cover, 1), -info["res"], info["year"]), info, x, y, cover))
    if not found:
        return None
    found.sort(key=lambda f: f[0], reverse=True)
    _, info, x, y, cover = found[0]
    return info, x, y, cover, [f[1]["name"] for f in found[1:]]


def nearest_topo(index, lon, lat, r):
    """(distance_m, lon, lat) of the nearest centre whose circle is mostly surveyed ground, or None."""
    best = None
    for info in index.values():
        x, y = _transform(info, True).TransformPoint(lon, lat)[:2]
        bx = info["box"]
        cell = max(bx[2] - bx[0], bx[3] - bx[1]) / 128
        src = gdal.Warp("", info["path"], format="MEM", outputBounds=bx, xRes=cell, yRes=cell,
                        dstNodata=TOPO_NODATA, resampleAlg="average")
        gt = src.GetGeoTransform()
        valid = (_band(src) != TOPO_NODATA).astype(np.float64)
        if not valid.any():
            continue
        # Share of surveyed cells in the (2k+1)-cell square around each cell, by summed-area table
        k = int(round(r / cell))
        n = 2 * k + 1
        c = np.pad(np.pad(valid, k).cumsum(0).cumsum(1), ((1, 0), (1, 0)))
        share = (c[n:, n:] - c[:-n, n:] - c[n:, :-n] + c[:-n, :-n]) / (n * n)
        rows, cols = np.nonzero((valid > 0) & (share >= min(0.6, share.max() * 0.9)))
        cx, cy = gt[0] + (cols + 0.5) * gt[1], gt[3] + (rows + 0.5) * gt[5]
        d2 = (cx - x) ** 2 + (cy - y) ** 2
        i = int(d2.argmin())
        if best is None or d2[i] < best[0]:
            best = (float(d2[i]), info, float(cx[i]), float(cy[i]))
    if best is None:
        return None
    lon2, lat2 = _transform(best[1], False).TransformPoint(best[2], best[3])[:2]
    return math.sqrt(best[0]), lon2, lat2


def _png_data_url(ds):
    path = f"/vsimem/pilot-topo-{uuid.uuid4().hex}.png"
    gdal.Translate(path, ds, format="PNG")
    try:
        f = gdal.VSIFOpenL(path, "rb")
        gdal.VSIFSeekL(f, 0, 2)
        size = gdal.VSIFTellL(f)
        gdal.VSIFSeekL(f, 0, 0)
        data = gdal.VSIFReadL(1, size, f)
        gdal.VSIFCloseL(f)
    finally:
        gdal.Unlink(path)
    return "data:image/png;base64," + base64.b64encode(data).decode()


def topo_render(info, x, y, r):
    """Shaded-relief image and figures for the circle of radius r around projected (x, y).

    The PNG packs, per pixel, height (red, over the elev range), multidirectional
    hillshade (green), slope (blue, 0 to TOPO_SLOPE_MAX degrees) and coverage (alpha),
    so the page can colour it with any colour map.
    """
    res = max(info["res"], 2 * r / TOPO_MAX_PX)
    src = _topo_warp(info, x, y, r, res=res)
    elev = _band(src)
    valid = elev != TOPO_NODATA
    shade = _band(gdal.DEMProcessing("", src, "hillshade", format="MEM", multiDirectional=True, computeEdges=True))
    slope = _band(gdal.DEMProcessing("", src, "slope", format="MEM", computeEdges=True))

    gt = src.GetGeoTransform()
    rows, cols = np.indices(elev.shape)
    dx, dy = gt[0] + (cols + 0.5) * gt[1] - x, gt[3] + (rows + 0.5) * gt[5] - y
    circle = dx ** 2 + dy ** 2 <= r * r
    inside = valid & circle
    if inside.sum() < 10:
        return None
    e = elev[inside]
    s = slope[inside & (slope >= 0)]
    p1, p2, p50, p98, p99 = (float(v) for v in np.percentile(e, [1, 2, 50, 98, 99]))
    ci, cj = int(np.abs(dy[:, 0]).argmin()), int(np.abs(dx[0]).argmin())
    stats = {
        "min": float(e.min()), "max": float(e.max()), "p2": p2, "p98": p98, "median": p50,
        "centre": float(elev[ci, cj]) if valid[ci, cj] else None,
        "centre_slope": float(slope[ci, cj]) if valid[ci, cj] and slope[ci, cj] >= 0 else None,
        "slope_median": float(np.median(s)) if s.size else None,
        "steep_share": float((s > 30).mean()) if s.size else None,
        "coverage": float(inside.sum() / circle.sum()),
    }
    stats = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in stats.items()}

    lo, hi = p1, max(p99, p1 + 1.0)
    bands = [np.clip((elev - lo) / (hi - lo) * 255, 0, 255), shade,
             np.clip(slope / TOPO_SLOPE_MAX * 255, 0, 255), valid * 255.0]
    rgba = gdal.GetDriverByName("MEM").Create("", elev.shape[1], elev.shape[0], 4, gdal.GDT_Byte)
    rgba.SetGeoTransform(gt)
    rgba.SetProjection(src.GetProjection())
    for k, band in enumerate(bands):
        rgba.GetRasterBand(k + 1).WriteRaster(0, 0, elev.shape[1], elev.shape[0],
                                              np.where(valid, band, 0).round().astype(np.uint8).tobytes())
    rgba.GetRasterBand(4).SetColorInterpretation(gdal.GCI_AlphaBand)
    # Square pixels in lon/lat so the page can drape the image on a rectangle
    ll = gdal.Warp("", rgba, format="MEM", dstSRS="EPSG:4326", width=elev.shape[1], height=elev.shape[0],
                   resampleAlg="near", srcAlpha=True, dstAlpha=True)
    lgt = ll.GetGeoTransform()
    bounds = [lgt[0], lgt[3] + lgt[5] * ll.RasterYSize, lgt[0] + lgt[1] * ll.RasterXSize, lgt[3]]
    return {"png": _png_data_url(ll), "bounds": [round(v, 7) for v in bounds], "res_m": round(res, 2),
            "elev": [round(lo, 2), round(hi, 2)], "slope_max": TOPO_SLOPE_MAX, "stats": stats}


def _topo_public(info):
    return {k: info[k] for k in ("id", "name", "product", "collected", "source_res", "doi", "bounds")}


@require_GET
def pilot_topo(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login_required", "login_url": "/label/admin/login/"}, status=401)
    with gdal.ExceptionMgr(useExceptions=True):
        try:
            index = topo_index()
        except RuntimeError as e:
            return JsonResponse({"error": f"The stored terrain models cannot be read ({e})"}, status=500)
        if request.GET.get("list"):
            return JsonResponse({"datasets": [_topo_public(i) for i in index.values()]})
        try:
            lat, lon = float(request.GET["lat"]), float(request.GET["lon"])
            r = float(request.GET.get("radius_m", 2000))
        except (KeyError, ValueError):
            return JsonResponse({"error": "lat and lon are required"}, status=400)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and math.isfinite(r)):
            return JsonResponse({"error": "lat, lon or radius_m is out of range"}, status=400)
        lat, lon, r = round(lat, 5), round(lon, 5), round(max(TOPO_RADIUS_M[0], min(TOPO_RADIUS_M[1], r)))

        files = ":".join(f"{k}{int(i['mtime'])}" for k, i in index.items())
        key = f"pilot-topo:{lat}:{lon}:{r}:{files}"
        cached = cache.get(key)
        if cached:
            return JsonResponse(cached)
        if _rate_limited(request.user.pk, "pilot-topo", TOPO_RATE_PER_MIN):
            return JsonResponse({"error": "Too many requests; wait a minute."}, status=429)
        try:
            moved = None
            hit = pick_topo(index, lon, lat, r)
            if not hit or hit[3] < 0.1:
                # Off or at the edge of the surveys: move onto the nearest well-covered ground
                near = nearest_topo(index, lon, lat, r)
                there = near and near[0] <= TOPO_NEAR_M and pick_topo(index, near[1], near[2], r)
                if there:
                    hit, moved, lon, lat = there, round(near[0]), round(near[1], 5), round(near[2], 5)
            if not hit:
                names = "; ".join(i["name"] for i in index.values()) or "none yet"
                return JsonResponse({"error": "No OpenTopography lidar is stored on DeepGIS near here. "
                                              f"Stored surveys: {names}.",
                                     "datasets": [_topo_public(i) for i in index.values()]}, status=404)
            info, x, y, _, others = hit
            out = topo_render(info, x, y, r)
        except RuntimeError as e:
            return JsonResponse({"error": f"The terrain model could not be read ({e})"}, status=500)
    if not out:
        return JsonResponse({"error": "No lidar ground inside this circle"}, status=404)
    out.update({"dataset": _topo_public(info), "lat": lat, "lon": lon, "radius_m": r,
                "moved_m": moved, "others": others})
    cache.set(key, out, TOPO_CACHE_SEC)
    return JsonResponse(out)

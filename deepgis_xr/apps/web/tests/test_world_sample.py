import hashlib
import secrets
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.test import Client, TestCase, override_settings

from deepgis_xr.apps.web import world_sample as ws

URL = "/api/v1/world-sample/"
TOKEN = secrets.token_hex(16)
READER = secrets.token_hex(16)
# Synthetic query point; all data sources are mocked.
LAT, LON = 35.122211, -105.678735


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def weather(minutes_old=10):
    when = datetime.now(timezone.utc) - timedelta(minutes=minutes_old)
    return {"time": when.strftime("%Y-%m-%dT%H:%M"), "temperature_c": 5.5, "relative_humidity_pct": 37,
            "pressure_hpa": 860.3, "wind_speed_mps": 5.12, "wind_from_deg": 359, "wind_gust_mps": 6.1,
            "model_elevation_m": 1413.0}


GEOLOGY = {"unit": "Quaternary pyroclastic and volcanic mudflow deposits", "lithology": "Major:{rhyolite}",
           "lithologies": ["rhyolite"], "age": ["Late Pliocene", "Pleistocene"], "age_ma": [3.6, 0.0117],
           "description": None, "map_scale": "medium", "map_id": 1, "reference": "Horton and others"}
SOIL = {"map_unit": "Honova extremely cobbly loamy sand, 0 to 9 percent slopes", "mukey": "488132",
        "survey_area": "Benton-Owens Valley Area", "component": "Honova", "component_pct": 85.0,
        "taxonomy": "Lithic Xeric Torriorthents", "order": "Entisols", "drainage": "Well drained",
        "hydrologic_group": "D", "texture": "Extremely cobbly loamy sand", "sand_pct": 83.5, "silt_pct": 9.0,
        "clay_pct": 7.5, "horizon_cm": [0.0, 8.0]}
SURVEY = {"id": "CA14_Delano_be", "value_m": 1401.3, "source": "opentopography:CA14_Delano_be",
          "product": "airborne lidar bare-earth model", "resolution_m": 0.5, "collected": "October 2014",
          "doi": "10.5069/G9RJ4GCH"}
DRONE_SURVEY = {"id": "CA19_Scott_hh", "value_m": 1377.8, "source": "opentopography:CA19_Scott_hh",
                "product": "drone surface model (includes shrubs and boulders)", "resolution_m": 0.5,
                "collected": "April 2019", "doi": "10.5069/G97S7KXT"}
SCENE = {"status": "ok", "source": "deepgis-scene-store", "radius_m": 30, "n_in_radius": 1, "nodes": [{"id": 7}],
         "links": []}


@override_settings(
    VEHICLE_POSE_TOKENS=f"sample-test:{digest(TOKEN)}",
    ROBOT_READ_TOKENS=digest(READER),
    SCENE_MCP_TOKENS="",
    VEHICLE_FLEET_SECRET="",
    VEHICLE_ENROLL_SECRET="",
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
            "live": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "world-sample-test"}},
)
class WorldSampleTests(TestCase):
    def setUp(self):
        caches["live"].clear()
        self.client = Client()
        self.sources = {
            "fetch_weather": mock.Mock(side_effect=lambda lat, lon: weather()),
            "fetch_geology": mock.Mock(side_effect=lambda lat, lon: dict(GEOLOGY)),
            "fetch_soil": mock.Mock(side_effect=lambda lat, lon: dict(SOIL)),
            "fetch_srtm": mock.Mock(side_effect=lambda lat, lon: {"value_m": 1401.0}),
            "stored_survey_elevation": mock.Mock(return_value=None),
            "scene_graph_field": mock.Mock(return_value=dict(SCENE)),
        }
        for name, fake in self.sources.items():
            patcher = mock.patch.object(ws, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, token=TOKEN, **params):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.get(URL, {"lat": LAT, "lon": LON, **params}, **headers)

    def fields(self, **params):
        r = self.get(**params)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["fields"]

    def test_only_known_callers_get_a_sample(self):
        self.assertEqual(self.get(token=None).status_code, 401)
        self.assertEqual(self.get(token="wrong").status_code, 401)
        self.assertEqual(self.get(token=TOKEN).status_code, 200)
        self.assertEqual(self.get(token=READER).status_code, 200)
        get_user_model().objects.create_user(username="viewer", password="pw", phone_number="+10000000001")
        self.client.login(username="viewer", password="pw")
        self.assertEqual(self.get(token=None).status_code, 200)

    def test_a_bad_request_says_what_is_wrong(self):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}"}
        self.assertIn("lat and lon", self.client.get(URL, {"lon": LON}, **headers).json()["error"])
        self.assertEqual(self.get(lat="north").status_code, 400)
        self.assertEqual(self.get(lat=95).status_code, 400)
        self.assertEqual(self.get(radius_m=5000).status_code, 400)
        self.assertIn("unknown field moisture", self.get(fields="soil,moisture").json()["error"])
        self.assertEqual(self.client.post(URL, {"lat": LAT, "lon": LON}, **headers).status_code, 405)

    def test_every_field_carries_its_value_and_its_source(self):
        body = self.get(alt=1401.7).json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["pose"], {"lat": LAT, "lon": LON, "radius_m": 30.0, "alt_m": 1401.7})
        f = body["fields"]
        self.assertEqual(set(f), set(ws.FIELDS))
        self.assertEqual((f["temperature"]["status"], f["temperature"]["value_c"], f["temperature"]["source"]),
                         ("ok", 5.5, "open-meteo"))
        self.assertAlmostEqual(f["temperature"]["age_s"], 600, delta=90)
        self.assertEqual((f["wind"]["speed_mps"], f["wind"]["from_deg"], f["wind"]["height_m"]), (5.12, 359, 10))
        self.assertEqual((f["elevation"]["value_m"], f["elevation"]["source"], f["elevation"]["resolution_m"]),
                         (1401.0, "opentopodata:srtm30m", 30))
        self.assertEqual((f["soil"]["type"], f["soil"]["order"], f["soil"]["source"]),
                         ("Extremely cobbly loamy sand", "Entisols", "usda-ssurgo"))
        self.assertEqual((f["geology"]["unit"], f["geology"]["age_ma"], f["geology"]["source"]),
                         (GEOLOGY["unit"], [3.6, 0.0117], "macrostrat"))
        self.assertEqual(f["scene_graph"], SCENE)
        self.sources["scene_graph_field"].assert_called_once_with(LAT, LON, 30.0, 20)

    def test_third_parties_are_asked_about_a_rounded_position(self):
        self.fields()
        self.sources["fetch_weather"].assert_called_once_with(35.12, -105.68)
        self.sources["fetch_soil"].assert_called_once_with(35.122, -105.679)
        self.sources["fetch_geology"].assert_called_once_with(35.122, -105.679)
        self.sources["fetch_srtm"].assert_called_once_with(35.122, -105.679)
        # the surveys on this server and the scene store are read at the position itself
        self.sources["stored_survey_elevation"].assert_called_once_with(LAT, LON)

    def test_a_robot_that_moves_a_few_metres_costs_the_sources_nothing(self):
        self.fields()
        self.fields(lat=LAT + 0.00003, lon=LON - 0.00003)
        for name in ("fetch_weather", "fetch_soil", "fetch_geology", "fetch_srtm"):
            self.assertEqual(self.sources[name].call_count, 1, name)
        self.assertEqual(self.sources["scene_graph_field"].call_count, 2)
        self.fields(lat=LAT + 0.002)  # 220 m north: a new soil and geology cell, the same weather cell
        self.assertEqual(self.sources["fetch_soil"].call_count, 2)
        self.assertEqual(self.sources["fetch_weather"].call_count, 1)

    def test_a_survey_checked_to_be_above_sea_level_is_used_before_the_public_model(self):
        self.sources["stored_survey_elevation"].return_value = dict(SURVEY)
        e = self.fields()["elevation"]
        self.assertEqual((e["status"], e["value_m"], e["source"], e["resolution_m"]),
                         ("ok", 1401.3, "opentopography:CA14_Delano_be", 0.5))
        self.assertIn("above sea level", e["datum"])
        self.assertNotIn("id", e)
        self.sources["fetch_srtm"].assert_not_called()

    def test_a_survey_of_unknown_vertical_reference_is_reported_beside_the_public_model(self):
        self.sources["stored_survey_elevation"].return_value = dict(DRONE_SURVEY)
        e = self.fields()["elevation"]
        self.assertEqual((e["value_m"], e["source"]), (1401.0, "opentopodata:srtm30m"))
        self.assertEqual((e["survey"]["value_m"], e["survey"]["minus_public_model_m"]), (1377.8, -23.2))
        self.assertIn("not recorded", e["survey"]["vertical_reference"])
        self.sources["fetch_srtm"].side_effect = lambda lat, lon: {"value_m": None}
        caches["live"].clear()
        e = self.fields()["elevation"]
        self.assertEqual((e["status"], e["survey"]["value_m"]), ("no_data", 1377.8))
        self.assertNotIn("minus_public_model_m", e["survey"])

    def test_a_source_with_nothing_here_says_no_data(self):
        self.sources["fetch_soil"].side_effect = lambda lat, lon: {"map_unit": None}
        self.sources["fetch_geology"].side_effect = lambda lat, lon: {"unit": None}
        self.sources["fetch_srtm"].side_effect = lambda lat, lon: {"value_m": None}
        f = self.fields()
        for name in ("soil", "geology", "elevation"):
            self.assertEqual(f[name]["status"], "no_data", name)
            self.assertTrue(f[name]["reason"], name)
        self.assertEqual(f["temperature"]["status"], "ok")

    def test_a_failing_source_fails_only_its_own_field_and_is_left_alone_for_a_while(self):
        self.sources["fetch_soil"].side_effect = OSError("connection refused")
        self.sources["fetch_weather"].side_effect = TimeoutError("timed out")
        f = self.fields()
        self.assertEqual(f["soil"]["status"], "error")
        self.assertIn("connection refused", f["soil"]["reason"])
        self.assertEqual((f["temperature"]["status"], f["wind"]["status"]), ("error", "error"))
        self.assertEqual((f["geology"]["status"], f["elevation"]["status"]), ("ok", "ok"))
        self.fields()
        self.assertEqual(self.sources["fetch_soil"].call_count, 1)
        self.assertEqual(self.sources["fetch_weather"].call_count, 1)

    def test_a_slow_source_does_not_hold_the_reply(self):
        def slow(lat, lon):
            time.sleep(0.6)
            return dict(GEOLOGY)
        self.sources["fetch_geology"].side_effect = slow
        f = ws.sample(LAT, LON, budget_s=0.1)
        self.assertEqual(f["geology"]["status"], "error")
        self.assertIn("ask again", f["geology"]["reason"])
        self.assertEqual(f["soil"]["status"], "ok")
        time.sleep(0.7)  # the fetch finished in the background and filled the cache
        self.assertEqual(ws.sample(LAT, LON, budget_s=0.1)["geology"]["status"], "ok")

    def test_only_the_fields_asked_for_are_fetched(self):
        f = self.fields(fields="wind,geology")
        self.assertEqual((f["wind"]["status"], f["geology"]["status"]), ("ok", "ok"))
        for name in ("temperature", "elevation", "soil", "scene_graph"):
            self.assertEqual(f[name], {"status": "skipped"}, name)
        self.sources["fetch_soil"].assert_not_called()
        self.sources["scene_graph_field"].assert_not_called()


class SceneGraphFieldTests(TestCase):
    """scene_graph_field over a faked scene store: what the robot is told, not how the store finds it."""

    def entity(self, eid, category, lon, lat, dist):
        return {"id": eid, "category": category, "confidence": 0.9, "p_exists": 0.95, "area_m2": 12.0,
                "centre": [lon, lat], "distance_m": dist, "last_seen": "2026-12-02T10:00:00+00:00"}

    def run_field(self, entities, n_captures, links=()):
        from deepgis_xr.apps.scene_store import assess, fusion, mcp
        from deepgis_xr.apps.scene_store.models import Factor

        found = {"area": {"lat": LAT, "lon": LON, "radius_m": 30}, "n_matched": len(entities),
                 "by_category": {e["category"]: 1 for e in entities}, "entities": entities}
        at_point = {"looked_at": {"n_captures": n_captures, "n_looks": n_captures},
                    "fused": {"category": None, "p": 1.0, "no_object": 1.0}}
        rows = mock.Mock()
        rows.values_list.return_value = list(links)
        with mock.patch.object(fusion, "enabled", return_value=True), \
                mock.patch.object(mcp, "find_entities", return_value=found), \
                mock.patch.object(assess, "assess_point", return_value=at_point), \
                mock.patch.object(Factor.objects, "filter", return_value=rows):
            return ws.scene_graph_field(LAT, LON, 30.0, 20)

    def test_never_looked_is_told_apart_from_nothing_found(self):
        never = self.run_field([], n_captures=0)
        self.assertEqual(never["status"], "no_data")
        self.assertIn("nothing has looked here", never["reason"])
        empty = self.run_field([], n_captures=3)
        self.assertEqual((empty["status"], empty["nodes"], empty["looked_at"]["n_captures"]), ("ok", [], 3))

    def test_nodes_carry_range_and_bearing_and_links_stay_among_them(self):
        north = self.entity(1, "tree", LON, LAT + 10 / ws.M_PER_DEG, 10.0)
        east = self.entity(2, "house", LON + 20 / (ws.M_PER_DEG * 0.7937), LAT, 20.0)
        out = self.run_field([north, east], n_captures=2,
                             links=[("context", [1, 2]), ("contains", [2, 99]), ("context", [1, 2])])
        self.assertEqual([(n["id"], n["distance_m"]) for n in out["nodes"]], [(1, 10.0), (2, 20.0)])
        self.assertAlmostEqual(out["nodes"][0]["bearing_deg"], 0.0, delta=0.5)
        self.assertAlmostEqual(out["nodes"][1]["bearing_deg"], 90.0, delta=0.5)
        self.assertEqual(out["links"], [{"kind": "context", "entities": [1, 2]}])

    def test_without_a_scene_store_the_field_says_so(self):
        from deepgis_xr.apps.scene_store import fusion

        with mock.patch.object(fusion, "enabled", return_value=False):
            self.assertEqual(ws.scene_graph_field(LAT, LON, 30.0, 20)["status"], "no_data")


class SourceParsingTests(TestCase):
    """The replies of the three third parties, as recorded on 2026-12-05."""

    def test_macrostrat_keeps_the_most_detailed_map(self):
        reply = {"success": {"data": [
            {"scale": "tiny", "name": "Cenozoic volcanic rocks", "lith": "basalt", "source_id": 154},
            {"scale": "medium", "name": "Quaternary pyroclastic deposits", "lith": "Major:{rhyolite}", "source_id": 133,
             "b_int_name": "Late Pliocene", "t_int_name": "Pleistocene", "b_int_age": 3.6, "t_int_age": 0.0117,
             "liths": [{"lith": "rhyolite"}], "descrip": "", "map_id": 5},
        ], "refs": {"133": "Horton and others, State Geologic Map Compilation"}}}
        with mock.patch.object(ws, "_get_json", return_value=reply):
            g = ws.fetch_geology(37.459, -118.445)
        self.assertEqual((g["unit"], g["map_scale"], g["lithologies"], g["age_ma"]),
                         ("Quaternary pyroclastic deposits", "medium", ["rhyolite"], [3.6, 0.0117]))
        self.assertIn("Horton", g["reference"])
        with mock.patch.object(ws, "_get_json", return_value={"success": {"data": []}}):
            self.assertEqual(ws.fetch_geology(0.0, 0.0), {"unit": None})

    def test_soil_data_access_gives_the_dominant_component_and_its_surface_texture(self):
        unit = {"Table": [["mukey", "muname", "areaname", "cokey", "compname", "comppct_r", "drainagecl", "hydgrp",
                           "taxclname", "taxorder"],
                          ["488132", "Honova extremely cobbly loamy sand", "Benton-Owens Valley Area", "123", "Honova",
                           "85", "Well drained", "D", "Lithic Xeric Torriorthents", "Entisols"]]}
        horizon = {"Table": [["hzdept_r", "hzdepb_r", "sandtotal_r", "silttotal_r", "claytotal_r", "texture"],
                             ["0", "8", "83.5", "9", "7.5", "Extremely cobbly loamy sand"]]}
        with mock.patch.object(ws, "_get_json", side_effect=[unit, horizon]) as get:
            s = ws.fetch_soil(37.459, -118.445)
        self.assertIn("point(-118.445 37.459)", get.call_args_list[0].kwargs["form"]["query"])
        self.assertEqual((s["component"], s["component_pct"], s["texture"], s["sand_pct"], s["horizon_cm"]),
                         ("Honova", 85.0, "Extremely cobbly loamy sand", 83.5, [0.0, 8.0]))
        with mock.patch.object(ws, "_get_json", return_value={}):
            self.assertEqual(ws.fetch_soil(47.4, 8.5), {"map_unit": None})

    def test_open_meteo_current_values(self):
        reply = {"elevation": 1413.0, "current": {"time": "2026-12-05T18:00", "temperature_2m": 5.5,
                                                  "wind_speed_10m": 5.12, "wind_direction_10m": 359,
                                                  "wind_gusts_10m": 6.1, "relative_humidity_2m": 37,
                                                  "surface_pressure": 860.3}}
        with mock.patch.object(ws, "_get_json", return_value=reply) as get:
            w = ws.fetch_weather(37.46, -118.44)
        self.assertEqual(get.call_args.args[1]["wind_speed_unit"], "ms")
        self.assertEqual((w["temperature_c"], w["wind_speed_mps"], w["wind_from_deg"], w["time"]),
                         (5.5, 5.12, 359, "2026-12-05T18:00"))

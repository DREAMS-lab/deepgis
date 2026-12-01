import json

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from deepgis_xr.apps.core.models import ModelEvaluation, ModelVersion
from deepgis_xr.apps.web import craters
from deepgis_xr.apps.web.views import pilot

User = get_user_model()

COPERNICUS = (9.62, -20.08)
# Cratered highlands: about 20 catalogued craters lie wholly inside a 6 degree box here
HIGHLANDS = (-20.0, 10.0)


def box(lat, lon, half_deg):
    return [[lon - half_deg, lat - half_deg], [lon + half_deg, lat - half_deg],
            [lon + half_deg, lat + half_deg], [lon - half_deg, lat + half_deg]]


def as_detections(found):
    return [{"lon": c["lon"], "lat": c["lat"], "diameter_km": c["diameter_km"]} for c in found["craters"]]


class CatalogTests(SimpleTestCase):
    def test_both_catalogues_load(self):
        cat = craters.catalog()
        self.assertEqual(int((cat["src"] == "lola").sum()), 5185)
        self.assertEqual(int((cat["src"] == "lroc").sum()), 19335)
        self.assertGreaterEqual(cat["d"][cat["src"] == "lola"].min(), 20)
        self.assertLessEqual(abs(cat["lat"][cat["src"] == "lroc"]).max(), 60)

    def test_named_craters(self):
        tycho = craters.near(-43.3, -11.36, 30)["craters"][0]
        self.assertEqual(tycho["name"], "Tycho")
        self.assertAlmostEqual(tycho["diameter_km"], 85, delta=10)
        self.assertEqual(craters.near(*COPERNICUS, 20)["craters"][0]["name"], "Copernicus")

    def test_near_filters_and_completeness(self):
        all_ = craters.near(*COPERNICUS, 200)
        big = craters.near(*COPERNICUS, 200, min_km=20)
        self.assertGreater(all_["total"], big["total"])
        self.assertGreater(big["total"], 0)
        self.assertTrue(all(c["diameter_km"] >= 20 for c in big["craters"]))
        sizes = [c["diameter_km"] for c in all_["craters"]]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertEqual(all_["complete_km"], 5)
        self.assertEqual(craters.near(-89.5, 0, 100)["complete_km"], 20)


class ScoreTests(SimpleTestCase):
    def setUp(self):
        self.ring = box(*HIGHLANDS, 3)
        self.truth = as_detections(craters.near(*HIGHLANDS, 300))

    def test_catalogue_scores_itself_perfectly(self):
        r = craters.score(self.truth, self.ring)
        self.assertGreater(r["catalogued"], 10)
        self.assertEqual((r["recall"], r["precision"], r["f1"]), (1.0, 1.0, 1.0))
        self.assertEqual(r["complete_km"], 5)
        self.assertEqual(r["missed_craters"], [])

    def test_misses_and_false_detections(self):
        full = craters.score(self.truth, self.ring)
        kept = self.truth[::2]
        wrong = [{**d, "diameter_km": d["diameter_km"] * 3} for d in self.truth[1::2]]
        r = craters.score(kept + wrong, self.ring)
        self.assertLess(r["found"], full["found"])
        self.assertEqual(r["catalogued"], full["catalogued"])
        self.assertLess(r["precision"], 1.0)
        self.assertEqual(r["found"] + len(r["missed_craters"]), r["catalogued"])
        self.assertEqual(r["matched"] + len(r["false_detections"]), r["detections"])

    def test_offset_detection_still_matches(self):
        c = craters.near(*COPERNICUS, 20)["craters"][0]
        moved = {"lon": c["lon"], "lat": c["lat"] + 0.1 * c["diameter_km"] / 2 / 30.32, "diameter_km": c["diameter_km"] * 1.2}
        r = craters.score([moved], box(*COPERNICUS, 3))
        self.assertEqual(r["matched"], 1)
        self.assertAlmostEqual(r["median_centre_offset"], 0.1, delta=0.02)

    def test_polar_view_counts_only_large_craters(self):
        r = craters.score([], box(-75, 0, 4))
        self.assertEqual(r["complete_km"], 20)
        self.assertEqual(r["recall"], 0.0 if r["catalogued"] else None)

    def test_rejects_a_hemisphere_sized_view(self):
        with self.assertRaises(ValueError):
            craters.score([], [[-90, -60], [90, -60], [90, 60], [-90, 60]])


class CraterViewTests(SimpleTestCase):
    def test_layer_lookup(self):
        resp = self.client.get("/label/api/pilot/craters/", {"lat": -43.3, "lon": -11.36, "radius_m": 60000})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("max-age", resp["Cache-Control"])
        self.assertEqual(resp.json()["craters"][0]["name"], "Tycho")
        self.assertEqual(self.client.get("/label/api/pilot/craters/", {"lat": 1}).status_code, 400)
        self.assertEqual(self.client.get("/label/api/pilot/craters/", {"lat": 95, "lon": 0, "radius_m": 1}).status_code, 400)

    def test_score(self):
        ring = box(*HIGHLANDS, 3)
        dets = as_detections(craters.near(*HIGHLANDS, 300))
        resp = self.client.post("/label/api/pilot/craters/score/", json.dumps({"footprint": ring, "detections": dets}),
                                content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["recall"], 1.0)
        for bad in ({"footprint": ring[:2], "detections": []}, {"footprint": ring, "detections": "x"},
                    {"footprint": [[0, 0], [0, 0], [0, 0]], "detections": []}):
            resp = self.client.post("/label/api/pilot/craters/score/", json.dumps(bad), content_type="application/json")
            self.assertEqual(resp.status_code, 400, bad)


class PilotCraterTests(SimpleTestCase):
    def test_min_size_from_the_message(self):
        for text, km in (("show craters larger than 10 km near Tycho", 10), ("craters 20 km and bigger", 20),
                         ("craters over 7.5 kilometres", 7.5), ("craters >= 30 km", 30), ("show craters here", None)):
            self.assertEqual(pilot.crater_min_km(text), km, text)

    def test_crater_model_from_the_message(self):
        for text in ("find the craters with the crater model", "run Mask R-CNN on these craters",
                     "detect craters using the maskrcnn crater detector"):
            self.assertTrue(pilot.CRATER_MODEL.search(text), text)
        for text in ("find the craters with SAM 3", "show the crater catalogue"):
            self.assertIsNone(pilot.CRATER_MODEL.search(text), text)

    def test_moon_accepts_the_craters_layer(self):
        plan = [{"type": "show_layer", "kind": "craters", "place": "Tycho"}]
        self.assertEqual(pilot.clean_actions(plan, body="moon"), plan)
        self.assertEqual(pilot.clean_actions(plan, body="mars"), [])
        self.assertIn("- craters:", pilot.planet_prompt("moon"))
        self.assertIn('"kind": "craters"', pilot.planet_prompt("moon"))
        self.assertNotIn("craters:", pilot.planet_prompt("mars"))


class CraterRecordTests(TestCase):
    def post(self, **extra):
        ring = box(*HIGHLANDS, 3)
        dets = as_detections(craters.near(*HIGHLANDS, 300))[::2]
        return self.client.post("/label/api/pilot/craters/score/",
                                json.dumps({"footprint": ring, "detections": dets, **extra}),
                                content_type="application/json")

    def test_anonymous_checks_are_scored_not_kept(self):
        r = self.post(model="sam3").json()
        self.assertFalse(r["recorded"])
        self.assertEqual(r["history"], [])
        self.assertEqual(ModelEvaluation.objects.count(), 0)
        self.assertNotIn("recorded", self.post().json())

    def test_signed_in_checks_accumulate_per_model(self):
        self.client.force_login(User.objects.create_user("pilot"))
        first = self.post(model="sam3", metres_per_pixel=150).json()
        second = self.post(model="sam3").json()
        self.post(model="lroc_nacr_hero_e0551")
        self.assertTrue(first["recorded"])
        self.assertEqual(ModelEvaluation.objects.filter(model_version__name="sam3").count(), 2)
        self.assertEqual(ModelVersion.objects.count(), 2)
        pooled = second["history"][0]
        self.assertEqual((pooled["model"], pooled["views"]), ("sam3", 2))
        self.assertEqual(pooled["catalogued"], 2 * first["catalogued"])
        self.assertEqual(pooled["recall"], first["recall"])
        ev = ModelEvaluation.objects.filter(metres_per_pixel=150).get()
        self.assertEqual((ev.body, ev.source, ev.reference_found), ("moon", "viewer", first["found"]))
        self.assertTrue(ev.details["bins"])

        listed = self.client.get("/label/api/pilot/craters/scores/").json()["models"]
        self.assertEqual({m["model"] for m in listed}, {"sam3", "lroc_nacr_hero_e0551"})
        self.assertEqual(self.client.get("/label/api/pilot/craters/scores/", {"source": "x"}).status_code, 400)

    def test_rejects_a_bad_model_id(self):
        for model in ("../etc", "", 7, "A" * 200):
            self.assertEqual(self.post(model=model).status_code, 400, model)

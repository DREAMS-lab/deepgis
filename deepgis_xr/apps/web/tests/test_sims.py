from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings

from deepgis_xr.apps.core.models import Simulation

URL = "/label/api/sims/"

LAB = [
    {
        "slug": "aquatic",
        "name": "Kiwanis Lake",
        "world": "Kiwanis Lake",
        "robots": ["otter_k", "xudrone"],
        "commands": True,
        "kind": "lab",
        "status": "unknown",
        "url": "/openuav/llm/40077/",
    },
    {
        "slug": "locutus",
        "name": "Locutus",
        "world": "Locutus",
        "robots": ["kestrel", "badger"],
        "commands": True,
        "kind": "lab",
        "status": "unknown",
        "url": "/openuav/llm/40088/",
    },
    {
        "slug": "tempe-lake",
        "name": "Tempe Town Lake",
        "world": "Tempe Town Lake",
        "robots": ["otter"],
        "commands": True,
        "kind": "lab",
        "status": "unknown",
        "url": "/openuav/llm/40099/",
    },
]


class SimsListTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.member = User.objects.create_user(username="pilot", password="pw", phone_number="+12015550111")
        self.other = User.objects.create_user(username="visitor", password="pw", phone_number="+12015550112")

    def test_signed_out_is_401(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()["error"], "login_required")

    def test_signed_in_user_sees_the_three_lab_desktops(self):
        self.client.force_login(self.other)
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["sims"], LAB)

    def test_member_sees_the_three_lab_desktops(self):
        self.client.force_login(self.member)
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["sims"], LAB)
        for row in body["sims"]:
            self.assertNotIn("container", row)
            self.assertNotIn("host_port", row)
            self.assertTrue(row["url"].startswith("/openuav/llm/"))
            self.assertNotIn("://", row["url"])

    def test_course_and_session_rows_are_not_listed(self):
        Simulation.objects.create(
            slug="session-one", name="Session", container="digital-twin-session-one",
            host_port=40001, world="Session", robots=["ktwin"], kind="session", position=9,
        )
        self.client.force_login(self.member)
        slugs = [row["slug"] for row in self.client.get(URL).json()["sims"]]
        self.assertEqual(slugs, ["aquatic", "locutus", "tempe-lake"])

    def test_a_stopped_session_stays_on_the_owners_list(self):
        Simulation.objects.create(
            slug="ktwin-stopped", name="Stopped", container="digital-twin-session-ktwin-stopped",
            host_port=40111, world="Stopped", robots=["ktwin-stopped"],
            kind="session", status="down", owner=self.member, position=50,
        )
        self.client.force_login(self.member)
        rows = {row["slug"]: row for row in self.client.get(URL).json()["sims"]}
        self.assertEqual(rows["ktwin-stopped"]["status"], "down")
        self.client.force_login(self.other)
        slugs = [row["slug"] for row in self.client.get(URL).json()["sims"]]
        self.assertNotIn("ktwin-stopped", slugs)

    def _session(self, slug="ktwin-ctrl", port=40112, status="up"):
        return Simulation.objects.create(
            slug=slug, name="Ctrl", container=f"digital-twin-session-{slug}",
            host_port=port, world="Ctrl", robots=[slug],
            kind="session", status=status, owner=self.member, position=50,
        )

    def post_action(self, slug, action, user=None):
        self.client.force_login(user or self.member)
        return self.client.post(
            f"/label/api/sims/{slug}/",
            data=f'{{"action": "{action}"}}',
            content_type="application/json",
        )

    @override_settings(DEEPGIS_TWIN_BUILDER_URL="http://builder.invalid", DEEPGIS_TWIN_BUILDER_TOKEN="t")
    def test_owner_can_stop_start_and_purge_only_their_session(self):
        self._session()
        ok = mock.Mock(status_code=200, json=lambda: {"status": "down"})
        with mock.patch("deepgis_xr.apps.web.views.sims.requests.post", return_value=ok) as posted:
            resp = self.post_action("ktwin-ctrl", "stop")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "down")
        self.assertTrue(posted.call_args.args[0].endswith("/sessions/ktwin-ctrl/stop"))
        self.assertEqual(Simulation.objects.get(slug="ktwin-ctrl").status, "down")
        with mock.patch("deepgis_xr.apps.web.views.sims.requests.post", return_value=ok):
            resp = self.post_action("ktwin-ctrl", "start")
        self.assertEqual(resp.json()["status"], "up")
        self.assertEqual(Simulation.objects.get(slug="ktwin-ctrl").status, "up")
        with mock.patch("deepgis_xr.apps.web.views.sims.requests.post", return_value=ok):
            resp = self.post_action("ktwin-ctrl", "purge")
        self.assertEqual(resp.json()["status"], "purged")
        self.assertFalse(Simulation.objects.filter(slug="ktwin-ctrl").exists())

    @override_settings(DEEPGIS_TWIN_BUILDER_URL="http://builder.invalid", DEEPGIS_TWIN_BUILDER_TOKEN="t")
    def test_lab_desktops_and_other_owners_cannot_be_controlled(self):
        self._session()
        self.assertEqual(self.client.post("/label/api/sims/locutus/", data="{}", content_type="application/json").status_code, 401)
        self.client.force_login(self.member)
        self.assertEqual(self.post_action("locutus", "stop").status_code, 404)
        self.assertEqual(self.post_action("ktwin-ctrl", "fly").status_code, 400)
        self.assertEqual(self.post_action("ktwin-ctrl", "purge", user=self.other).status_code, 404)
        self.assertTrue(Simulation.objects.filter(slug="locutus").exists())
        self.assertTrue(Simulation.objects.filter(slug="ktwin-ctrl").exists())

    def test_control_needs_the_builder(self):
        self._session()
        with override_settings(DEEPGIS_TWIN_BUILDER_URL="", DEEPGIS_TWIN_BUILDER_TOKEN=""):
            self.assertEqual(self.post_action("ktwin-ctrl", "stop").status_code, 503)

    def test_port_outside_the_hub_range_is_rejected(self):
        sim = Simulation(
            slug="bad-port", name="Bad", container="digital-twin-bad",
            host_port=80, world="Nowhere", kind="lab",
        )
        with self.assertRaises(ValidationError):
            sim.full_clean()


DECLARED = [
    {"slug": "aquatic", "name": "Kiwanis Lake", "world": "Kiwanis Lake", "container": "digital-twin-aquatic",
     "host_port": 40077, "robots": ["otter_k", "xudrone"], "commands": True},
    {"slug": "locutus", "name": "Bishop Fault Scarp, CA", "world": "Bishop Fault Scarp, CA",
     "container": "digital-twin-locutus", "host_port": 40088, "robots": ["kestrel", "badger"], "commands": True},
    {"slug": "moonfall", "name": "Cis-lunar orbit", "world": "Cis-lunar orbit", "container": "digital-twin-moonfall",
     "host_port": 40044, "robots": ["moonfall"], "commands": True},
]


class SimsRegistrySyncTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.member = User.objects.create_user(username="pilot", password="pw", phone_number="+12015550121")
        self.staff = User.objects.create_user(username="ops", password="pw", phone_number="+12015550122",
                                              is_staff=True)

    def sync(self, declared=DECLARED, observed=(), apply=True):
        from deepgis_xr.apps.web.views.sims import sync_registry
        return sync_registry(list(declared), list(observed), apply=apply)

    def test_declared_desktops_are_up_or_down_by_their_published_port(self):
        report = self.sync(observed=[{"container": "digital-twin-aquatic", "host_port": 40077},
                                     {"container": "digital-twin-moonfall", "host_port": 40044}])
        aquatic = Simulation.objects.get(slug="aquatic")
        self.assertEqual((aquatic.status, aquatic.position), ("up", 1))
        self.assertIsNotNone(aquatic.last_seen)
        bishop = Simulation.objects.get(slug="locutus")
        self.assertEqual((bishop.status, bishop.world), ("down", "Bishop Fault Scarp, CA"))
        self.assertIsNone(bishop.last_seen)
        moonfall = Simulation.objects.get(slug="moonfall")
        self.assertEqual((moonfall.kind, moonfall.status, moonfall.host_port), ("lab", "up", 40044))
        self.assertIn("tempe-lake: lab row is not in the declared list", report["problems"])
        self.assertEqual(Simulation.objects.get(slug="tempe-lake").status, "down")

    def test_a_stopped_lab_desktop_is_listed_as_down(self):
        self.sync(observed=[{"container": "digital-twin-aquatic", "host_port": 40077}])
        self.client.force_login(self.member)
        rows = {row["slug"]: row for row in self.client.get(URL).json()["sims"]}
        self.assertEqual(rows["aquatic"]["status"], "up")
        self.assertEqual(rows["locutus"]["status"], "down")
        self.assertEqual([r["slug"] for r in rows.values()][:3], ["aquatic", "locutus", "moonfall"])

    def test_a_published_port_without_a_row_is_listed_for_staff_until_declared(self):
        stray = {"container": "digital-twin-stray", "host_port": 40055}
        report = self.sync(observed=[stray])
        self.assertIn("port 40055 (digital-twin-stray) is published but not in the registry", report["problems"])
        row = Simulation.objects.get(host_port=40055)
        self.assertEqual((row.kind, row.status), ("unlisted", "up"))
        self.client.force_login(self.member)
        self.assertNotIn("port-40055", [r["slug"] for r in self.client.get(URL).json()["sims"]])
        self.client.force_login(self.staff)
        staff_rows = {r["slug"]: r for r in self.client.get(URL).json()["sims"]}
        self.assertEqual(staff_rows["port-40055"]["kind"], "unlisted")
        self.assertNotIn("container", staff_rows["port-40055"])
        declared = DECLARED + [{"slug": "stray", "name": "Stray", "world": "Stray", "container": "digital-twin-stray",
                                "host_port": 40055, "robots": [], "commands": False}]
        report = self.sync(declared=declared, observed=[stray])
        self.assertFalse(Simulation.objects.filter(kind="unlisted").exists())
        self.assertEqual(Simulation.objects.get(host_port=40055).slug, "stray")
        self.assertFalse(any("40055" in p for p in report["problems"]))

    def test_an_unlisted_row_goes_when_its_port_stops(self):
        self.sync(observed=[{"container": "digital-twin-stray", "host_port": 40055}])
        self.sync(observed=[])
        self.assertFalse(Simulation.objects.filter(host_port=40055).exists())

    def test_session_ports_are_accounted_for_by_their_rows(self):
        Simulation.objects.create(
            slug="ktwin-live", name="Live", container="digital-twin-session-ktwin-live", host_port=40123,
            world="Live", robots=["ktwin-live"], kind="session", status="up", owner=self.member, position=50,
        )
        report = self.sync(observed=[{"container": "digital-twin-session-ktwin-live", "host_port": 40123}])
        self.assertFalse(any("40123" in p for p in report["problems"]))
        self.assertIsNotNone(Simulation.objects.get(slug="ktwin-live").last_seen)

    def test_a_desktop_on_the_wrong_port_is_a_problem(self):
        report = self.sync(observed=[{"container": "digital-twin-moonfall", "host_port": 40045}])
        self.assertIn("moonfall: declared on 40044 but digital-twin-moonfall publishes 40045", report["problems"])
        self.assertEqual(Simulation.objects.get(slug="moonfall").status, "down")

    def test_declared_ports_in_the_session_band_are_refused(self):
        bad = [dict(DECLARED[0], slug="bad", host_port=40150)]
        with self.assertRaises(ValueError):
            self.sync(declared=bad)

    def test_check_writes_nothing_and_exits_1_on_a_problem(self):
        import json
        import tempfile

        from django.core.management import call_command

        before = list(Simulation.objects.values_list("slug", "status", "name"))
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"declared": DECLARED, "observed": [{"container": "x", "host_port": 40055}]}, fh)
        with self.assertRaises(SystemExit) as caught:
            call_command("sims_sync", fh.name, "--check", stdout=__import__("io").StringIO())
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(list(Simulation.objects.values_list("slug", "status", "name")), before)

    def test_lab_desktops_are_protected_from_the_twin_builder(self):
        from deepgis_xr.apps.web.views.sims import lab_names, lab_ports
        self.sync()
        self.assertTrue({"moonfall", "digital-twin-moonfall", "kestrel"} <= lab_names())
        self.assertIn(40044, lab_ports())

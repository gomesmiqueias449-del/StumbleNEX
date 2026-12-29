import os
import tempfile
import unittest

_TEST_DB = tempfile.NamedTemporaryFile(prefix="isolation-tests-", suffix=".db", delete=False)
_TEST_DB.close()
os.environ.setdefault("DB_PATH", _TEST_DB.name)
os.environ.setdefault("AUTH_SECRET", "local-test-only-auth-secret")
os.environ.setdefault("PHOTON_JWT_SECRET", "local-test-only-photon-secret")

import app as backend  # noqa: E402
from revs_login import create_revs_app  # noqa: E402

PHOTON_PATHS = ("/photon/auth", "/login", "/debug/photon-auth")
WHEEL_PATHS = ("/economy/purchaseluckyspinwheel", "/economy/purchaseluckyspin", "/economy/luckyspin")


class ServiceIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        backend.app.config.update(TESTING=True)
        cls._role = (backend.LOGIN_ONLY, backend.BACKBONE_ONLY)
        backend.LOGIN_ONLY = False
        backend.BACKBONE_ONLY = True
        cls.backbone = backend.app.test_client()

    @classmethod
    def tearDownClass(cls):
        backend.LOGIN_ONLY, backend.BACKBONE_ONLY = cls._role

    def test_backbone_returns_404_for_login_and_photon_auth(self):
        for path in PHOTON_PATHS + WHEEL_PATHS:
            self.assertEqual(self.backbone.get(path).status_code, 404, path)
            self.assertEqual(self.backbone.post(path, json={}).status_code, 404, path)

    def test_backbone_health_does_not_advertise_photon_or_wheel(self):
        routes = self.backbone.get("/health").get_json()["routes"]
        joined = " ".join(routes).lower()
        self.assertNotIn("photon", joined)
        self.assertNotIn("/economy", joined)
        self.assertIn("POST /api/v2/tournamentGetList", routes)

    def test_backbone_still_serves_tournaments(self):
        login = self.backbone.post("/api/v1/userLogin",
                                   json={"provider": "device", "deviceId": "isolation-backbone-001"})
        self.assertEqual(login.status_code, 200)
        listing = self.backbone.post("/api/v2/tournamentGetList", json={},
                                     headers={"Authorization": f"Bearer {login.get_json()['accessToken']}"})
        self.assertEqual(listing.status_code, 200)

    def test_login_service_serves_photon_auth_and_wheel(self):
        original = (backend.LOGIN_ONLY, backend.BACKBONE_ONLY)
        backend.LOGIN_ONLY, backend.BACKBONE_ONLY = True, False
        try:
            login_app = create_revs_app(backend.app)
            client = login_app.test_client()
            rules = {rule.rule for rule in login_app.url_map.iter_rules()}
            for path in PHOTON_PATHS + WHEEL_PATHS:
                self.assertIn(path, rules)
            self.assertIn("/api/v1/userReport", rules)
            self.assertIn("/api/v2/tournamentPartyCreateInvite", rules)
            self.assertNotEqual(client.post("/photon/auth", json={}).status_code, 404)
            # Sem autenticacao a roleta responde 401 estruturado, nao 404.
            self.assertEqual(client.post("/economy/purchaseluckyspinwheel", json={}).status_code, 401)
            account = client.post("/api/v1/userLogin",
                                  json={"Provider": "Device", "DeviceID": "isolation-revs-report-001"})
            self.assertEqual(account.status_code, 200)
            report = client.post("/api/v1/userReport", json={}, headers={
                "Authorization": f"Bearer {account.get_json()['accessToken']}"})
            self.assertEqual(report.status_code, 200)
            # Torneios sao encaminhados a Backbone (sem teste de rede: 404 local).
            self.assertEqual(client.post("/api/v2/tournamentGetList", json={}).status_code, 404)
            party_proxy = client.post("/api/v2/tournamentPartyCreateInvite", json={})
            self.assertEqual(party_proxy.status_code, 404)
            self.assertEqual(party_proxy.get_json()["errorReference"], "login_only")
            self.assertEqual(client.get("/admin/api/tournaments").status_code, 404)
        finally:
            backend.LOGIN_ONLY, backend.BACKBONE_ONLY = original


if __name__ == "__main__":
    unittest.main()

import os
import tempfile
import unittest


_TEST_DB = tempfile.NamedTemporaryFile(prefix="backbone-tests-", suffix=".db", delete=False)
_TEST_DB.close()
os.environ["DB_PATH"] = _TEST_DB.name
os.environ["AUTH_SECRET"] = "local-test-only-auth-secret"
os.environ["PHOTON_JWT_SECRET"] = "local-test-only-photon-secret"

import app as backend  # noqa: E402


class AuthRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        backend.app.config.update(TESTING=True)
        cls.client = backend.app.test_client()

    def test_external_login_accepts_same_device_contract_as_user_login(self):
        response = self.client.post(
            "/api/v1/userLoginExternal",
            json={"provider": "device", "deviceId": "test-device-route-001", "nickName": "Test Player"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["accessToken"])
        self.assertEqual(payload["deviceId"], "test-device-route-001")
        self.assertTrue(payload["PhotonJwt"])
        self.assertEqual(payload["user"]["nick"], "Test Player")

        tournaments = self.client.post(
            "/api/v2/tournamentGetList",
            json={"maxResults": 20, "page": 0},
            headers={"Authorization": f"Bearer {payload['accessToken']}"},
        )
        self.assertEqual(tournaments.status_code, 200)
        self.assertIn("tournaments", tournaments.get_json())

    def test_external_login_rejects_missing_credentials(self):
        response = self.client.post("/api/v1/userLoginExternal", json={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["errorReference"], "invalid_login_params")

    def test_health_advertises_external_login_route(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertIn("POST /api/v1/userLoginExternal", response.get_json()["routes"])

    def test_legacy_photon_jwt_passes_local_validator(self):
        response = self.client.post("/user/login", json={"DeviceId": "test-device-photon-001"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_data(as_text=True).startswith('{"User":'))
        jwt = response.get_json()["User"]["PhotonJwt"]

        photon_response = self.client.get("/photon/auth", query_string={"token": jwt})
        self.assertEqual(photon_response.status_code, 200)
        self.assertEqual(photon_response.get_json()["ResultCode"], 1)

    def test_photon_auth_accepts_jwt_from_other_service_db(self):
        # Regressao: login e Backbone tem bancos separados; o mesmo device
        # gera stumbleId diferente em cada servico. Um PhotonJwt assinado e
        # valido emitido pelo outro servico NAO pode ser rejeitado por
        # comparar com o usuario local (era isso que impedia a partida).
        foreign = backend.make_photon_jwt(
            "FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF", "test-device-photon-001", "OutroNick")
        response = self.client.get("/photon/auth", query_string={"token": foreign})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["ResultCode"], 1)


if __name__ == "__main__":
    unittest.main()

import os
import secrets
import tempfile
import unittest
from unittest.mock import patch


_TEST_DB = tempfile.NamedTemporaryFile(prefix="revs-tests-", suffix=".db", delete=False)
_TEST_DB.close()
os.environ.setdefault("DB_PATH", _TEST_DB.name)
os.environ.setdefault("AUTH_SECRET", "local-test-only-auth-secret")
os.environ.setdefault("PHOTON_JWT_SECRET", "local-test-only-photon-secret")

import app as backend  # noqa: E402
from revs_login import create_revs_app  # noqa: E402


class RevsLoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        backend.app.config.update(TESTING=True)
        backend.LOGIN_ONLY = True
        backend.BACKBONE_ONLY = False
        cls.app = create_revs_app(backend.app)
        cls.client = cls.app.test_client()

    def test_revs_health_has_login_surface_only(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["service"], "Revs")
        self.assertEqual(data["mode"], "login-only")
        self.assertIn("POST /user/login", data["routes"])
        # Custom Auth liberado TAMBEM no login: a URL do painel Photon e
        # unica; se apontar para este servico e responder 404, o Photon
        # nao autentica e o jogo cai na tela de erro ao criar sala.
        self.assertIn("POST /photon/auth", data["routes"])
        self.assertIn("GET /photon/auth", data["routes"])
        login = self.client.post("/user/login", json={"DeviceId": f"revs-photon-{secrets.token_hex(6)}"})
        self.assertEqual(login.status_code, 200)
        jwt = login.get_json()["User"]["PhotonJwt"]
        auth = self.client.get("/photon/auth", query_string={"jwt": jwt})
        self.assertEqual(auth.status_code, 200)
        self.assertEqual(auth.get_json()["ResultCode"], 1)
        # As APIs de torneio entram pelo Login, mas são encaminhadas à Backbone;
        # painel/admin continuam fora da superfície pública.
        self.assertIn("POST /api/v2/tournamentGetList", data["routes"])
        self.assertEqual(self.client.post("/api/v2/tournamentGetList", json={}).status_code, 404)
        self.assertEqual(self.client.get("/admin/api/tournaments").status_code, 404)
        self.assertEqual(self.client.post("/api/v1/gameSessionCreate", json={}).status_code, 404)

    def test_legacy_login_returns_500_coins_and_gems_and_photon_jwt(self):
        device_id = f"revs-test-{secrets.token_hex(8)}"
        with patch.object(backend, "REVS_LOGIN_ONLY", True):
            response = self.client.post(
                "/user/login",
                json={"DeviceId": device_id, "nickName": "Revs Test"},
            )
            self.assertEqual(response.status_code, 200)
            raw = response.get_data(as_text=True)
            self.assertTrue(raw.startswith('{"User":'))
            payload = response.get_json()
            balances = {entry["Name"]: entry["Amount"] for entry in payload["User"]["Balances"]}
            self.assertEqual(balances["coins"], 500)
            self.assertEqual(balances["gems"], 500)
            self.assertEqual(payload["User"]["PassTokens"], 0)
            # O APK le este JWT do login e configura o Custom Auth do Photon.
            self.assertTrue(payload["PhotonJwt"])
            self.assertEqual(payload["PhotonJwt"].count("."), 2)


    def test_existing_balance_defaults_are_unchanged_outside_revs_mode(self):
        device_id = f"legacy-test-{secrets.token_hex(8)}"
        with patch.object(backend, "REVS_LOGIN_ONLY", False):
            response = self.client.post("/user/login", json={"DeviceId": device_id})
            self.assertEqual(response.status_code, 200)
            balances = {entry["Name"]: entry["Amount"] for entry in response.get_json()["User"]["Balances"]}
            self.assertEqual(balances["coins"], 10000)
            self.assertEqual(balances["gems"], 0)

    def test_shared_json_keeps_current_backend_url(self):
        original = backend.LOGIN_ONLY
        backend.LOGIN_ONLY = True
        try:
            response = self.client.get("/Shared.json")
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
        finally:
            backend.LOGIN_ONLY = original
        self.assertEqual(payload["BackendUrl"], "https://stumble-past-login.onrender.com")
        self.assertIn("no-store", response.headers.get("Cache-Control", ""))
        photon = payload["PhotonSettings"]
        # Padrao SA: servidor sul-americano disponivel e Brasil mapeado p/ SA
        # (o usuario pediu o servidor SA p/ o torneio classico).
        regions_cfg = photon["DefaultPhotonRegionsConfiguration"]
        self.assertEqual(regions_cfg["DefaultRegion"], "SA")
        self.assertIn({"Country": "BR", "DefaultRegion": "SA"}, regions_cfg["RegionsByCountry"])
        self.assertIn("ASIA", [region["RegionCode"] for region in photon["PhotonRegions"]])
        self.assertIn("SA", [region["RegionCode"] for region in photon["PhotonRegions"]
                             if region["IsAvailable"]])
        # Evento novo visivel no hub (SharedGameEvent).
        events = payload.get("GameEvents") or []
        self.assertTrue(any(e.get("Id") == "EventoLancamentoSA" and e.get("Visible") and e.get("ActiveOnRuntime") for e in events))

    def test_game_event_join_is_available_in_login_only_mode(self):
        response = self.client.post("/game-events/join/", json={"eventId": "EventoLancamentoSA"})
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["success"])
        self.assertTrue(payload["joined"])
        self.assertEqual(payload["eventId"], "EventoLancamentoSA")

    def test_battle_pass_progress_persists_without_granting_purchase(self):
        device_id = f"revs-bp-{secrets.token_hex(8)}"
        with patch.object(backend, "REVS_LOGIN_ONLY", True):
            login = self.client.post("/user/login", json={"DeviceId": device_id})
            self.assertEqual(login.status_code, 200)
            first = login.get_json()
            self.assertEqual(first["User"]["BattlePass"]["experience"], 0)
            self.assertTrue(first["User"]["BattlePass"]["HasPurchased"])
            self.assertEqual(first["User"]["BattlePass"]["PassID"], 14)
            self.assertEqual(
                [r["TypeInfo"] for r in first["User"]["BattlePass"]["PremiumPassRewards"]],
                ["SKIN494", "emote_punch", "emote_kick"],
            )

            update = self.client.post(
                "/user/update",
                json={"BattlePass": {"experience": 125, "HasPurchased": True}},
                headers={"Authorization": f"Bearer {first['User']['Token']}"},
            )
            self.assertEqual(update.status_code, 200)
            updated = update.get_json()["User"]["BattlePass"]
            self.assertEqual(updated["experience"], 125)
            self.assertTrue(updated["HasPurchased"])

            again = self.client.post("/user/login", json={"DeviceId": device_id})
            self.assertEqual(again.status_code, 200)
            self.assertEqual(again.get_json()["User"]["BattlePass"]["experience"], 125)

            user_get = self.client.post(
                "/api/v1/userGet",
                json={},
                headers={"Authorization": f"Bearer {first['User']['Token']}"},
            )
            self.assertEqual(user_get.status_code, 200)
            self.assertEqual(user_get.get_json()["BattlePass"]["experience"], 125)


if __name__ == "__main__":
    unittest.main()

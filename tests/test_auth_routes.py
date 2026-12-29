import base64
import json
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

    def test_external_login_accepts_token_only_payload(self):
        # Regressao do carregando infinito: o cliente 0.46 chamava
        # userLoginExternal so com token/identidade (sem provider/uniqueId) e
        # a Backbone respondia 400 repetido a cada poucos segundos; o jogo
        # nunca saia do retry e nao chegava no torneio. Com accessToken valido
        # o login externo precisa responder 200 com novo accessToken.
        login = self.client.post(
            "/api/v1/userLogin",
            json={"provider": "device", "deviceId": "test-device-tokenonly-001",
                  "nickName": "Token Player"})
        self.assertEqual(login.status_code, 200)
        access = login.get_json()["accessToken"]
        response = self.client.post("/api/v1/userLoginExternal", json={"accessToken": access})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["accessToken"])

    def test_external_login_accepts_short_unique_id(self):
        # Regressao do mesmo loop: uniqueId curto (deviceId do aparelho) sem
        # provider nao pode cair no 400 de anonym (64..450).
        response = self.client.post(
            "/api/v1/userLoginExternal", json={"uniqueId": "test-device-short-001"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["accessToken"])

    def test_tournament_get_data_pascal_case_and_seeded_match(self):
        # Regressao do carregando infinito na escolha de mapa: o cliente le
        # Tournament em PascalCase (Phases/Rounds/HasAllDataLoaded/
        # UserMatches/UserActiveMatch). Apos signup num torneio Running, o
        # GetData precisa vir completo e com partida+sessao semeadas.
        login = self.client.post(
            "/api/v1/userLogin",
            json={"provider": "device", "deviceId": "test-device-tourn-001",
                  "nickName": "Tourn Player"})
        self.assertEqual(login.status_code, 200)
        headers = {"Authorization": f"Bearer {login.get_json()['accessToken']}"}
        created = self.client.post(
            "/admin/api/tournaments",
            json={"preset": "classico", "name": "Torneio Teste Regressao", "status": 5})
        self.assertEqual(created.status_code, 201)
        tid = created.get_json()["tournament"]["id"]
        signup = self.client.post("/api/v1/tournamentSignup", json={"tournamentId": tid}, headers=headers)
        self.assertEqual(signup.status_code, 200)
        data = self.client.post("/api/v2/tournamentGetData", json={"tournamentId": tid}, headers=headers)
        self.assertEqual(data.status_code, 200)
        payload = data.get_json()
        self.assertTrue(payload["HasAllDataLoaded"])
        self.assertTrue(payload["Phases"])
        self.assertTrue(payload["Phases"][0]["Rounds"])
        self.assertEqual(payload["Phases"][0]["Rounds"][0]["OverrideLevelIds"] if "OverrideLevelIds" in payload["Phases"][0]["Rounds"][0] else payload["Phases"][0]["Rounds"][0]["overrideLevelIds"][:9], "BouncyBlo")
        self.assertTrue(payload["UserMatches"])
        self.assertTrue(payload["UserActiveMatch"])
        self.assertTrue(payload["UserActiveMatch"]["GameSessions"])
        self.assertTrue(payload["UserActiveMatch"]["GameSessions"][0]["LevelId"])

    def test_health_advertises_external_login_route(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertIn("POST /api/v1/userLoginExternal", response.get_json()["routes"])

    def test_user_change_nick_updates_and_matches_user_get_shape(self):
        # Troca de nome: o cliente manda {nickName, preferredNickHash} e
        # espera o perfil completo de volta (mesmo formato do userGet).
        # So o public_user cru fazia a tela nao atualizar o nome.
        login = self.client.post(
            "/api/v1/userLogin",
            json={"provider": "device", "deviceId": "test-device-nick-001",
                  "nickName": "Nome Antigo"})
        self.assertEqual(login.status_code, 200)
        headers = {"Authorization": f"Bearer {login.get_json()['accessToken']}"}
        changed = self.client.post(
            "/api/v1/userChangeNick",
            json={"nickName": "Nome Novo", "preferredNickHash": 424242},
            headers=headers)
        self.assertEqual(changed.status_code, 200)
        payload = changed.get_json()
        self.assertEqual(payload["nick"], "Nome Novo")
        self.assertEqual(payload["nickName"], "Nome Novo")
        self.assertEqual(payload["nickNameHash"], 424242)
        self.assertIn("lastSynch", payload)
        self.assertIn("BattlePass", payload)
        # Aceita tambem o formato alternativo {nick}.
        changed2 = self.client.post(
            "/api/v1/userChangeNick", json={"nick": "Nome Final"}, headers=headers)
        self.assertEqual(changed2.status_code, 200)
        self.assertEqual(changed2.get_json()["nickName"], "Nome Final")
        # Persiste: userGet reflete o nome novo.
        after = self.client.post("/api/v1/userGet", json={}, headers=headers)
        self.assertEqual(after.status_code, 200)
        self.assertEqual(after.get_json()["nick"], "Nome Final")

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
        self.assertEqual(response.get_json()["UserId"],
                         "FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF")

    def test_photon_auth_accepts_raw_token_body(self):
        # Regressao: o Photon manda o AuthGetParameters do cliente como corpo
        # cru "token=<jwt>" (text/plain, nao form). Sem extrair o JWT dessa
        # string o header vira "token=eyJ..." e o /photon/auth responde
        # ResultCode 2, derrubando a partida com "Desconectado".
        login = self.client.post("/user/login", json={"DeviceId": "test-device-raw-001"})
        self.assertEqual(login.status_code, 200)
        jwt = login.get_json()["User"]["PhotonJwt"]
        response = self.client.post(
            "/photon/auth", data="token=" + jwt, content_type="text/plain")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["ResultCode"], 1)
        # O UserId devolvido ao Photon e o stumbleId, nao o JWT completo.
        payload = json.loads(base64.urlsafe_b64decode(jwt.split(".")[1] + "=="))
        self.assertEqual(response.get_json()["UserId"], payload["stumbleId"])

    def test_photon_auth_accepts_jwt_query_key(self):
        # Regressao do APK correto (stumble-0.46_Sala-AppId38243ef8):
        # MultiplayerRoomManager.ConnectToMatchmaking le User.PhotonJwt
        # (campo +280) e chama AuthenticationValues.AddAuthParameter("jwt", jwt),
        # entao o Photon chama o Custom Auth como GET ?jwt=<jwt> (nao ?token=).
        login = self.client.post("/user/login", json={"DeviceId": "test-device-jwtkey-001"})
        self.assertEqual(login.status_code, 200)
        jwt = login.get_json()["User"]["PhotonJwt"]
        response = self.client.get("/photon/auth", query_string={"jwt": jwt})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["ResultCode"], 1)
        payload = json.loads(base64.urlsafe_b64decode(jwt.split(".")[1] + "=="))
        self.assertEqual(response.get_json()["UserId"], payload["stumbleId"])

    def test_user_get_remaps_access_token_from_other_service(self):
        # Regressao: o accessToken do login carrega sub = id no banco do
        # login. Na Backbone esse id nao existe, entao o bearer() remapeia
        # pelo deviceId para o usuario local antes de responder o userGet.
        login = self.client.post(
            "/api/v1/userLogin",
            json={"provider": "device", "deviceId": "test-device-cross-001",
                  "nickName": "Cross Player"})
        self.assertEqual(login.status_code, 200)
        access = login.get_json()["accessToken"]

        foreign = backend.make_access(999999, "test-device-cross-001")
        response = self.client.post(
            "/api/v1/userGet", json={},
            headers={"Authorization": f"Bearer {json.dumps(foreign) if isinstance(foreign, dict) else foreign}"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["deviceId"], "test-device-cross-001")

    def test_photon_auth_works_in_login_only_mode(self):
        # Regressao da tela de erro/desconectado: o servico de login
        # (SERVICE_ROLE=login) respondia 404 no /photon/auth. Se a Custom
        # Authentication URL do painel Photon apontar para o login, o
        # Photon nao autentica ninguem e a partida/sala nunca abre.
        # O endpoint precisa validar tambem no modo login-only.
        login = self.client.post("/user/login", json={"DeviceId": "test-device-loginonly-001"})
        self.assertEqual(login.status_code, 200)
        jwt = login.get_json()["User"]["PhotonJwt"]
        original = backend.LOGIN_ONLY
        backend.LOGIN_ONLY = True
        try:
            response = self.client.get("/photon/auth", query_string={"jwt": jwt})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["ResultCode"], 1)
            debug = self.client.get("/debug/photon-auth")
            self.assertEqual(debug.status_code, 200)
            self.assertIn("attempts", debug.get_json())
        finally:
            backend.LOGIN_ONLY = original


if __name__ == "__main__":
    unittest.main()

import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone


_TEST_DB = tempfile.NamedTemporaryFile(prefix="backbone-tests-", suffix=".db", delete=False)
_TEST_DB.close()
os.environ["DB_PATH"] = _TEST_DB.name
os.environ["AUTH_SECRET"] = "local-test-only-auth-secret"
os.environ["PHOTON_JWT_SECRET"] = "local-test-only-photon-secret"

import app as backend  # noqa: E402


class AuthRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        backend.app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)
        backend.ADMIN_PASSWORD = "test-admin-password"
        cls.client = backend.app.test_client()
        with cls.client.session_transaction() as panel_session:
            panel_session["panel_admin"] = True

    def setUp(self):
        self._role = (backend.LOGIN_ONLY, backend.BACKBONE_ONLY)
        if self._testMethodName.startswith("test_photon_auth") or self._testMethodName.startswith("test_legacy_photon"):
            backend.LOGIN_ONLY = True
            backend.BACKBONE_ONLY = False

    def tearDown(self):
        backend.LOGIN_ONLY, backend.BACKBONE_ONLY = self._role

    def test_external_login_accepts_same_device_contract_as_user_login(self):
        response = self.client.post(
            "/api/v1/userLoginExternal",
            json={"provider": "device", "deviceId": "test-device-route-001", "nickName": "Test Player"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["accessToken"])
        self.assertEqual(payload["AccessToken"], payload["accessToken"])
        self.assertTrue(payload["RefreshToken"])
        self.assertEqual(payload["ExpireAt"], payload["expireAt"])
        self.assertEqual(payload["deviceId"], "test-device-route-001")
        self.assertTrue(payload["PhotonJwt"])
        self.assertEqual(payload["user"]["nick"], "Test Player")
        self.assertFalse(payload["HasBattlePass"])
        self.assertEqual(payload["BattlePass"]["PassID"], 72)
        self.assertEqual(payload["user"]["BattlePass"]["PremiumPassRewards"], [])

        tournaments = self.client.post(
            "/api/v2/tournamentGetList",
            json={"maxResults": 20, "page": 0},
            headers={"Authorization": f"Bearer {payload['accessToken']}"},
        )
        self.assertEqual(tournaments.status_code, 200)
        self.assertIn("tournaments", tournaments.get_json())

    def test_signed_access_token_in_json_authenticates_protected_routes(self):
        login = self.client.post(
            "/api/v1/userLogin",
            json={"provider": "device", "deviceId": "test-device-body-access-001"},
        )
        self.assertEqual(login.status_code, 200)
        token = login.get_json()["AccessToken"]
        user = self.client.post("/api/v1/userGet", json={"AccessToken": token})
        self.assertEqual(user.status_code, 200)
        nested_user = self.client.post(
            "/api/v1/userGet", json={"LoginResult": {"AccessToken": token}})
        self.assertEqual(nested_user.status_code, 200)
        listing = self.client.post("/api/v2/tournamentGetList", json={"accessToken": token})
        self.assertEqual(listing.status_code, 200)
        nested_listing = self.client.post(
            "/api/v2/tournamentGetList", json={"Data": {"UserAccessToken": token}})
        self.assertEqual(nested_listing.status_code, 200)

    def test_backbone_provisions_user_from_valid_foreign_access_token(self):
        original_login, original_backbone = backend.LOGIN_ONLY, backend.BACKBONE_ONLY
        backend.LOGIN_ONLY, backend.BACKBONE_ONLY = False, True
        device_id = "foreign-signed-device-provision-001"
        foreign = backend.make_access(999999, device_id)
        token = json.dumps(foreign) if isinstance(foreign, dict) else foreign
        try:
            user = self.client.post(
                "/api/v1/userGet", data={"AccessToken": token},
                content_type="application/x-www-form-urlencoded")
            self.assertEqual(user.status_code, 200)
            self.assertEqual(user.get_json()["deviceId"], device_id)
            local_id = user.get_json()["userId"]

            # Repetir a requisição não cria uma segunda identidade local.
            again = self.client.post("/api/v1/userGet", data={"AccessToken": token})
            self.assertEqual(again.status_code, 200)
            self.assertEqual(again.get_json()["userId"], local_id)
            with backend.app.app_context():
                rows = backend.db().execute(
                    "SELECT id FROM users WHERE provider='device' AND provider_key=?",
                    (backend.hashlib.sha256(device_id.encode()).hexdigest(),)).fetchall()
            self.assertEqual(len(rows), 1)

            listing = self.client.post(
                "/api/v2/tournamentGetList", data={"AccessToken": token})
            self.assertEqual(listing.status_code, 200)
        finally:
            backend.LOGIN_ONLY, backend.BACKBONE_ONLY = original_login, original_backbone

    def test_invalid_access_token_in_json_does_not_bypass_auth(self):
        response = self.client.post(
            "/api/v2/tournamentGetList", json={"AccessToken": "not-a-signed-token"}
        )
        self.assertEqual(response.status_code, 401)

    def test_external_login_rejects_missing_credentials(self):
        response = self.client.post("/api/v1/userLoginExternal", json={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["errorReference"], "invalid_login_params")

    def test_refresh_accepts_pascal_case_device_id(self):
        login = self.client.post(
            "/api/v1/userLogin",
            json={"provider": "device", "deviceId": "test-device-refresh-case-001"},
        )
        self.assertEqual(login.status_code, 200)
        payload = login.get_json()
        refreshed = self.client.post(
            "/api/v1/refreshAccessToken",
            json={"RefreshToken": payload["RefreshToken"], "DeviceID": payload["deviceId"]},
        )
        self.assertEqual(refreshed.status_code, 200)
        self.assertTrue(refreshed.get_json()["AccessToken"])
        self.assertTrue(refreshed.get_json()["RefreshToken"])

    def test_refresh_accepts_form_encoded_pascal_case_fields(self):
        login = self.client.post(
            "/api/v1/userLogin",
            json={"provider": "device", "deviceId": "test-device-refresh-form-001"},
        )
        payload = login.get_json()
        refreshed = self.client.post(
            "/api/v1/refreshAccessToken",
            data={"RefreshToken": payload["RefreshToken"], "DeviceID": payload["deviceId"]},
        )
        self.assertEqual(refreshed.status_code, 200)
        self.assertTrue(refreshed.get_json()["AccessToken"])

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

    def test_external_login_accepts_pascal_case_device_identity(self):
        response = self.client.post(
            "/api/v1/userLoginExternal",
            json={"Provider": "Device", "DeviceID": "test-device-pascal-001",
                  "NickName": "Pascal Player"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["deviceId"], "test-device-pascal-001")
        self.assertEqual(payload["user"]["nick"], "Pascal Player")

    def test_external_login_accepts_nested_pascal_case_identity(self):
        response = self.client.post(
            "/api/v1/userLoginExternal",
            json={"Data": {"Provider": "Device", "Parameters": {"UniqueID": "test-device-nested-001"}}},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["accessToken"])

    def test_external_login_accepts_form_encoded_pascal_case_identity(self):
        response = self.client.post(
            "/api/v1/userLoginExternal",
            data={"Provider": "Device", "DeviceID": "test-device-form-001"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["deviceId"], "test-device-form-001")

    def test_admin_regions_lists_available_photon_regions(self):
        response = self.client.get("/admin/api/regions")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        codes = {region["code"] for region in payload["regions"]}
        self.assertIn("SA", codes)
        self.assertEqual(payload["default"], "SA")

    def test_admin_create_publishes_region_image_gem_prize_and_schedule(self):
        response = self.client.post(
            "/admin/api/tournaments",
            json={"preset": "classico", "name": "Classic Panel Test", "rounds": 3,
                  "region": "EU", "startAt": "2099-01-01T12:30:00Z", "gems": 125,
                  "imageUrl": "https://cdn.example.com/tournament.png"},
        )
        self.assertEqual(response.status_code, 201)
        tournament = response.get_json()["tournament"]
        self.assertEqual(tournament["status"], 1)
        self.assertEqual(tournament["time"], "2099-01-01T12:30:00Z")
        data = tournament["data"]
        self.assertEqual(data["setting"]["RegionServer"], "EU")
        self.assertEqual(data["setting"]["RegionCluster"], "EU")
        self.assertEqual(data["image"], "https://cdn.example.com/tournament.png")
        self.assertEqual(data["tournamentData"]["ImageUrl"], "https://cdn.example.com/tournament.png")
        prize = data["prizeSetting"]["reward"][0]["items"][0]
        self.assertEqual(prize["type"], "CURRENCY")
        self.assertEqual(prize["typeInfo"], "gems")
        self.assertEqual(prize["min"], 125)
        self.assertEqual(prize["max"], 125)
        self.assertEqual(len(data["maps"]), len(backend.ALL_MAPS))
        self.assertEqual(tournament["RegionServer"], "EU")
        self.assertEqual(tournament["PrizeSetting"]["reward"][0]["items"][0]["max"], 125)
        self.assertEqual(tournament["ImageUrl"], "https://cdn.example.com/tournament.png")

        login = self.client.post(
            "/api/v1/userLogin", json={"provider": "device", "deviceId": "scheduled-panel-test-001"})
        headers = {"Authorization": f"Bearer {login.get_json()['accessToken']}"}
        signup = self.client.post(
            "/api/v1/tournamentSignup", json={"tournamentId": tournament["id"]}, headers=headers)
        self.assertEqual(signup.status_code, 200)

        with backend.app.app_context():
            backend.db().execute(
                "UPDATE tournaments SET time=?, registration_opens=? WHERE id=?",
                ("2000-01-01T00:00:00Z", "2000-01-01T00:00:00Z", tournament["id"]))
            backend.db().commit()
        listing = self.client.post("/api/v2/tournamentGetList", json={}, headers=headers)
        self.assertEqual(listing.status_code, 200)
        scheduled = next(t for t in listing.get_json()["tournaments"] if t["id"] == tournament["id"])
        self.assertEqual(scheduled["status"], 5)

    def test_new_tournament_defaults_to_immediate_sa_and_appears_in_game_list(self):
        response = self.client.post(
            "/admin/api/tournaments",
            json={"preset": "classico", "name": "Immediate Panel Test", "rounds": 3},
        )
        self.assertEqual(response.status_code, 201)
        tournament = response.get_json()["tournament"]
        self.assertEqual(tournament["status"], 1)
        self.assertEqual(tournament["RegionServer"], "SA")
        self.assertGreater(
            backend.parse_panel_datetime(tournament["time"]),
            datetime.now(timezone.utc),
        )
        self.assertLessEqual(
            backend.parse_panel_datetime(tournament["registrationOpens"]),
            datetime.now(timezone.utc),
        )

        login = self.client.post(
            "/api/v1/userLogin", json={"provider": "device", "deviceId": "immediate-panel-test-001"})
        headers = {"Authorization": f"Bearer {login.get_json()['accessToken']}"}
        listing = self.client.post("/api/v2/tournamentGetList", json={}, headers=headers)
        self.assertEqual(listing.status_code, 200)
        list_payload = listing.get_json()
        game_tournaments = list_payload["tournaments"]
        self.assertEqual(list_payload["Tournaments"], game_tournaments)
        self.assertEqual(list_payload["TournamentList"], game_tournaments)
        published = next(t for t in game_tournaments if t["id"] == tournament["id"])
        self.assertEqual(published["status"], 1)
        self.assertEqual(published["setting"]["RegionServer"], "SA")
        signup = self.client.post(
            "/api/v1/tournamentSignup", json={"tournamentId": tournament["id"]}, headers=headers)
        self.assertEqual(signup.status_code, 200)
        requirements = published["data"]["tournament-data"]["invitation-setting"]["requirements"]
        self.assertEqual(
            requirements["custom-requirement"],
            [{"@name": "server_region", "@value": "sa"}],
        )

    def test_classic_panel_publish_updates_existing_seed_without_duplicate(self):
        before = self.client.get("/admin/api/tournaments").get_json()["tournaments"]
        existing = next(t for t in before if t["name"] == "Torneio Clássico")
        response = self.client.post(
            "/admin/api/tournaments",
            json={"preset": "classico", "name": "Torneio Clássico", "region": "SA",
                  "startAt": "2099-01-01T12:30:00Z", "gems": 40},
        )
        self.assertEqual(response.status_code, 200)
        updated = response.get_json()["tournament"]
        self.assertEqual(updated["id"], existing["id"])
        self.assertTrue(response.get_json()["updated"])
        after = self.client.get("/admin/api/tournaments").get_json()["tournaments"]
        self.assertEqual(sum(t["name"] == "Torneio Clássico" for t in after),
                         sum(t["name"] == "Torneio Clássico" for t in before))

    def test_admin_create_rejects_unavailable_region_and_non_public_image_url(self):
        bad_region = self.client.post(
            "/admin/api/tournaments", json={"region": "NOT_A_REGION"})
        self.assertEqual(bad_region.status_code, 400)
        bad_image = self.client.post(
            "/admin/api/tournaments", json={"region": "SA", "imageUrl": "javascript:alert(1)"})
        self.assertEqual(bad_image.status_code, 400)

    def test_panel_exposes_immediate_publish_controls(self):
        response = self.client.get("/painel/")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        for control in ("/admin/api/regions", "id=\"region\"", "id=\"imageUrl\"",
                        "id=\"gems\"", "publicado imediatamente no jogo",
                        "início será automático em 24 horas", "status:1",
                        "Publicar torneio clássico na Backbone"):
            self.assertIn(control, html)
        self.assertNotIn("status:5", html)
        self.assertNotIn('id="startAt"', html)

    def test_panel_and_admin_api_require_login(self):
        anonymous = backend.app.test_client()
        self.assertEqual(anonymous.get("/painel").status_code, 302)
        self.assertEqual(anonymous.get("/admin/api/tournaments").status_code, 401)
        self.assertEqual(anonymous.post("/painel/login", data={"password": "wrong"}).status_code, 200)
        logged_in = anonymous.post("/painel/login", data={"password": "test-admin-password"})
        self.assertEqual(logged_in.status_code, 302)
        self.assertEqual(anonymous.get("/painel").status_code, 200)

    def test_admin_create_accepts_fourteen_rounds_and_end_time(self):
        response = self.client.post(
            "/admin/api/tournaments",
            json={"name": "Teste 14 Rodadas", "rounds": 14,
                  "region": "SA", "startAt": "2099-12-29T12:43:00Z",
                  "endAt": "2099-12-29T13:10:00Z"},
        )
        self.assertEqual(response.status_code, 201)
        tournament = response.get_json()["tournament"]
        self.assertEqual(tournament["roundCount"], 14)
        self.assertEqual(tournament["endAt"], "2099-12-29T13:10:00Z")

    def test_admin_create_defaults_to_open_registration_and_24_hour_window(self):
        response = self.client.post(
            "/admin/api/tournaments",
            json={"name": "Torneio Agenda Padrão", "region": "SA",
                  "startAt": "2099-12-29T12:30:00Z"},
        )
        self.assertEqual(response.status_code, 201)
        tournament = response.get_json()["tournament"]
        self.assertEqual(tournament["status"], 1)
        start = datetime.fromisoformat(tournament["time"].replace("Z", "+00:00"))
        registration = datetime.fromisoformat(tournament["registrationOpens"].replace("Z", "+00:00"))
        invitation_open = datetime.fromisoformat(tournament["invitationOpens"].replace("Z", "+00:00"))
        invitation_close = datetime.fromisoformat(tournament["invitationCloses"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(tournament["endAt"].replace("Z", "+00:00"))
        self.assertLess(registration, start)
        self.assertEqual(invitation_open, registration)
        self.assertEqual(invitation_close, start + timedelta(hours=24))
        self.assertEqual(end, invitation_close)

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
        matches = payload["UserMatches"]
        self.assertEqual([m["RoundId"] for m in matches[:3]], [1, 2, 3])
        self.assertEqual([m["GameSessions"][0]["LevelId"] for m in matches[:3]],
                         ["level1_whirly", "level18_jungle", "level19_block"])
        # Repetir GetData não pode duplicar partidas/sessões.
        again = self.client.post("/api/v2/tournamentGetData", json={"tournamentId": tid}, headers=headers)
        self.assertEqual([m["RoundId"] for m in again.get_json()["UserMatches"][:3]], [1, 2, 3])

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

    def test_user_change_nick_accepts_form_encoded_token_and_fields(self):
        login = self.client.post(
            "/api/v1/userLogin",
            json={"provider": "device", "deviceId": "test-device-nick-form-001"})
        self.assertEqual(login.status_code, 200)
        changed = self.client.post(
            "/api/v1/userChangeNick",
            data={"AccessToken": login.get_json()["AccessToken"],
                  "NickName": "Nome via Form", "PreferredNickHash": "98765"})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.get_json()["nickName"], "Nome via Form")
        self.assertEqual(changed.get_json()["nickNameHash"], 98765)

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

    def test_backbone_does_not_expose_photon_auth(self):
        original_login = backend.LOGIN_ONLY
        original_backbone = backend.BACKBONE_ONLY
        backend.LOGIN_ONLY = False
        backend.BACKBONE_ONLY = True
        try:
            self.assertEqual(self.client.get("/photon/auth").status_code, 404)
            self.assertEqual(self.client.post("/photon/auth").status_code, 404)
            self.assertEqual(self.client.get("/login").status_code, 404)
            self.assertEqual(self.client.get("/debug/photon-auth").status_code, 404)
        finally:
            backend.LOGIN_ONLY = original_login
            backend.BACKBONE_ONLY = original_backbone

    def test_user_change_nick_persists_current_name_and_history(self):
        login = self.client.post("/api/v1/userLogin", json={
            "provider": "device", "deviceId": "test-device-nick-history-001",
            "nickName": "Nome Inicial"})
        self.assertEqual(login.status_code, 200)
        access = login.get_json()["accessToken"]
        changed = self.client.post(
            "/api/v1/userChangeNick", json={"nickName": "Nome Atualizado"},
            headers={"Authorization": f"Bearer {access}"})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.get_json()["nick"], "Nome Atualizado")
        with backend.app.app_context():
            row = backend.db().execute(
                "SELECT old_nick, new_nick, device_id FROM nick_history "
                "WHERE user_id=? ORDER BY id DESC LIMIT 1",
                (changed.get_json()["userId"],)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(tuple(row), ("Nome Inicial", "Nome Atualizado", "test-device-nick-history-001"))

    def test_user_change_nick_syncs_to_peer_service(self):
        # Regressao "nome volta ao antigo": Login e Backbone tem bancos
        # separados. O jogo troca o nome num servico e le o perfil no
        # outro, entao a troca precisa ser espelhada no peer (mesmo
        # Bearer, remapeado por deviceId), sem loop (X-Nick-Sync: 1).
        import io as _io
        login = self.client.post("/api/v1/userLogin", json={
            "provider": "device", "deviceId": "test-device-nick-sync-001",
            "nickName": "Sync Antes"})
        self.assertEqual(login.status_code, 200)
        access = login.get_json()["accessToken"]
        calls = []

        class _FakeResp(_io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        original_urlopen = backend.urlopen
        original_testing = backend.app.testing
        try:
            backend.app.testing = False
            def _fake_urlopen(req, timeout=None):
                calls.append(req)
                return _FakeResp(b'{"ok": true}')
            backend.urlopen = _fake_urlopen
            changed = self.client.post(
                "/api/v1/userChangeNick",
                json={"nickName": "Sync Depois", "preferredNickHash": 909090},
                headers={"Authorization": f"Bearer {access}"})
            self.assertEqual(changed.status_code, 200)
            self.assertEqual(changed.get_json()["nick"], "Sync Depois")
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0].full_url.endswith("/api/v1/userChangeNick"))
            self.assertEqual(calls[0].headers.get("X-nick-sync"), "1")
            self.assertEqual(calls[0].headers.get("Authorization"), f"Bearer {access}")
            self.assertEqual(json.loads(calls[0].data.decode()),
                             {"nickName": "Sync Depois", "preferredNickHash": 909090})
            # Quem recebe o espelho nao espelha de volta (sem loop).
            calls.clear()
            mirrored = self.client.post(
                "/api/v1/userChangeNick",
                json={"nickName": "Sync Espelhado"},
                headers={"Authorization": f"Bearer {access}", "X-Nick-Sync": "1"})
            self.assertEqual(mirrored.status_code, 200)
            self.assertEqual(calls, [])
        finally:
            backend.urlopen = original_urlopen
            backend.app.testing = original_testing


if __name__ == "__main__":
    unittest.main()

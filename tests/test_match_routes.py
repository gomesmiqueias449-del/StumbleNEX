import json
import os
import secrets
import tempfile
import unittest
from unittest.mock import patch

_TEST_DB = tempfile.NamedTemporaryFile(prefix="match-tests-", suffix=".db", delete=False)
_TEST_DB.close()
os.environ.setdefault("DB_PATH", _TEST_DB.name)
os.environ.setdefault("AUTH_SECRET", "local-test-only-auth-secret")
os.environ.setdefault("PHOTON_JWT_SECRET", "local-test-only-photon-secret")

import app as backend  # noqa: E402
import match  # noqa: E402
from revs_login import create_revs_app  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHARED = json.load(open(os.path.join(ROOT, "Shared.login.json"), encoding="utf-8"))

LOBBY_GET = ("/onlinecheck", "/matchmaking/filter", "/matchmaking/filter/?deviceId=x",
             "/discoverability/interactions", "/playcount?matchIds=StumbleSeek_1_16_080824",
             "/bots", "/user/config", "/feature-flags", "/missions", "/user/news",
             "/highscore/crowns/list", "/highscore/rank/list", "/game-events/me", "/round/check")
ROUND_POSTS = ("/round/finish/v4/1", "/round/finish/v4", "/round/finish/v3/2", "/round/finish/v3",
               "/round/eventfinish/v4/1", "/round/eventfinish/v3/1",
               "/round/eventfinish/v3/SA/73ce7592-a817-42ff-8e4a-660418a96536/x/EventoBlockDash1v1SA",
               "/round/customroundfinish/SA/1/2")


class MatchRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        backend.app.config.update(TESTING=True)
        backend.LOGIN_ONLY = True
        backend.BACKBONE_ONLY = False
        cls.app = create_revs_app(backend.app)
        cls.client = cls.app.test_client()

    def _login(self):
        device_id = f"match-{secrets.token_hex(8)}"
        with patch.object(backend, "REVS_LOGIN_ONLY", True):
            login = self.client.post("/user/login", json={"DeviceId": device_id, "nickName": "Mapa"})
        user = login.get_json()["User"]
        header = json.dumps({"DeviceId": user["DeviceId"], "StumbleId": user["StumbleId"],
                             "Token": user["Token"], "Username": user["Username"], "Id": user["Id"]})
        return user, {"Authorization": header}

    def test_login_unlocks_all_catalog_cosmetics_and_persists_them(self):
        user, _headers = self._login()
        # Excecao de proposito (pedido do dono do jogo): a skin comum
        # Inmate 613 (SKIN40) fica bloqueada para testar a roleta; todo o
        # resto do catalogo continua sendo desbloqueado no login.
        catalog = {
            "Skins": {row["SkinID"] for row in SHARED["Skins_v4"]}
                     - set(backend.wheel.BLOCKED_CATALOG_ITEMS.get("SKIN", set())),
            "Emotes": {row["ID"] for row in SHARED["Emotes_v2"]},
            "Animations": {row["ID"] for row in SHARED["Animations_v2"]},
            "Footsteps": {row["ID"] for row in SHARED["Footsteps_v2"]},
        }
        with backend.app.app_context():
            persisted = backend.wheel.inventory(backend.db(), user["Id"])
            for field, expected in catalog.items():
                item_type = {"Skins": "SKIN", "Emotes": "EMOTE",
                             "Animations": "ANIMATION", "Footsteps": "FOOTSTEPS"}[field]
                self.assertTrue(expected.issubset(set(user[field])), field)
                self.assertTrue(expected.issubset(set(persisted[item_type])), item_type)
            count_before = backend.db().execute(
                "SELECT COUNT(*) FROM user_items WHERE user_id=?", (user["Id"],)).fetchone()[0]
        with patch.object(backend, "REVS_LOGIN_ONLY", True):
            relogin = self.client.post("/user/login", json={"DeviceId": user["DeviceId"]})
        self.assertEqual(relogin.status_code, 200)
        with backend.app.app_context():
            count_after = backend.db().execute(
                "SELECT COUNT(*) FROM user_items WHERE user_id=?", (user["Id"],)).fetchone()[0]
        self.assertEqual(count_after, count_before)

    def test_login_exposes_all_lobby_and_round_rules(self):
        rules = {rule.rule for rule in self.app.url_map.iter_rules()}
        for rule in ("/onlinecheck", "/matchmaking/filter", "/discoverability/interactions",
                     "/playcount", "/bots", "/user/config", "/round/finish/v4/<int:round>",
                     "/round/eventfinish/v4/<int:round>", "/round/finish/v3/<int:round>",
                     "/round/eventfinish/v3/<string:region>/<string:appid>/<string:jwt>/"
                     "<string:event_id>", "/debug/requests"):
            self.assertIn(rule, rules)

    def test_lobby_contracts_are_never_404(self):
        for path in LOBBY_GET:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
        self.assertTrue(self.client.get("/onlinecheck").get_json()["Online"])
        self.assertTrue(self.client.get("/matchmaking/filter").get_json()["MatchmakingFilter"].startswith("$"))
        self.assertEqual(self.client.get("/discoverability/interactions").get_json(), [])
        self.assertEqual(self.client.get("/playcount?matchIds=a,b").get_json()["PlayCounts"],
                         {"a": 1_000_000, "b": 1_000_000})
        self.assertEqual(self.client.get("/user/config").get_json()["BackendUrl"],
                         SHARED["BackendUrl"])
        self.assertEqual(self.client.get("/user/config").headers["ETag"],
                         self.client.get("/user/config").headers["ETag"])

    def test_bots_use_ids_from_shared_and_fill_a_full_lobby(self):
        bots = self.client.get("/bots").get_json()
        self.assertGreaterEqual(len(bots), 32)
        skins = {s["SkinID"] for s in SHARED["Skins_v4"]}
        for bot in bots:
            self.assertIn(bot["SkinId"], skins)
            self.assertIsInstance(bot["SocialEmoteIds"], list)
            self.assertTrue(all(isinstance(i, int) and i > 0 for i in bot["SocialEmoteIds"]))

    def test_round_finish_v4_returns_user_first_and_persists_rewards_once(self):
        user, headers = self._login()
        body = {"ClientViewPayload": {"GameId": f"g-{secrets.token_hex(4)}", "GameType": "Regular",
                                      "ExpectedRounds": 3, "CurrentRound": 2,
                                      "UsersLastRound": {str(user["Id"]): 2},
                                      "RoundPayloads": {"2": {"LevelId": "level3_ice",
                                                              "Placements": {str(user["Id"]): 1},
                                                              "EliminatedPlayers": []}}},
                "LevelIds": ["level3_ice", "level6_hill", "level2_tile"]}
        first = self.client.post("/round/finish/v4/2", json=body, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.get_data(as_text=True).startswith('{"User":'))
        data = first.get_json()
        self.assertEqual(data["ClientViewPayload"]["GameType"], "Regular")
        self.assertEqual(data["LevelIds"], body["LevelIds"])
        # Venceu a rodada 2 => 2 rodadas ganhas => RoundRewards[2].
        self.assertEqual(data["Rewards"]["Trophies"], 20)
        self.assertEqual(data["Rewards"]["XP"], 300)
        self.assertEqual(data["User"]["Trophies"], 20)
        self.assertEqual(len(data["Rewards"]["RewardList"]), 2)  # Trophies + XP (Crowns 0)
        again = self.client.post("/round/finish/v4/2", json=body, headers=headers).get_json()
        self.assertEqual(again["Rewards"]["Trophies"], 0)
        self.assertEqual(again["User"]["Trophies"], 20)

    def test_round_progress_is_kept_on_next_login(self):
        user, headers = self._login()
        body = {"ClientViewPayload": {"GameId": f"final-{secrets.token_hex(4)}", "GameType": "Regular",
                                      "ExpectedRounds": 3, "CurrentRound": 3,
                                      "UsersLastRound": {str(user["Id"]): 3},
                                      "RoundPayloads": {"3": {"Placements": {str(user["Id"]): 1},
                                                              "EliminatedPlayers": []}}}}
        self.client.post("/round/finish/v4/3", json=body, headers=headers)
        with patch.object(backend, "REVS_LOGIN_ONLY", True):
            again = self.client.post("/user/login",
                                     json={"DeviceId": user["DeviceId"], "nickName": "Mapa"})
        reloaded = again.get_json()["User"]
        self.assertEqual(reloaded["Trophies"], 30)
        self.assertEqual(reloaded["Crowns"], 1)
        self.assertEqual(reloaded["userProfile"]["trophies"], 30)

    def test_round_finish_v4_without_identity_does_not_block(self):
        response = self.client.post("/round/finish/v4/1", json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["Rewards"]["crowns"], 0)

    def test_finish_simple_and_rounds_won_rule(self):
        user, _ = self._login()
        self.assertEqual(match.rounds_won_from_v4(
            {"UsersLastRound": {"7": 3}, "ExpectedRounds": 3,
             "RoundPayloads": {"3": {"Placements": {"7": 1}, "EliminatedPlayers": []}}}, 7, 1), 3)
        self.assertEqual(match.rounds_won_from_v4(
            {"UsersLastRound": {"7": 2}, "ExpectedRounds": 3,
             "RoundPayloads": {"2": {"Placements": {}, "EliminatedPlayers": [7]}}}, 7, 1), 1)
        response = self.client.get("/round/finish/3").get_json()
        self.assertIn("Rewards", response)
        self.assertIn("skillRating", response["Rewards"])

    def test_removed_block_dash_event_cannot_grant_gems(self):
        user, headers = self._login()
        before = {b["Name"]: b["Amount"] for b in user["Balances"]}["gems"]
        response = self.client.post("/round/eventfinish/v3/SA/73ce7592-a817-42ff-8e4a-660418a96536/t/"
                                    "EventoBlockDash1v1SA", json={"Round": 1}, headers=headers)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["Rewards"]["Gems"], 0)
        with patch.object(backend, "REVS_LOGIN_ONLY", True):
            relogin = self.client.post("/user/login", json={"DeviceId": user["DeviceId"], "nickName": "Mapa"})
        after = {b["Name"]: b["Amount"] for b in relogin.get_json()["User"]["Balances"]}["gems"]
        self.assertEqual(after, before)

    def test_new_block_dash_event_has_no_unrequested_gem_rewards(self):
        user, headers = self._login()
        before = {b["Name"]: b["Amount"] for b in user["Balances"]}["gems"]
        response = self.client.post("/round/eventfinish/v3/SA/73ce7592-a817-42ff-8e4a-660418a96536/t/"
                                    "EventoBlockDashDueloSA", json={"Round": 1}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["Rewards"]["Gems"], 0)
        with patch.object(backend, "REVS_LOGIN_ONLY", True):
            relogin = self.client.post("/user/login", json={"DeviceId": user["DeviceId"], "nickName": "Mapa"})
        after = {b["Name"]: b["Amount"] for b in relogin.get_json()["User"]["Balances"]}["gems"]
        self.assertEqual(after, before)

    def test_custom_party_round_does_not_progress(self):
        user, headers = self._login()
        data = self.client.post("/round/customroundfinish/SA/1/2", json={"Round": 3},
                                headers=headers).get_json()
        self.assertEqual(data["User"]["Trophies"], 0)

    def test_debug_requests_records_paths_without_tokens(self):
        self.client.get("/matchmaking/filter", headers={"Authorization": "secret-token-value"})
        log = self.client.get("/debug/requests?limit=50").get_json()
        self.assertTrue(any(item["p"] == "/matchmaking/filter" for item in log["requests"]))
        self.assertNotIn("secret-token-value", json.dumps(log))

    def test_debug_requests_records_only_body_token_presence(self):
        secret = "json-body-secret-value"
        response = self.client.post(
            "/api/v1/userLoginExternal", json={"LoginResult": {"AccessToken": secret}})
        self.assertEqual(response.status_code, 400)
        log = self.client.get("/debug/requests?limit=50").get_json()
        item = next(item for item in reversed(log["requests"])
                    if item["p"] == "/api/v1/userLoginExternal")
        self.assertTrue(item["body_token"])
        self.assertFalse(item["auth"])
        self.assertNotIn(secret, json.dumps(log))

    def test_debug_requests_records_form_token_presence_only(self):
        secret = "form-body-secret-value"
        response = self.client.post("/api/v1/userLoginExternal", data={"AccessToken": secret})
        self.assertEqual(response.status_code, 400)
        log = self.client.get("/debug/requests?limit=50").get_json()
        item = next(item for item in reversed(log["requests"])
                    if item["p"] == "/api/v1/userLoginExternal")
        self.assertTrue(item["body_token"])
        self.assertNotIn(secret, json.dumps(log))

    def test_debug_requests_records_successful_tournament_proxy_without_tokens(self):
        class Upstream:
            status = 200
            headers = {"Content-Type": "application/json"}

            def read(self):
                return b'{"tournaments":[]}'

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch.dict(backend.app.config, {"TESTING": False}), \
                patch.object(backend, "urlopen", return_value=Upstream()):
            response = self.client.post("/api/v2/tournamentGetList", json={},
                                        headers={"Authorization": "secret-token-value"})
        self.assertEqual(response.status_code, 200)
        log = self.client.get("/debug/requests?limit=50").get_json()
        self.assertTrue(any(item["m"] == "POST" and
                            item["p"] == "/api/v2/tournamentGetList" and
                            item["s"] == 200 for item in log["requests"]))
        self.assertNotIn("secret-token-value", json.dumps(log))


class MatchIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._role = (backend.LOGIN_ONLY, backend.BACKBONE_ONLY)
        backend.LOGIN_ONLY, backend.BACKBONE_ONLY = False, True
        cls.backbone = backend.app.test_client()

    @classmethod
    def tearDownClass(cls):
        backend.LOGIN_ONLY, backend.BACKBONE_ONLY = cls._role

    def test_backbone_does_not_serve_lobby_or_round_routes(self):
        for path in LOBBY_GET + ("/usersettings/photonregion",):
            self.assertEqual(self.backbone.get(path).status_code, 404, path)
        debug = self.backbone.get("/debug/requests?limit=1")
        self.assertEqual(debug.status_code, 200)
        self.assertEqual(set(debug.get_json()), {"count", "errors", "requests"})
        for path in ROUND_POSTS:
            self.assertEqual(self.backbone.post(path, json={}).status_code, 404, path)

    def test_backbone_health_lists_no_round_routes(self):
        joined = " ".join(self.backbone.get("/health").get_json()["routes"])
        self.assertNotIn("/round/", joined)
        self.assertNotIn("/matchmaking/", joined)


if __name__ == "__main__":
    unittest.main()

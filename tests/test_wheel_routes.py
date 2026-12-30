import json
import os
import secrets
import tempfile
import unittest
from unittest.mock import patch

_TEST_DB = tempfile.NamedTemporaryFile(prefix="wheel-tests-", suffix=".db", delete=False)
_TEST_DB.close()
os.environ["DB_PATH"] = _TEST_DB.name
os.environ["AUTH_SECRET"] = "local-test-only-auth-secret"
os.environ["PHOTON_JWT_SECRET"] = "local-test-only-photon-secret"

import app as backend  # noqa: E402
import wheel  # noqa: E402
from revs_login import create_revs_app  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = wheel.load_config(os.path.join(ROOT, "Shared.login.json"))
POOL = CONFIG.pool(CONFIG.item()[1])


class WheelRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        backend.app.config.update(TESTING=True)
        backend.LOGIN_ONLY = True
        backend.BACKBONE_ONLY = False
        cls.app = create_revs_app(backend.app)
        cls.client = cls.app.test_client()

    def _login(self, device_id=None):
        device_id = device_id or f"wheel-{secrets.token_hex(8)}"
        with patch.object(backend, "REVS_LOGIN_ONLY", True):
            login = self.client.post("/user/login", json={"DeviceId": device_id, "nickName": "Roda"})
        self.assertEqual(login.status_code, 200)
        self.assertTrue(login.get_data(as_text=True).startswith('{"User":'))
        user = login.get_json()["User"]
        # Formato enviado pelo cliente: o proprio User em JSON no Authorization.
        header = json.dumps({"DeviceId": user["DeviceId"], "StumbleId": user["StumbleId"],
                             "Token": user["Token"], "Username": user["Username"], "Id": user["Id"]})
        return user, {"Authorization": header}

    def _balances(self, user):
        return {b["Name"]: b["Amount"] for b in user["Balances"]}

    def test_login_exposes_server_side_spin_balances(self):
        user, _ = self._login()
        balances = self._balances(user)
        self.assertEqual(balances["coins"], 500)
        self.assertEqual(balances["gems"], 50000)
        self.assertEqual(balances["default_free_spins"], 1)
        self.assertEqual(balances["default_free_ad_spins"], 16)
        self.assertIn("LastLuckySpin", user)
        self.assertEqual(user["Rewards"], [])

    def test_default_inventory_unlocks_two_uncommon_skins(self):
        # Pedido do dono do jogo: desbloquear duas skins incomuns
        # (raridade UNCOMMON no Shared) por padrao, sem mexer no resto.
        with open(os.path.join(ROOT, "Shared.json"), encoding="utf-8") as handle:
            shared = json.load(handle)
        rarity = {s["SkinID"]: str(s.get("Rarity") or "").upper() for s in shared["Skins_v4"]}
        default_skins = wheel.DEFAULT_INVENTORY["SKIN"]
        self.assertIn("SKIN1", default_skins)
        self.assertIn("SKIN2", default_skins)
        self.assertIn("SKIN5", default_skins)   # Punk Dude
        self.assertIn("SKIN11", default_skins)  # Viking Bjorn
        self.assertEqual(rarity["SKIN5"], "UNCOMMON")
        self.assertEqual(rarity["SKIN11"], "UNCOMMON")
        user, _ = self._login()
        for skin_id in ("SKIN5", "SKIN11"):
            self.assertIn(skin_id, user["Skins"])

    def test_blocked_common_skin_stays_locked_for_wheel(self):
        # Pedido do dono do jogo: bloquear a skin comum Inmate 613
        # (SKIN40) para testar a roleta -- ela nao pode vir no
        # desbloqueio automatico do catalogo nem no inventario padrao.
        with open(os.path.join(ROOT, "Shared.login.json"), encoding="utf-8") as handle:
            shared = json.load(handle)
        inmate = next(s for s in shared["Skins_v4"] if s["SkinID"] == "SKIN40")
        self.assertEqual(inmate["FriendlyName"], "Inmate 613")
        self.assertEqual(str(inmate["Rarity"]).upper(), "COMMON")
        self.assertIn("SKIN40", wheel.BLOCKED_CATALOG_ITEMS.get("SKIN", set()))
        self.assertNotIn("SKIN40", wheel.DEFAULT_INVENTORY["SKIN"])
        user, _ = self._login()
        self.assertNotIn("SKIN40", user["Skins"])
        # Conta que ja tinha a skin salva perde so ela no proximo login.
        with backend.app.app_context():
            conn = backend.db()
            user_id = conn.execute("SELECT id FROM users WHERE device_id=?",
                                   (user["DeviceId"],)).fetchone()["id"]
            conn.execute("INSERT OR IGNORE INTO user_items(user_id,item_type,item_id,source,acquired_at) "
                         "VALUES (?,?,?,'catalog_unlock',?)",
                         (user_id, "SKIN", "SKIN40", wheel.now_iso()))
            conn.commit()
            # Apaga o hash salvo para forcar o reprocessamento (no jogo,
            # e o deploy do codigo novo que muda o fingerprint).
            conn.execute("DELETE FROM user_catalog_unlocks WHERE user_id=?", (user_id,))
            conn.commit()
            wheel.unlock_catalog_inventory(conn, user_id, backend._cosmetic_catalog())
            conn.commit()
            row = conn.execute("SELECT 1 FROM user_items WHERE user_id=? AND item_type='SKIN' AND item_id='SKIN40'",
                               (user_id,)).fetchone()
            self.assertIsNone(row)
            kept = conn.execute("SELECT 1 FROM user_items WHERE user_id=? AND item_type='SKIN' AND item_id='SKIN5'",
                                (user_id,)).fetchone()
            self.assertIsNotNone(kept)

    def test_spin_requires_authentication(self):
        response = self.client.post("/economy/purchaseluckyspinwheel", json={})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["error"], "invalid_auth")

    def test_purchasedrop_common_delivers_skin_and_charges_gems(self):
        # Bug real do APK: os botoes VISUAL COMUM/RARO da Loja chamam
        # GET /economy/purchasedrop/<RARIDADE>/<qtd> e voltavam "Erro!"
        # (404). A rota precisa cobrar o preco do SkinDrops e entregar
        # uma skin da raridade pedida, persistida no inventario.
        user, headers = self._login()
        before = self._balances(user)["gems"]
        price = CONFIG.drop_prices["COMMON"]
        self.assertGreater(price, 0)
        response = self.client.get("/economy/purchasedrop/COMMON/1", headers=headers)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["cost"], price)
        self.assertEqual(len(body["rewards"]), 1)
        reward = body["rewards"][0]
        # Contrato BackendReward do APK: type e o numero do enum (SKIN=1).
        self.assertEqual(reward["type"], 1)
        out_user = body["User"]
        # A carteira tem piso de 50.000 gemas (pedido do dono do jogo):
        # quem esta no piso recebe a diferenca de volta como bonus no
        # login seguinte, entao o saldo exibido nao cai abaixo de 50.000.
        # A cobranca real fica registrada no ledger (drop_purchase).
        self.assertGreaterEqual(self._balances(out_user)["gems"], before - price)
        with backend.app.app_context():
            spent = backend.db().execute(
                "SELECT COALESCE(SUM(-delta),0) FROM wallet_ledger "
                "WHERE user_id=? AND currency='gems' AND reason='drop_purchase'",
                (out_user["Id"],)).fetchone()[0]
        self.assertEqual(int(spent), price)
        self.assertEqual(len(out_user["Rewards"]), 1)
        # User.Rewards no formato que a animacao le (BackendReward).
        backend_reward = out_user["Rewards"][0]
        self.assertEqual(backend_reward["Type"], 1)
        self.assertEqual(backend_reward["TypeInfo"], reward["typeInfo"])
        self.assertIn("duplicate", backend_reward)
        self.assertIn("duplicateValue", backend_reward)
        if reward["duplicateCurrencyAmount"]:
            self.assertEqual(reward["typeInfo"], body["rewards"][0]["typeInfo"])
        else:
            self.assertIn(reward["typeInfo"], out_user["Skins"])
            self.assertEqual(CONFIG.skin_rarity.get(reward["typeInfo"]), "COMMON")

    def test_purchasedrop_epic_can_deliver_special_skin_from_configured_odds(self):
        epic_purchase = CONFIG.store_purchases["EPIC"]
        self.assertEqual(len(epic_purchase["Drops"]), 100)
        self.assertEqual(epic_purchase["Drops"].count("special"), 1)
        self.assertTrue(CONFIG.special_skins_v046)

        _user, headers = self._login()
        with patch("wheel.secrets.choice", return_value="special"):
            response = self.client.get("/economy/purchasedrop/EPIC/1", headers=headers)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        reward = body["rewards"][0]
        self.assertEqual(body["category"], "EPIC")
        self.assertEqual(reward["source"], "special")
        self.assertEqual(reward["dropGroup"], "special")
        self.assertIn(reward["typeInfo"], CONFIG.special_skins_v046)
        self.assertEqual(CONFIG.skin_rarity[reward["typeInfo"]], "SPECIAL")
        self.assertIn(reward["typeInfo"], body["User"]["Skins"])

    def test_purchasedrop_x10_and_unknown_category(self):
        _user, headers = self._login()
        response = self.client.get("/economy/purchasedrop/COMMON/10", headers=headers)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["count"], 10)
        self.assertEqual(len(body["rewards"]), 10)
        self.assertEqual(body["cost"], CONFIG.drop_prices["COMMON"] * 10)
        bad = self.client.get("/economy/purchasedrop/INEXISTENTE/1", headers=headers)
        self.assertEqual(bad.status_code, 404)
        self.assertEqual(bad.get_json()["error"], "DROP_NOT_FOUND")
        unauth = self.client.get("/economy/purchasedrop/COMMON/1")
        self.assertEqual(unauth.status_code, 401)

    def test_free_spin_returns_contract_response_and_persists(self):
        user, headers = self._login()
        before = self._balances(user)["gems"]
        response = self.client.post("/economy/purchaseluckyspinwheel", json={}, headers=headers)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["spinType"], "FreeSpins")
        self.assertTrue(body["transactionId"].startswith("ws_"))
        out_user = body["User"]
        self.assertEqual(out_user["StumbleId"], user["StumbleId"])
        self.assertEqual(len(out_user["Rewards"]), 1)
        reward = out_user["Rewards"][0]
        self.assertTrue(any(reward["TypeInfo"] == r["typeInfo"] and reward["DropGroup"] == r["dropGroup"]
                            for r in POOL))
        balances = self._balances(out_user)
        self.assertEqual(balances["default_free_spins"], 0)
        expected_gems = before + (reward["Amount"] if reward["Type"] == "CURRENCY" and reward["TypeInfo"] == "gems" else 0)
        self.assertEqual(balances["gems"], expected_gems)
        self.assertEqual(balances["dust"], reward["DuplicateCurrencyAmount"] if reward["Type"] != "CURRENCY" else 0)

        with backend.app.app_context():
            row = backend.db().execute("SELECT * FROM wheel_spins WHERE tx_id=?", (body["transactionId"],)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["spin_type"], "FreeSpins")
            self.assertEqual(row["cost"], 1)
            self.assertEqual(row["currency"], "default_free_spins")
            self.assertEqual(row["reward_type_info"], reward["TypeInfo"])
            self.assertIn(row["drop_group"], CONFIG.drop_defs)
            state = backend.db().execute("SELECT last_spin FROM wheel_state WHERE user_id=?", (row["user_id"],)).fetchone()
            self.assertTrue(state["last_spin"])

        again = self.client.post("/user/login", json={"DeviceId": user["DeviceId"]})
        self.assertEqual(self._balances(again.get_json()["User"])["default_free_spins"], 0)

    def test_get_alias_and_pascal_case_item_name_work(self):
        _, headers = self._login()
        first = self.client.post("/economy/purchaseluckyspinwheel", json={}, headers=headers)
        self.assertEqual(first.get_json()["spinType"], "FreeSpins")
        for path in ("/economy/purchaseluckyspin", "/economy/luckyspin"):
            response = self.client.get(path, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["spinType"], "AdSpins")
        response = self.client.post("/economy/purchaseluckyspinwheel",
                                    json={"PurchasableItem": "lucky_spin_wheel"}, headers=headers)
        self.assertEqual(response.status_code, 200)

    def test_unknown_wheel_item_is_rejected(self):
        user, headers = self._login()
        response = self.client.post("/economy/purchaseluckyspinwheel",
                                    json={"purchasableItem": "roleta_inventada"}, headers=headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"], "ITEM_NOT_FOUND")
        with backend.app.app_context():
            count = backend.db().execute("SELECT COUNT(*) c FROM wheel_spins s JOIN users u ON u.id=s.user_id "
                                         "WHERE u.device_id=?", (user["DeviceId"],)).fetchone()["c"]
        self.assertEqual(count, 0)

    def test_ad_spin_cooldown_and_no_spins_left(self):
        _, headers = self._login()
        self.assertEqual(self.client.post("/economy/purchaseluckyspinwheel", json={}, headers=headers).status_code, 200)
        # 16 giros de anuncio disponiveis no ciclo
        for _ in range(16):
            self.assertEqual(self.client.post("/economy/purchaseluckyspinwheel", json={}, headers=headers).status_code, 200)
        blocked = self.client.post("/economy/purchaseluckyspinwheel", json={}, headers=headers)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.get_json()["error"], "AD_SPIN_COOLDOWN")
        self.assertGreater(int(blocked.headers.get("Retry-After", "0")), 0)

    def test_no_spins_when_cycle_exhausted(self):
        user, headers = self._login()
        with backend.app.app_context():
            conn = backend.db()
            user_id = conn.execute("SELECT id FROM users WHERE device_id=?", (user["DeviceId"],)).fetchone()["id"]
            state = wheel._state(conn, user_id, CONFIG, int(__import__("time").time()))
            conn.execute("UPDATE wheel_state SET free_used=?, ad_tokens=0, ad_updated=? WHERE user_id=?",
                         (CONFIG.free_max, int(__import__("time").time()) - 10, user_id))
            conn.commit()
            self.assertEqual(state["free_used"], 0)
        response = self.client.post("/economy/purchaseluckyspinwheel", json={}, headers=headers)
        self.assertEqual(response.status_code, 429)

    def test_repeated_transaction_is_idempotent(self):
        user, headers = self._login()
        key = secrets.token_hex(12)
        headers = dict(headers, **{"Idempotency-Key": key})
        first = self.client.post("/economy/purchaseluckyspinwheel", json={}, headers=headers)
        second = self.client.post("/economy/purchaseluckyspinwheel", json={}, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.get_json()["transactionId"], second.get_json()["transactionId"])
        self.assertTrue(second.get_json()["replayed"])
        self.assertEqual(first.get_json()["User"]["Balances"], second.get_json()["User"]["Balances"])
        with backend.app.app_context():
            count = backend.db().execute("SELECT COUNT(*) c FROM wheel_spins s JOIN users u ON u.id=s.user_id "
                                         "WHERE u.device_id=? AND s.idempotency_key=?",
                                         (user["DeviceId"], key)).fetchone()["c"]
        self.assertEqual(count, 1)

    def test_many_spins_only_return_configured_rewards(self):
        user, headers = self._login()
        # O pool do Shared usa strings ("SKIN"/"CURRENCY"); a resposta usa
        # o numero do enum BackendReward (SKIN=1, CURRENCY=0).
        allowed = {(wheel.REWARD_TYPE_CODES[str(r["type"]).upper()], r["typeInfo"]) for r in POOL}
        for _ in range(17):
            response = self.client.post("/economy/purchaseluckyspinwheel", json={}, headers=headers)
            if response.status_code != 200:
                break
            reward = response.get_json()["reward"]
            self.assertIn((reward["type"], reward["typeInfo"]), allowed)
            # A animacao le User.Rewards[0] como BackendReward.
            backend_reward = response.get_json()["User"]["Rewards"][0]
            self.assertEqual(backend_reward["Type"], reward["type"])
            self.assertEqual(backend_reward["TypeInfo"], reward["typeInfo"])
            self.assertIsInstance(backend_reward["Amount"], int)
            self.assertIsInstance(backend_reward["duplicate"], bool)
            self.assertIsInstance(backend_reward["duplicateValue"], int)
        with backend.app.app_context():
            rows = backend.db().execute("SELECT s.* FROM wheel_spins s JOIN users u ON u.id=s.user_id "
                                        "WHERE u.device_id=?", (user["DeviceId"],)).fetchall()
        self.assertEqual(len(rows), 17)
        self.assertEqual(len({r["tx_id"] for r in rows}), 17)

    def test_bearer_access_token_is_accepted(self):
        with patch.object(backend, "REVS_LOGIN_ONLY", True):
            login = self.client.post("/api/v1/userLogin",
                                     json={"provider": "device", "deviceId": f"wheel-bearer-{secrets.token_hex(4)}"})
        token = login.get_json()["accessToken"]
        response = self.client.post("/economy/purchaseluckyspinwheel", json={},
                                    headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 200)

    def test_encrypted_authorization_header_is_rejected_without_leaking(self):
        response = self.client.post("/economy/purchaseluckyspinwheel", json={},
                                    headers={"Authorization": json.dumps({"Encrypted": "ciphertext"})})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("ciphertext", response.get_data(as_text=True))

    def test_wheel_does_not_touch_tournaments_or_photon(self):
        with open(os.path.join(ROOT, "wheel.py"), encoding="utf-8") as handle:
            source = handle.read().lower()
        for forbidden in ("photon", "tournament", "game_sessions", "urlopen", "backbone_url"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()

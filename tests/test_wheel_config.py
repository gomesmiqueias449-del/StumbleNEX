import json
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
LOGIN = json.loads((ROOT / "Shared.login.json").read_text(encoding="utf-8"))
SHOP = LOGIN["ShopDef"]
DROPS = LOGIN["GeneralSettings"]["DropSettings"]
DROP_DEFS = {row["ID"]: row for row in DROPS["DropDefs_v2"]}
SKINS = {row["SkinID"] for row in LOGIN.get("Skins_v4", [])}
EMOTES = {row["ID"] for row in LOGIN.get("Emotes_v2", [])}
CURRENCIES = {"gems", "coins", "dust", "aec", "aes"}


class WheelConfigTests(unittest.TestCase):
    def test_every_wheel_drop_group_exists(self):
        for item in SHOP["LuckySpinWheelPurchasableItems"]:
            for reward in item["rewards"]:
                self.assertIn(reward["dropGroup"], DROP_DEFS, f"{item['name']}: {reward['dropGroup']}")

    def test_wheel_rewards_have_positive_weight_and_valid_payload(self):
        for item in SHOP["LuckySpinWheelPurchasableItems"]:
            for reward in item["rewards"]:
                self.assertIsInstance(reward["chance"], (int, float))
                self.assertGreater(reward["chance"], 0)
                self.assertIn(reward["type"], {"SKIN", "EMOTE", "FOOTSTEPS", "ANIMATION", "CURRENCY"})
                self.assertTrue(reward["typeInfo"])
                if reward["type"] == "CURRENCY":
                    self.assertIn(reward["typeInfo"], CURRENCIES)
                    self.assertGreaterEqual(int(reward.get("min") or 0), 1)
                elif reward["type"] == "SKIN":
                    self.assertIn(reward["typeInfo"], SKINS)
                elif reward["type"] == "EMOTE":
                    self.assertIn(reward["typeInfo"], EMOTES)

    def test_special_group_uses_client_capitalization(self):
        wheel = SHOP["LuckySpinWheel"]
        mobile = next(i for i in SHOP["LuckySpinWheelPurchasableItems"]
                      if i["name"] == wheel["LuckySpinWheelPurchasableItem"])
        groups = {r["dropGroup"] for r in mobile["rewards"]}
        self.assertIn("special", groups)
        self.assertNotIn("Special", groups)
        self.assertIn("special", wheel["SpinVisualDropsList"])
        self.assertNotIn("Special", wheel["SpinVisualDropsList"])

    def test_visual_list_references_are_valid(self):
        for wheel in [SHOP["LuckySpinWheel"], *SHOP.get("LuckySpinWheels", [])]:
            item = next((i for i in SHOP["LuckySpinWheelPurchasableItems"]
                         if i["name"] == wheel["LuckySpinWheelPurchasableItem"]), None)
            self.assertIsNotNone(item, wheel.get("Id"))
            reward_groups = {r["dropGroup"] for r in item["rewards"]}
            for entry in wheel["SpinVisualDropsList"]:
                self.assertIn(entry, reward_groups, f"{wheel.get('Id')}: {entry}")
            for visuals in (wheel.get("DropChancesVisuals") or {}).values():
                for group in visuals.get("DropGroups", []):
                    self.assertIn(group, DROP_DEFS)
                    self.assertIn(group, reward_groups)

    def test_wheel_limits_match_client_balances(self):
        wheel = SHOP["LuckySpinWheel"]
        self.assertEqual(wheel["FreeSpinMaxAmountPerCycle"], 1)
        self.assertEqual(wheel["AdSpinMaxAmountPerCycle"], 16)
        self.assertGreater(wheel["AdSpinCooldownSeconds"], 0)
        self.assertEqual(wheel["RawGlobalResetTimeSeconds"], 43200)
        self.assertEqual(wheel["LuckySpinWheelPurchasableItem"], "lucky_spin_wheel")


if __name__ == "__main__":
    unittest.main()

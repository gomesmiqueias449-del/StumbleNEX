import json
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
BASE = json.loads((ROOT / "Shared.json").read_text(encoding="utf-8"))
LOGIN = json.loads((ROOT / "Shared.login.json").read_text(encoding="utf-8"))


class SharedConfigSplitTests(unittest.TestCase):
    def test_backbone_keeps_tournament_configuration(self):
        self.assertEqual(BASE["BattlePass"]["PremiumCost"], 1200)
        self.assertEqual([e["Id"] for e in BASE["GameEvents"]], ["EventoTesteSA"])
        self.assertEqual(len(BASE["GameEvents"][0]["EventRounds"]), 1)

    def test_both_configs_use_android_046_photon_app_id(self):
        expected = "73ce7592-a817-42ff-8e4a-660418a96536"
        for config in (BASE, LOGIN):
            self.assertEqual(config["PhotonSettings"]["PhotonAppIdMappers"][0]["AppId"], expected)

    def test_login_overlay_has_500_gem_pass(self):
        self.assertEqual(LOGIN["BattlePass"]["PremiumCost"], 500)
        self.assertTrue(all(row.get("PremiumCost") == 500 for row in LOGIN["BattlePasses"]))
        self.assertEqual(LOGIN["BattlePass"]["FeaturedRewards"], [
            {"Type": "SKIN", "TypeInfo": "SKIN494"},
            {"Type": "EMOTE", "TypeInfo": "emote_punch", "ActionEmoteId": "AE002_Punch"},
            {"Type": "EMOTE", "TypeInfo": "emote_kick", "ActionEmoteId": "AE003_Slide"},
        ])
        tiers = LOGIN["BattlePass"]["Tiers"]
        self.assertEqual(tiers[0]["PremiumReward"][0]["TypeInfo"], "SKIN494")
        self.assertEqual(tiers[27]["PremiumReward"][0]["TypeInfo"], "emote_punch")
        self.assertEqual(tiers[28]["PremiumReward"][0]["TypeInfo"], "emote_kick")
        active = next(row for row in LOGIN["BattlePassRotation"] if row.get("DateID") == 41)
        self.assertEqual(active["PassID"], 14)
        self.assertIn("android", active["Platforms"])
        self.assertEqual(active["StartDate"], "2026-12-28T00:00:00Z")

    def test_login_overlay_has_current_ranked_season(self):
        seasons = LOGIN["RankedPlaySettings"]["Seasons"]
        current = next((s for s in seasons if s.get("Id") == "LIVE_RANKED_SEASON_4"), None)
        self.assertIsNotNone(current)
        self.assertEqual(current["EndDateTime"], "2027-12-31T23:59:59Z")
        self.assertIn("Leaderboards", {f["Key"] for f in LOGIN["FeatureFlags"]})

    def test_login_overlay_wheel_groups_are_defined(self):
        defs = {row["ID"] for row in LOGIN["GeneralSettings"]["DropSettings"]["DropDefs_v2"]}
        wheel = next(w for w in LOGIN["ShopDef"]["LuckySpinWheelPurchasableItems"] if w["name"] == "lucky_spin_wheel")
        self.assertTrue(all(row["dropGroup"] in defs for row in wheel["rewards"]))
        visual = LOGIN["ShopDef"]["LuckySpinWheel"]["SpinVisualDropsList"]
        self.assertNotIn("Special", visual)
        self.assertIn("special", visual)

    def test_login_overlay_has_new_event_with_valid_android_maps(self):
        events = [e for e in LOGIN["GameEvents"] if e["Id"] == "EventoLancamentoSA"]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertTrue(event["Visible"])
        self.assertTrue(event["ActiveOnRuntime"])
        self.assertEqual([r["Players"] for r in event["EventRounds"]], [16, 8, 4])
        self.assertEqual([r["Winners"] for r in event["EventRounds"]], [8, 4, 1])
        allowed = {row["LevelID"] for row in LOGIN["RoundLevels_v2"] if "android" in row["Platforms"]}
        for round_data in event["EventRounds"]:
            self.assertGreaterEqual(len(round_data["RandomLevels"]), 2)
            self.assertTrue(set(round_data["RandomLevels"]).issubset(allowed))

    def test_login_overlay_has_quick_match_event(self):
        events = [e for e in LOGIN["GameEvents"] if e["Id"] == "EventoPartidaRapidaSA"]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertTrue(event["Visible"])
        self.assertTrue(event["ActiveOnRuntime"])
        self.assertEqual(len(event["EventRounds"]), 1)
        self.assertEqual(event["EventRounds"][0]["Winners"], 1)
        allowed = {row["LevelID"] for row in LOGIN["RoundLevels_v2"] if "android" in row["Platforms"]}
        self.assertTrue(set(event["EventRounds"][0]["RandomLevels"]).issubset(allowed))

    def test_login_has_block_dash_1v1_gem_only_event(self):
        events = [e for e in LOGIN["GameEvents"] if e["Id"] == "EventoBlockDash1v1SA"]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertTrue(event["Visible"])
        self.assertTrue(event["ActiveOnRuntime"])
        self.assertEqual(event["Players"], 2)
        self.assertEqual(event["EventRounds"][0]["RandomLevels"], ["level19_block"])
        rewards = event["WinnerRewards"]["Rewards"] + event["EventRounds"][0]["RoundRewards"]
        self.assertTrue(rewards)
        self.assertTrue(all(r["TypeInfo"] == "gems" for r in rewards))

    def test_login_pass_exposes_collectable_action_emotes(self):
        tiers = LOGIN["BattlePass"]["Tiers"]
        self.assertEqual(tiers[27]["PremiumReward"][0]["ActionEmoteId"], "AE002_Punch")
        self.assertEqual(tiers[28]["PremiumReward"][0]["ActionEmoteId"], "AE003_Slide")


if __name__ == "__main__":
    unittest.main()

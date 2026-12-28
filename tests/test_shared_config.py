import json
import unittest
from pathlib import Path


SHARED = json.loads((Path(__file__).parents[1] / "Shared.json").read_text(encoding="utf-8"))


class SharedConfigTests(unittest.TestCase):
    def test_battle_pass_is_500_gems(self):
        self.assertEqual(SHARED["BattlePass"]["PremiumCost"], 500)
        self.assertTrue(all(row.get("PremiumCost") == 500 for row in SHARED["BattlePasses"]))

    def test_ranked_has_current_open_season(self):
        seasons = SHARED["RankedPlaySettings"]["Seasons"]
        current = next((s for s in seasons if s.get("Id") == "LIVE_RANKED_SEASON_4"), None)
        self.assertIsNotNone(current)
        self.assertEqual(current["StartDateTime"], "2026-12-01T00:00:00Z")
        self.assertEqual(current["EndDateTime"], "2027-12-31T23:59:59Z")
        self.assertGreaterEqual(len(current["GameRewardBands"]), 1)
        self.assertIn("Leaderboards", {f["Key"] for f in SHARED["FeatureFlags"]})

    def test_android_wheel_groups_are_defined(self):
        defs = {row["ID"] for row in SHARED["GeneralSettings"]["DropSettings"]["DropDefs_v2"]}
        wheel = next(w for w in SHARED["ShopDef"]["LuckySpinWheelPurchasableItems"] if w["name"] == "lucky_spin_wheel")
        self.assertTrue(wheel["rewards"])
        self.assertTrue(all(row["dropGroup"] in defs for row in wheel["rewards"]))
        visual = SHARED["ShopDef"]["LuckySpinWheel"]["SpinVisualDropsList"]
        self.assertNotIn("Special", visual)
        self.assertIn("special", visual)

    def test_new_event_has_valid_three_round_progression(self):
        events = [e for e in SHARED["GameEvents"] if e["Id"] == "EventoLancamentoSA"]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertTrue(event["Visible"])
        self.assertTrue(event["ActiveOnRuntime"])
        self.assertEqual([r["Players"] for r in event["EventRounds"]], [16, 8, 4])
        self.assertEqual([r["Winners"] for r in event["EventRounds"]], [8, 4, 1])
        allowed = {row["LevelID"] for row in SHARED["RoundLevels_v2"] if "android" in row["Platforms"]}
        for round_data in event["EventRounds"]:
            self.assertGreaterEqual(len(round_data["RandomLevels"]), 2)
            self.assertTrue(set(round_data["RandomLevels"]).issubset(allowed))

    def test_old_incompatible_event_is_not_visible(self):
        self.assertFalse(any(e.get("Id") == "EventoTesteSA" for e in SHARED["GameEvents"]))


if __name__ == "__main__":
    unittest.main()

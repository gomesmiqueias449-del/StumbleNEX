import json
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
BASE = json.loads((ROOT / "Shared.json").read_text(encoding="utf-8"))
LOGIN = json.loads((ROOT / "Shared.login.json").read_text(encoding="utf-8"))


class SharedConfigSplitTests(unittest.TestCase):
    def test_backbone_keeps_tournament_configuration(self):
        self.assertEqual(BASE["BattlePass"]["PremiumCost"], 1200)
        self.assertEqual([e["Id"] for e in BASE["GameEvents"]], ["EventoTesteSA", "EventoCorraAteChegadaSA"])
        self.assertEqual(len(BASE["GameEvents"][0]["EventRounds"]), 1)

    def test_both_configs_use_android_046_photon_app_id(self):
        expected = "73ce7592-a817-42ff-8e4a-660418a96536"
        for config in (BASE, LOGIN):
            self.assertEqual(config["PhotonSettings"]["PhotonAppIdMappers"][0]["AppId"], expected)

    def test_login_overlay_has_500_gem_pass(self):
        self.assertEqual(LOGIN["BattlePass"]["PremiumCost"], 500)
        self.assertTrue(all(row.get("PremiumCost") == 500 for row in LOGIN["BattlePasses"]))
        self.assertEqual(LOGIN["BattlePass"]["FeaturedRewards"], [])
        self.assertFalse(any(row.get("PassID") == 14 for row in LOGIN["BattlePassRotation"]))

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

    def test_login_adds_block_dash_duel_without_changing_existing_events(self):
        event_ids = {e["Id"] for e in LOGIN["GameEvents"]}
        self.assertEqual(event_ids, {"EventoLancamentoSA", "EventoPartidaRapidaSA", "EventoBlockDashDueloSA", "EventoCorraAteChegadaSA"})
        self.assertNotIn("EventoBlockDash1v1SA", event_ids)
        event = next(e for e in LOGIN["GameEvents"] if e["Id"] == "EventoBlockDashDueloSA")
        self.assertTrue(event["Visible"])
        self.assertTrue(event["ActiveOnRuntime"])
        self.assertEqual(event["Type"], "Tournament")
        self.assertEqual(event["Priority"], 4)
        self.assertEqual(event["Players"], 2)
        self.assertEqual(event["RealPlayersTargetAmount"], 0)
        self.assertTrue(event["CustomPartyAllowed"])
        self.assertFalse(event["UsePlayerPoolsForMatchmaking"])
        self.assertEqual(len(event["EventRounds"]), 1)
        round_data = event["EventRounds"][0]
        self.assertEqual(round_data["RoundNumber"], 1)
        self.assertEqual(round_data["Players"], 2)
        self.assertEqual(round_data["Winners"], 1)
        self.assertEqual(round_data["LevelID"], "level19_block")
        self.assertEqual(round_data["RandomLevels"], ["level19_block"])
        self.assertEqual(round_data["RoundRewards"], [])
        self.assertEqual(event["WinnerRewards"]["Rewards"], [])
        allowed = {row["LevelID"] for row in LOGIN["RoundLevels_v2"] if "android" in row["Platforms"]}
        self.assertIn("level19_block", allowed)

    def test_adds_race_event_without_removing_existing_events(self):
        # Pedido do usuario: mais um evento "Corra ate a Chegada", 1 rodada,
        # mapa de corrida, mantendo todos os eventos que ja existem.
        for config, kept_ids in (
            (BASE, {"EventoTesteSA", "EventoCorraAteChegadaSA"}),
            (LOGIN, {"EventoLancamentoSA", "EventoPartidaRapidaSA",
                     "EventoBlockDashDueloSA", "EventoCorraAteChegadaSA"}),
        ):
            event_ids = {e["Id"] for e in config["GameEvents"]}
            self.assertEqual(event_ids, kept_ids)
            event = next(e for e in config["GameEvents"] if e["Id"] == "EventoCorraAteChegadaSA")
            self.assertEqual(event["Name"], "Corra até a Chegada")
            self.assertTrue(event["Visible"])
            self.assertTrue(event["ActiveOnRuntime"])
            self.assertEqual(len(event["EventRounds"]), 1)
            round_data = event["EventRounds"][0]
            self.assertEqual(round_data["RoundNumber"], 1)
            self.assertEqual(round_data["LevelID"], "level6_hill")
            self.assertEqual(round_data["RandomLevels"], ["level6_hill"])
            allowed = {row["LevelID"] for row in config["RoundLevels_v2"] if "android" in row["Platforms"]}
            self.assertIn("level6_hill", allowed)

    def test_login_does_not_expose_removed_custom_pass_rewards(self):
        self.assertEqual(LOGIN["BattlePass"]["FeaturedRewards"], [])
        pass_rewards = [r for tier in LOGIN["BattlePass"]["Tiers"]
                        for r in tier.get("PremiumReward", [])]
        self.assertFalse(any(r.get("TypeInfo") in {"SKIN494", "emote_punch", "emote_kick"}
                             for r in pass_rewards))


if __name__ == "__main__":
    unittest.main()

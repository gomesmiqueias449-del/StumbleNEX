#!/usr/bin/env python3
"""Atualiza somente configurações compatíveis do Shared.json para o cliente 0.46."""
import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

NEW_EVENT_ID = "EventoLancamentoSA"
VALID_ANDROID_LEVELS = {
    "level1_whirly", "level3_ice", "level14_slide", "level28_ufo", "L_037_UFO2",
    "level6_hill", "level18_jungle", "level16_temple", "IPL_048_Protractor", "level2_tile",
    "level19_block", "level15_laser", "IPL_056_Dancefloor", "level21_pillar",
}


def drop(name, reward_type, info, amount=1):
    return {"ID": name, "rewards": [{"amount": amount, "type": reward_type, "typeInfo": info}]}


def ensure_wheel_drop_defs(shared):
    """Completa somente aliases usados pelas roletas já existentes."""
    settings = shared["GeneralSettings"]["DropSettings"]
    defs = settings.setdefault("DropDefs_v2", [])
    known = {row.get("ID") for row in defs}
    additions = [
        drop("aec1", "CURRENCY", "aec", 100),
        drop("aec2", "CURRENCY", "aec", 150),
        drop("aec3", "CURRENCY", "aec", 200),
        drop("aec4", "CURRENCY", "aec", 250),
        drop("gems5", "CURRENCY", "gems", 25),
        drop("gems6", "CURRENCY", "gems", 50),
        drop("gems7", "CURRENCY", "gems", 100),
        drop("dust1", "CURRENCY", "dust", 1),
        drop("dust2", "CURRENCY", "dust", 3),
        drop("dust3", "CURRENCY", "dust", 5),
        drop("dust4", "CURRENCY", "dust", 10),
    ]
    shop = shared["ShopDef"]
    skin_ids = set()
    for item in shop.get("LuckySpinWheelPurchasableItems", []):
        for reward in item.get("rewards", []):
            if reward.get("type") == "SKIN" and reward.get("dropGroup"):
                skin_ids.add(reward["dropGroup"])
    for skin_id in sorted(skin_ids):
        additions.append(drop(skin_id, "SKIN", skin_id, 1))
    for item in additions:
        if item["ID"] not in known:
            defs.append(item)
            known.add(item["ID"])
    # O payload existente usa "Special" em um lugar e "special" em outro.
    for wheel in [shop.get("LuckySpinWheel", {}), *shop.get("LuckySpinWheels", [])]:
        wheel["SpinVisualDropsList"] = [
            "special" if x == "Special" else x for x in wheel.get("SpinVisualDropsList", [])
        ]


def make_event():
    return {
        "Id": NEW_EVENT_ID,
        "Type": "Tournament",
        "CurrencyId": "",
        "Name": "Evento Lançamento SA",
        "Description": "Torneio clássico em 3 rodadas com mapas válidos do cliente 0.46 na região SA",
        "DescriptionTitle": "Evento Lançamento SA",
        "StartDateTime": "2026-12-01T00:00:00Z",
        "EndDateTime": "2027-12-31T23:59:59Z",
        "PreviewDateTime": "2026-11-30T00:00:00Z",
        "Players": 16,
        "Priority": 2,
        "CustomPartyAllowed": True,
        "RealPlayersTargetAmount": 0,
        "UsePlayerPoolsForMatchmaking": False,
        "MinBotDifficulty": 0,
        "MaxBotDifficulty": 0,
        "MatchmakingMaxSearchTime": 30,
        "Visible": True,
        "ActiveOnRuntime": True,
        "RewardPriorities": [],
        "Requirements": [],
        "EventRounds": [
            {"RoundNumber": 1, "Players": 16, "Winners": 8, "LevelID": "", "RandomLevels": ["level1_whirly", "level3_ice", "level14_slide", "level28_ufo", "L_037_UFO2"], "RoundRewards": []},
            {"RoundNumber": 2, "Players": 8, "Winners": 4, "LevelID": "", "RandomLevels": ["level6_hill", "level18_jungle", "level16_temple", "IPL_048_Protractor", "level2_tile"], "RoundRewards": []},
            {"RoundNumber": 3, "Players": 4, "Winners": 1, "LevelID": "", "RandomLevels": ["level19_block", "level15_laser", "IPL_056_Dancefloor", "level21_pillar"], "RoundRewards": []},
        ],
        "EventGraphics": {"Color": "", "Icon": "", "HubButtonImage": "", "LobbyBackgroundImage": "", "RewardsBackgroundImage": "", "RewardsBoxImage": "", "LobbyGeneralBackground": ""},
        "WinnerRewards": {"Rewards": []},
    }


def update(shared):
    # Passe ativo e temporadas legadas apontam para o mesmo custo exibido pelo cliente.
    shared["BattlePass"]["PremiumCost"] = 500
    for row in shared.get("BattlePasses", []):
        if isinstance(row, dict) and "PremiumCost" in row:
            row["PremiumCost"] = 500

    ensure_wheel_drop_defs(shared)

    # Substitui o evento incompatível por um único evento novo e ativo.
    shared["GameEvents"] = [e for e in shared.get("GameEvents", []) if e.get("Id") != "EventoTesteSA"]
    shared["GameEvents"] = [e for e in shared["GameEvents"] if e.get("Id") != NEW_EVENT_ID]
    shared["GameEvents"].append(make_event())

    # Abre uma temporada nova sem apagar o histórico de temporadas anteriores.
    ranked = shared["RankedPlaySettings"]
    if not any(s.get("Id") == "LIVE_RANKED_SEASON_4" for s in ranked.get("Seasons", [])):
        base = copy.deepcopy(ranked["Seasons"][-1])
        base.update({"Id": "LIVE_RANKED_SEASON_4", "StartDateTime": "2026-12-01T00:00:00Z", "EndDateTime": "2027-12-31T23:59:59Z"})
        ranked["Seasons"].append(base)
    return shared


def validate(shared):
    errors = []
    if shared["BattlePass"].get("PremiumCost") != 500:
        errors.append("BattlePass.PremiumCost != 500")
    if any(x.get("PremiumCost") != 500 for x in shared.get("BattlePasses", []) if isinstance(x, dict) and "PremiumCost" in x):
        errors.append("há BattlePasses com PremiumCost diferente de 500")
    events = [e for e in shared.get("GameEvents", []) if e.get("Id") == NEW_EVENT_ID]
    if len(events) != 1:
        errors.append("deve existir exatamente um EventoLancamentoSA")
    else:
        event = events[0]
        if not event.get("Visible") or not event.get("ActiveOnRuntime"):
            errors.append("novo evento precisa estar Visible e ActiveOnRuntime")
        rounds = event.get("EventRounds", [])
        if [r.get("RoundNumber") for r in rounds] != [1, 2, 3]:
            errors.append("rodadas devem ser 1, 2 e 3")
        if [r.get("Winners") for r in rounds] != [8, 4, 1]:
            errors.append("vencedores devem ser 8, 4 e 1")
        for r in rounds:
            for level in r.get("RandomLevels", []):
                if level not in VALID_ANDROID_LEVELS:
                    errors.append(f"mapa não permitido no Android: {level}")
    seasons = shared["RankedPlaySettings"].get("Seasons", [])
    if not any(s.get("Id") == "LIVE_RANKED_SEASON_4" and s.get("EndDateTime", "") >= "2027-01-01" for s in seasons):
        errors.append("temporada ranked ativa ausente")
    settings = shared["GeneralSettings"]["DropSettings"]
    ids = {x.get("ID") for x in settings.get("DropDefs_v2", [])}
    shop = shared["ShopDef"]
    for item in shop.get("LuckySpinWheelPurchasableItems", []):
        for reward in item.get("rewards", []):
            if reward.get("dropGroup") not in ids:
                errors.append(f"grupo da roleta ausente: {reward.get('dropGroup')}")
    if errors:
        raise ValueError("\n".join(errors))


def main(argv):
    if len(argv) != 3:
        print("uso: update_shared_046.py entrada.json saída.json")
        return 2
    src, dst = map(Path, argv[1:])
    shared = json.loads(src.read_text(encoding="utf-8"))
    update(shared)
    validate(shared)
    dst.write_text(json.dumps(shared, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"OK: {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

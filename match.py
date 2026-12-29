"""Rotas de lobby/rodada que o cliente 0.46 chama em volta da partida Photon.

Somente no servico Login. Nada aqui cria salas, entra em salas, faz lobby ou
matchmaking real: salas, entrada em grupo, matchmaking, Master/Game e a partida
continuam no Photon Realtime/Quantum. Estas rotas apenas respondem o contrato
REST que o cliente consulta antes/depois da partida:

  GET  /onlinecheck                          -> {"Online": true}
  GET  /matchmaking/filter[?deviceId=]       -> {"MatchmakingFilter": "..."}
  GET/POST /discoverability/interactions     -> []   (thumbnails de mapas)
  GET  /playcount?matchIds=a,b               -> {"PlayCounts": {...}}
  GET  /bots                                 -> lista BotDefinition
  GET  /user/config                          -> Shared.json (Login)
  GET  /feature-flags                        -> []
  GET  /missions                             -> 4 listas vazias
  GET  /user/news                            -> []
  GET  /highscore/<tipo>/list                -> {"scores": []}
  POST /round/finish/v4[/<round>]            -> {"User", ClientViewPayload, LevelIds, Rewards}
  POST /round/eventfinish/v4[/<round>]       -> idem (GameType Event, premios do evento)
  POST /round/finish/v3[/<round>], GET /round/finish/<r>, /round/finishv2/<r>
  POST /round/customroundfinish/...          -> sem progressao (party custom)
  POST /round/eventfinish/v3/<region>/<appid>/<jwt>/<eventId>
  POST /round/check                          -> {"Valid": true}
  GET  /game-events/me                       -> []
  PUT  /usersettings/photonregion            -> ecoa User/PhotonRegion
  POST /user-equipped-cosmetics/update       -> {"EquippedCosmetics", "PhotonJwt"}
  POST /user/terms-of-service, /user/age     -> {"User": ...}
  GET  /debug/requests                       -> ultimas chamadas (sem tokens)

Recompensas sao decididas pelo servidor (Shared.login.json) e persistidas;
o cliente nunca informa quanto ganhou.
"""
import hashlib
import json
import os
import re
import time

import wheel

CLIENT_VERSION = "0.46"
BOT_POOL = 64
LOG_KEEP = 300
LOG_PREFIXES = ("/round/", "/matchmaking/", "/discoverability", "/playcount", "/bots",
                "/user/config", "/onlinecheck", "/feature-flags", "/missions", "/user/news",
                "/highscore/", "/game-events/", "/usersettings", "/user-equipped", "/user/terms",
                "/user/age", "/Shared.json", "/shared/", "/user/login", "/photon/auth",
                "/economy/", "/api/v1/userLogin", "/api/v1/ping", "/user/update",
                "/api/v2/tournamentGetList", "/api/v2/tournamentGetData")
LOGIN_ONLY_PREFIXES = ("/round/", "/matchmaking/", "/discoverability/", "/bots", "/playcount",
                       "/onlinecheck", "/feature-flags", "/missions", "/highscore/",
                       "/user/config")
LOGIN_ONLY_PATHS = ("/user/news", "/game-events/me", "/round/check", "/usersettings/photonregion",
                    "/user-equipped-cosmetics/update", "/user/terms-of-service", "/user/age")

# BackendReward: Type 5 PassTokens, 6 XP, 7 Trophies, 8 Crowns (enums do cliente).
REWARD_TYPE = {"PASSTOKENS": 5, "XP": 6, "TROPHIES": 7, "CROWNS": 8}
REWARD_SOURCE_EVENT = 3


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def create_tables(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS player_progress(user_id INTEGER PRIMARY KEY,
      crowns INTEGER NOT NULL DEFAULT 0, trophies INTEGER NOT NULL DEFAULT 0,
      experience INTEGER NOT NULL DEFAULT 0, skill_rating INTEGER NOT NULL DEFAULT 0,
      updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS round_claims(user_id INTEGER NOT NULL, game_key TEXT NOT NULL,
      round_number INTEGER NOT NULL, rounds_won INTEGER NOT NULL, rewards TEXT NOT NULL,
      created_at TEXT NOT NULL, PRIMARY KEY(user_id, game_key, round_number));
    CREATE TABLE IF NOT EXISTS request_log(id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL, method TEXT NOT NULL, path TEXT NOT NULL, status INTEGER NOT NULL,
      auth INTEGER NOT NULL, size INTEGER NOT NULL, body_token INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS idx_request_log_ts ON request_log(ts);
    """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(request_log)")}
    if "body_token" not in columns:
        conn.execute("ALTER TABLE request_log ADD COLUMN body_token INTEGER NOT NULL DEFAULT 0")


# ------------------------------------------------------------------ helpers

def load_shared(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def android_levels(shared):
    out = []
    for item in shared.get("RoundLevels_v2") or []:
        level = item.get("LevelID")
        if not level:
            continue
        platforms = item.get("Platforms") or []
        if platforms and "android" not in platforms:
            continue
        if any(int(r.get("Chance") or 0) > 0 for r in item.get("AllowedRounds") or []):
            out.append(level)
    return out


def _identity(backend):
    row, _reason = wheel.request_identity(backend)
    if row is None:
        # Fallback: deviceId no corpo/cabecalho (mesmo criterio das rotas legadas).
        return backend._resolve_legacy_user(backend.request.get_json(silent=True) or {})
    return row, row["device_id"] or ""


def _body(backend):
    data = backend.request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def rounds_won_from_v4(payload, user_id, path_round):
    """Mesma regra do cliente: UsersLastRound -> RoundPayloads -> Placements."""
    if isinstance(payload, dict) and payload:
        last = _int((payload.get("UsersLastRound") or {}).get(str(user_id)), 0)
        expected = _int(payload.get("ExpectedRounds"), 3) or 3
        rounds = payload.get("RoundPayloads") or {}
        if last > 0:
            return _outcome(last, expected, user_id, rounds)
        best = 0
        for key, value in rounds.items():
            if not isinstance(value, dict):
                continue
            placed = str(user_id) in {str(k) for k in (value.get("Placements") or {})}
            elim = str(user_id) in {str(v) for v in (value.get("EliminatedPlayers") or [])}
            if placed or elim:
                best = max(best, _int(key))
        if best:
            return _outcome(best, expected, user_id, rounds)
        place = (payload.get("Placements") or {}).get(str(user_id))
        current = _int(payload.get("CurrentRound"), expected) or expected
        if place is not None:
            return min(3, current) if _int(place) == 1 else max(0, min(3, current) - 1)
    return max(0, min(3, _int(path_round, 1)))


def _outcome(last, expected, user_id, rounds):
    value = rounds.get(str(last))
    if isinstance(value, dict):
        if str(user_id) in {str(v) for v in (value.get("EliminatedPlayers") or [])}:
            return max(0, last - 1)
        place = (value.get("Placements") or {}).get(str(user_id))
        if place is not None:
            return last if _int(place) == 1 else max(0, last - 1)
    if expected and last >= expected:
        return last
    return max(0, last - 1)


def progress_values(conn, user_id):
    """Progresso persistido (trofeus, coroas, XP, rating) sem criar linha."""
    try:
        row = conn.execute("SELECT * FROM player_progress WHERE user_id=?", (user_id,)).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    return {"crowns": row["crowns"] if row else 0, "trophies": row["trophies"] if row else 0,
            "experience": row["experience"] if row else 0,
            "skill_rating": row["skill_rating"] if row else 0}


def progress(conn, user_id):
    row = conn.execute("SELECT * FROM player_progress WHERE user_id=?", (user_id,)).fetchone()
    if row is None:
        conn.execute("INSERT OR IGNORE INTO player_progress(user_id,updated_at) VALUES (?,?)",
                     (user_id, now_iso()))
        conn.commit()
        row = conn.execute("SELECT * FROM player_progress WHERE user_id=?", (user_id,)).fetchone()
    return row


def _claim(conn, user_id, game_key, round_number, rounds_won, rewards):
    try:
        conn.execute("INSERT INTO round_claims(user_id,game_key,round_number,rounds_won,rewards,created_at) "
                     "VALUES (?,?,?,?,?,?)",
                     (user_id, game_key, round_number, rounds_won, json.dumps(rewards), now_iso()))
        return True
    except Exception:  # noqa: BLE001 - duplicado (PK) => nao paga duas vezes
        return False


def _add_pass_tokens(backend, user_id, amount):
    if amount <= 0:
        return
    backend.battle_pass_for_user(user_id)
    conn = backend.db()
    conn.execute("UPDATE battle_passes SET pass_tokens=pass_tokens+?, updated_at=? WHERE user_id=?",
                 (int(amount), now_iso(), user_id))
    conn.commit()


def regular_rewards(shared, rounds_won):
    table = shared.get("RoundRewards") or []
    entry = table[min(max(0, rounds_won), len(table) - 1)] if table else {}
    return {
        "crowns": _int(entry.get("Crowns")), "trophies": _int(entry.get("Trophies")),
        "experience": _int(entry.get("XP")) or 100, "passTokens": _int(entry.get("PassTokens")),
        "rating": _int(entry.get("Rating")), "gems": 0,
    }


def event_reward_entries(event, round_number, won):
    """Converte EventRounds.RoundRewards (e WinnerRewards quando vence) em pares (tipo, valor)."""
    def flatten(items):
        out = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("Type") or "").upper()
            info = str(item.get("TypeInfo") or "")
            amount = _int(item.get("Amount"))
            if kind == "CURRENCY":
                out.append((info or "gems", amount))
            elif kind == "PASSTOKENS":
                out.append(("passTokens", amount))
            elif kind == "XP":
                out.append(("experience", amount))
            elif kind == "TROPHIES":
                out.append(("trophies", amount))
            elif kind == "CROWNS":
                out.append(("crowns", amount))
        return out

    total = {}
    rounds = event.get("EventRounds") or []
    definition = next((r for r in rounds if _int(r.get("RoundNumber"), -1) == round_number), None)
    if definition is None and rounds:
        definition = rounds[0]
    entries = flatten((definition or {}).get("RoundRewards"))
    winners = _int((definition or {}).get("Winners"), 1) or 1
    if won:
        entries += flatten((event.get("WinnerRewards") or {}).get("Rewards"))
    for key, amount in entries:
        total[key] = total.get(key, 0) + max(0, amount)
    return total, winners


def with_progress(backend, user, user_id):
    row = progress(backend.db(), user_id)
    user = dict(user)
    user.update({"Crowns": row["crowns"], "crowns": row["crowns"],
                 "Trophies": row["trophies"], "trophies": row["trophies"],
                 "Experience": row["experience"], "experience": row["experience"],
                 "SkillRating": row["skill_rating"], "skillRating": row["skill_rating"]})
    profile = dict(user.get("userProfile") or {})
    profile.update({"trophies": row["trophies"], "crowns": row["crowns"],
                    "experience": row["experience"]})
    user["userProfile"] = profile
    return user


def backend_rewards(entries, source=0):
    out = []
    for key, amount in entries:
        code = REWARD_TYPE.get(str(key).upper())
        if amount <= 0 or code is None:
            continue
        out.append({"Type": code, "TypeInfo": str(key).upper(), "Amount": amount,
                    "SourceType": source, "NestedRewards": [],
                    "type": code, "typeInfo": str(key).upper(), "amount": amount})
    return out


def _dedupe_key(backend, user_id, body):
    payload = body.get("ClientViewPayload") if isinstance(body.get("ClientViewPayload"), dict) else {}
    placements = body.get("ClientViewPlacements") if isinstance(body.get("ClientViewPlacements"), dict) else {}
    game_id = str(payload.get("GameId") or placements.get("GameId") or body.get("GameId")
                  or f"{user_id}:{int(time.time()) // 3600}")
    return hashlib.sha256(game_id.encode()).hexdigest()[:24]


# ------------------------------------------------------------------ registration

_DB_PATH = {"path": None}


def _has_token_field(payload):
    pending = [payload]
    visited = 0
    token_keys = {"accesstoken", "useraccesstoken", "token"}
    while pending and visited < 256:
        current = pending.pop()
        visited += 1
        if isinstance(current, dict):
            for key, value in current.items():
                normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
                if normalized in token_keys and isinstance(value, str) and value.strip():
                    return True
                if isinstance(value, (dict, list)):
                    pending.append(value)
        elif isinstance(current, list):
            pending.extend(value for value in current if isinstance(value, (dict, list)))
    return False


def after_request(response):
    """Grava metadados seguros; body_token é booleano, nunca o valor."""
    import sqlite3
    from flask import request
    path = request.path
    status = response.status_code
    if not (status >= 400 or path.startswith(LOG_PREFIXES)) or not _DB_PATH["path"]:
        return response
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) and request.form:
            payload = request.form.to_dict()
        body_token = int(_has_token_field(payload))
        conn = sqlite3.connect(_DB_PATH["path"], timeout=2)
        conn.execute("INSERT INTO request_log(ts,method,path,status,auth,size,body_token) VALUES (?,?,?,?,?,?,?)",
                     (now_iso(), request.method, path[:160], int(status),
                      1 if request.headers.get("Authorization") else 0,
                      int(response.content_length or 0), body_token))
        conn.execute("DELETE FROM request_log WHERE id <= (SELECT MAX(id) - ? FROM request_log)",
                     (LOG_KEEP,))
        conn.commit()
        conn.close()
    except Exception:  # noqa: BLE001 - diagnostico nunca derruba a rota
        pass
    return response


def register(app, backend, shared_path):
    _DB_PATH["path"] = backend.DB
    from flask import Response, jsonify, request

    def _login_only():
        return not backend.LOGIN_ONLY

    def _guard():
        return jsonify({"errorCode": 404, "errorMessage": "Rota disponivel apenas no servico Login.",
                        "errorReference": "login_only"}), 404

    def _shared():
        return load_shared(shared_path)

    def online_check():
        if _login_only():
            return _guard()
        return jsonify({"Online": True, "online": True})

    def matchmaking_filter():
        if _login_only():
            return _guard()
        value = f"$StumbleFast_{CLIENT_VERSION}_SA"
        return jsonify({"MatchmakingFilter": value, "matchmakingFilter": value})

    def discoverability():
        if _login_only():
            return _guard()
        return jsonify([])

    def playcount():
        if _login_only():
            return _guard()
        raw = request.args.get("matchIds") or request.args.get("matchIds[]") or ""
        ids = [part.strip() for part in raw.split(",") if part.strip()]
        counts = {mid: 1_000_000 for mid in ids}
        return jsonify({"PlayCounts": counts, "playCounts": counts})

    def bots():
        if _login_only():
            return _guard()
        shared = _shared()
        def ids(name, key):
            values = []
            for item in shared.get(name) or []:
                value = item.get(key) if isinstance(item, dict) else None
                if value:
                    values.append(value)
            return values
        skins = ids("Skins_v4", "SkinID") or ["SKIN1", "SKIN2"]
        footsteps = ids("Footsteps_v2", "ID") or ["footsteps_smoke"]
        animations = ids("Animations_v2", "ID") or ["animation1"]
        emotes = [item for item in shared.get("Emotes_v2") or []
                  if isinstance(item, dict) and (item.get("ID") or item.get("InternalID"))]
        if not emotes:
            emotes = [{"ID": "emote_cry", "InternalID": 1}]
        out = []
        for i in range(BOT_POOL):
            social = []
            for j in range(4):
                emote = emotes[(i + j) % len(emotes)]
                social.append(_int(emote.get("InternalID"), (i + j) % len(emotes) + 1) or 1)
            out.append({"Id": i + 1, "Username": f"Stumbler{2000 + i}",
                        "SkinId": skins[i % len(skins)], "FootstepsId": footsteps[i % len(footsteps)],
                        "AnimationId": animations[i % len(animations)], "SocialEmoteIds": social})
        return jsonify(out)

    def user_config():
        if _login_only():
            return _guard()
        data = _shared()
        raw = json.dumps(data, separators=(",", ":")).encode()
        etag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
        if request.headers.get("If-None-Match") == etag:
            return Response(status_code=304)
        return Response(raw, mimetype="application/json", headers={"ETag": etag,
                                                                   "Cache-Control": "no-cache"})

    def empty_list():
        if _login_only():
            return _guard()
        return jsonify([])

    def missions():
        if _login_only():
            return _guard()
        return jsonify({"MissionsProgressionsUpdated": [], "MissionsAutoClaimedData": [],
                        "SegmentedMissions": [], "MilestonesAutoClaimedData": []})

    def highscore(kind):
        if _login_only():
            return _guard()
        return jsonify({"scores": []})

    def round_check():
        if _login_only():
            return _guard()
        return jsonify({"Valid": True, "valid": True})

    def game_events_me():
        if _login_only():
            return _guard()
        return jsonify([])

    def photon_region():
        if _login_only():
            return _guard()
        body = _body(backend)
        region = body.get("PhotonRegion") or body.get("photonRegion") or "SA"
        row, device_id = _identity(backend)
        user = backend.legacy_user(row, device_id) if row is not None else {}
        user = dict(user) if user else {}
        settings = dict(user.get("Settings") or {})
        settings["PhotonServerRegion"] = region
        user["Settings"] = settings
        user["Region"] = region
        user["region"] = region
        return jsonify({"success": True, "User": user, "user": user,
                        "PhotonRegion": region, "photonRegion": region,
                        "PhotonServerRegion": region})

    def equip_update():
        if _login_only():
            return _guard()
        body = _body(backend)
        row, device_id = _identity(backend)
        equipped = body.get("EquippedCosmetics") or body.get("equippedCosmetics")
        if not isinstance(equipped, dict):
            equipped = {k: v for k, v in body.items() if isinstance(v, str)}
        photon_jwt = ""
        if row is not None:
            photon_jwt = backend.make_photon_jwt(
                backend._stumble_id(row["id"], device_id), device_id or row["device_id"] or "",
                row["nick"])
        return jsonify({"EquippedCosmetics": equipped, "equippedCosmetics": equipped,
                        "PhotonJwt": photon_jwt})

    def user_only(_kind=None):
        if _login_only():
            return _guard()
        row, device_id = _identity(backend)
        user = backend.legacy_user(row, device_id) if row is not None else {}
        if row is not None:
            user = with_progress(backend, user, row["id"])
        return jsonify({"User": user, "user": user})

    def finish_simple(round):
        round_number = round
        """GET /round/finish/<r> e /round/finishv2/<r>: {User, Rewards{crowns,skillRating,experience}}."""
        if _login_only():
            return _guard()
        shared = _shared()
        rounds_won = max(0, min(3, _int(round_number, 1)))
        reward = regular_rewards(shared, rounds_won)
        row, device_id = _identity(backend)
        user = {}
        if row is not None:
            conn = backend.db()
            game_key = _dedupe_key(backend, row["id"], _body(backend))
            progress(conn, row["id"])
            if _claim(conn, row["id"], "legacy:" + game_key, rounds_won, rounds_won, reward):
                conn.execute("""UPDATE player_progress SET crowns=crowns+?, trophies=trophies+?,
                    experience=experience+?, skill_rating=skill_rating+?, updated_at=? WHERE user_id=?""",
                             (reward["crowns"], reward["trophies"], reward["experience"],
                              reward["rating"], now_iso(), row["id"]))
                conn.commit()
                _add_pass_tokens(backend, row["id"], reward["passTokens"])
            user = with_progress(backend, backend.legacy_user(row, device_id), row["id"])
        return jsonify({"User": user, "Rewards": {"crowns": reward["crowns"],
                                                  "skillRating": reward["rating"],
                                                  "experience": reward["experience"]},
                        "user": user})

    def finish_v4(kind):
        """Fim de rodada V4 (regular, evento ou party custom)."""
        def view(round=None, round_number=None):
            if _login_only():
                return _guard()
            shared = _shared()
            body = _body(backend)
            payload = body.get("ClientViewPayload") if isinstance(body.get("ClientViewPayload"), dict) else {}
            row, device_id = _identity(backend)
            user_id = row["id"] if row is not None else 0
            round_number = round_number or round
            rounds_won = rounds_won_from_v4(payload, user_id, round_number or body.get("Round") or 1)
            game_type = str(payload.get("GameType") or body.get("GameType") or "")
            is_custom = game_type.upper().replace("_", "") == "CUSTOMPARTY"
            levels = android_levels(shared)
            level_ids = [l for l in (body.get("LevelIds") or []) if l] or levels[:3]
            rewards, reward_list, gems = {}, [], 0
            if row is not None and not is_custom:
                conn = backend.db()
                game_key = _dedupe_key(backend, row["id"], body)
                current_round = _int(round_number or body.get("Round") or payload.get("CurrentRound"), 1) or 1
                if kind == "event":
                    event = _active_event(shared, body, payload)
                    won = rounds_won >= 1
                    total, _winners = event_reward_entries(event, current_round, won)
                    gems = total.get("gems", 0)
                    paid = {k: v for k, v in total.items() if k != "gems" and v}
                    rewards = {"crowns": paid.get("crowns", 0), "trophies": paid.get("trophies", 0),
                               "experience": paid.get("experience", 0),
                               "passTokens": paid.get("passTokens", 0), "rating": 0, "gems": gems}
                else:
                    rewards = regular_rewards(shared, rounds_won)
                progress(conn, row["id"])
                if not _claim(conn, row["id"], f"{kind}:{game_key}", current_round, rounds_won, rewards):
                    gems = 0
                    rewards = {k: 0 for k in rewards}  # rodada repetida: nada a pagar
                else:
                    conn.execute("""UPDATE player_progress SET crowns=crowns+?, trophies=trophies+?,
                        experience=experience+?, skill_rating=skill_rating+?, updated_at=? WHERE user_id=?""",
                                 (rewards["crowns"], rewards["trophies"], rewards["experience"],
                                  rewards["rating"], now_iso(), row["id"]))
                    conn.commit()
                    _add_pass_tokens(backend, row["id"], rewards["passTokens"])
                    if rewards.get("gems"):
                        wheel.add_currency(conn, row["id"], "gems", rewards["gems"], "event_round", game_key)
                        conn.commit()
                    reward_list = backend_rewards([
                        ("crowns", rewards["crowns"]), ("trophies", rewards["trophies"]),
                        ("experience", rewards["experience"]), ("passTokens", rewards["passTokens"])],
                        REWARD_SOURCE_EVENT if kind == "event" else 0)
            client_view = dict(payload) if payload else {}
            client_view.setdefault("CurrentRound", _int(round_number or body.get("Round"), 1) or 1)
            client_view.setdefault("ExpectedRounds", 3)
            client_view.setdefault("GameType", "Event" if kind == "event" else
                                   ("CustomParty" if is_custom else "Regular"))
            client_view.setdefault("GameId", body.get("GameId") or "")
            client_view.setdefault("FrameNumber", 0)
            user = {}
            if row is not None:
                user = with_progress(backend, backend.legacy_user(row, device_id, rewards=reward_list),
                                     row["id"])
            backend.app.logger.info("round finish kind=%s user=%s won=%s auth=%s",
                                    kind, row["id"] if row is not None else "-", rounds_won,
                                    bool(row))
            # "User" primeiro: o parser do cliente so aplica o User quando o
            # JSON comeca com {"User": (Backend.HandleResponse).
            return Response(json.dumps({
                "User": user,
                "ClientViewPayload": client_view,
                "ClientViewPlacements": body.get("ClientViewPlacements"),
                "FriendsCount": 0,
                "LevelIds": level_ids,
                "MissionsProgression": {},
                "SignedPayload": "",
                "Rewards": {"crowns": rewards.get("crowns", 0), "skillRating": rewards.get("rating", 0),
                            "experience": rewards.get("experience", 0),
                            "Crowns": rewards.get("crowns", 0), "Trophies": rewards.get("trophies", 0),
                            "XP": rewards.get("experience", 0), "PassTokens": rewards.get("passTokens", 0),
                            "Gems": gems, "RewardList": reward_list},
                "user": user,
            }, separators=(",", ":")), mimetype="application/json")
        return view

    def custom_round(rest=None):
        if _login_only():
            return _guard()
        row, device_id = _identity(backend)
        user = with_progress(backend, backend.legacy_user(row, device_id), row["id"]) \
            if row is not None else {}
        return jsonify({"User": user, "user": user,
                        "message": "Custom round finished successfully"})

    def event_finish_v3(region, appid, jwt, event_id):
        if _login_only():
            return _guard()
        shared = _shared()
        event = next((e for e in shared.get("GameEvents") or [] if e.get("Id") == event_id), None)
        body = _body(backend)
        round_number = _int(body.get("Round") or body.get("round"), 1) or 1
        row, device_id = _identity(backend)
        payload = body.get("ClientViewPayload") if isinstance(body.get("ClientViewPayload"), dict) else {}
        rounds_won = rounds_won_from_v4(payload, row["id"] if row is not None else 0, round_number)
        rewards = {"XP": 0, "PASSTOKENS": 0, "TROPHIES": 0, "CROWNS": 0, "Gems": 0}
        reward_list = []
        user = {}
        if event is None:
            backend.app.logger.info("event finish unknown event auth=%s", bool(row))
        elif row is not None:
            total, _winners = event_reward_entries(event, round_number, rounds_won >= 1)
            rewards.update({"XP": total.get("experience", 0), "PASSTOKENS": total.get("passTokens", 0),
                            "TROPHIES": total.get("trophies", 0), "CROWNS": total.get("crowns", 0),
                            "Gems": total.get("gems", 0)})
            conn = backend.db()
            game_key = _dedupe_key(backend, row["id"], body)
            progress(conn, row["id"])
            if not _claim(conn, row["id"], f"event3:{event_id}:{game_key}", round_number, rounds_won, rewards):
                rewards = {k: 0 for k in rewards}
            else:
                conn.execute("""UPDATE player_progress SET crowns=crowns+?, trophies=trophies+?,
                    experience=experience+?, updated_at=? WHERE user_id=?""",
                             (rewards["CROWNS"], rewards["TROPHIES"], rewards["XP"], now_iso(), row["id"]))
                conn.commit()
                _add_pass_tokens(backend, row["id"], rewards["PASSTOKENS"])
                if rewards["Gems"]:
                    wheel.add_currency(conn, row["id"], "gems", rewards["Gems"], "event_round", event_id)
                    conn.commit()
                reward_list = backend_rewards([("experience", rewards["XP"]),
                                               ("passTokens", rewards["PASSTOKENS"]),
                                               ("trophies", rewards["TROPHIES"]),
                                               ("crowns", rewards["CROWNS"])], REWARD_SOURCE_EVENT)
            user = with_progress(backend, backend.legacy_user(row, device_id, rewards=reward_list), row["id"])
        backend.app.logger.info("event finish v3 event=%s user=%s", event_id,
                                row["id"] if row is not None else "-")
        return jsonify({"User": user, "user": user, "EventId": event_id, "eventId": event_id,
                        "Region": region, "region": region, "Rewards": rewards,
                        "RewardList": reward_list,
                        "UpdatedUser": user, "SignedPayload": body.get("SignedPayload") or ""})

    def debug_requests():
        if not (backend.LOGIN_ONLY or backend.BACKBONE_ONLY):
            return _guard()
        limit = max(1, min(_int(request.args.get("limit"), 200), LOG_KEEP))
        rows = backend.db().execute(
            "SELECT ts,method,path,status,auth,size,body_token FROM request_log ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
        items = [{"t": r["ts"], "m": r["method"], "p": r["path"], "s": r["status"],
                  "auth": bool(r["auth"]), "body_token": bool(r["body_token"]),
                  "b": r["size"]} for r in reversed(rows)]
        misses = {}
        for item in items:
            if item["s"] >= 400:
                key = f'{item["m"]} {item["p"]}'
                misses[key] = misses.get(key, 0) + 1
        return jsonify({"count": len(items), "errors": misses, "requests": items})

    app.add_url_rule("/onlinecheck", endpoint="match_onlinecheck", view_func=online_check,
                     methods=["GET", "POST"])
    for index, rule in enumerate(("/matchmaking/filter", "/matchmaking/filter/")):
        app.add_url_rule(rule, endpoint=f"match_mm_filter_{index}", view_func=matchmaking_filter,
                         methods=["GET"])
    for rule in ("/discoverability/interactions", "/discoverability/interactions/"):
        app.add_url_rule(rule, endpoint="match_discoverability", view_func=discoverability,
                         methods=["GET", "POST"])
    app.add_url_rule("/playcount", endpoint="match_playcount", view_func=playcount, methods=["GET"])
    for rule in ("/bots", "/bots/"):
        app.add_url_rule(rule, endpoint="match_bots", view_func=bots, methods=["GET"])
    app.add_url_rule("/user/config", endpoint="match_user_config", view_func=user_config,
                     methods=["GET"])
    app.add_url_rule("/feature-flags", endpoint="match_feature_flags", view_func=empty_list,
                     methods=["GET"])
    app.add_url_rule("/user/news", endpoint="match_user_news", view_func=empty_list,
                     methods=["GET", "POST"])
    app.add_url_rule("/missions", endpoint="match_missions", view_func=missions, methods=["GET"])
    for rule in ("/highscore/<string:kind>/list", "/highscore/<string:kind>/list/"):
        app.add_url_rule(rule, endpoint="match_highscore", view_func=highscore, methods=["GET"])
    app.add_url_rule("/round/check", endpoint="match_round_check", view_func=round_check,
                     methods=["GET", "POST"])
    app.add_url_rule("/game-events/me", endpoint="match_game_events_me", view_func=game_events_me,
                     methods=["GET", "POST"])
    app.add_url_rule("/usersettings/photonregion", endpoint="match_photon_region",
                     view_func=photon_region, methods=["PUT", "POST"])
    app.add_url_rule("/user-equipped-cosmetics/update", endpoint="match_equip_update",
                     view_func=equip_update, methods=["POST"])
    app.add_url_rule("/user/terms-of-service", endpoint="match_terms", view_func=user_only,
                     methods=["POST"])
    app.add_url_rule("/user/age", endpoint="match_age", view_func=user_only, methods=["POST"])
    for rule in ("/round/finish/<int:round>", "/round/finishv2/<int:round>"):
        app.add_url_rule(rule, endpoint="match_finish_simple_" + rule.split("/")[2],
                         view_func=finish_simple, methods=["GET", "POST"])
    for kind, prefix in (("regular", "/round/finish/v4"), ("event", "/round/eventfinish/v4")):
        view = finish_v4(kind)
        for rule in (prefix, prefix + "/", prefix + "/<int:round>", prefix + "/<int:round>/"):
            app.add_url_rule(rule, endpoint=f"match_finish_v4_{kind}_{rule.count('/')}", view_func=view,
                             methods=["POST"])
    v3 = finish_v4("regular")
    for rule in ("/round/finish/v3", "/round/finish/v3/", "/round/finish/v3/<int:round>"):
        app.add_url_rule(rule, endpoint="match_finish_v3_" + str(rule.count("/")), view_func=v3,
                         methods=["POST"])
    ev3 = finish_v4("event")
    for rule in ("/round/eventfinish/v3/<int:round>", "/round/eventfinish/v3"):
        app.add_url_rule(rule, endpoint="match_eventfinish_v3_" + str(rule.count("/")), view_func=ev3,
                         methods=["POST"])
    for rule in ("/round/customroundfinish", "/round/customroundfinish/",
                 "/round/customroundfinish/<path:rest>"):
        app.add_url_rule(rule, endpoint="match_custom_" + str(rule.count("/")), view_func=custom_round,
                         methods=["POST"])
    app.add_url_rule("/round/eventfinish/v3/<string:region>/<string:appid>/<string:jwt>/<string:event_id>",
                     endpoint="match_eventfinish_v3_full", view_func=event_finish_v3, methods=["POST"])
    app.add_url_rule("/debug/requests", endpoint="match_debug_requests", view_func=debug_requests,
                     methods=["GET"])
    app.after_request(after_request)


def _active_event(shared, body, payload):
    events = shared.get("GameEvents") or []
    wanted = (body.get("EventId") or body.get("GameEventId") or payload.get("EventId")
              or payload.get("GameEventId") or payload.get("MatchId"))
    for event in events:
        if wanted and event.get("Id") == wanted:
            return event
    return next((e for e in events if e.get("Visible") and e.get("ActiveOnRuntime")), events[0] if events else {})

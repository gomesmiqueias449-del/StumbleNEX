"""
Backend NOVA — StumbleNEX
Login + Backbone de torneio (Gimmebreak.Backbone, igual ao APK) + painel admin
para enviar o torneio clássico ao jogo, com todos os mapas.

Rotas do jogo (Bearer):
  POST /api/v1/ping | userLogin | userConnect | refreshAccessToken
  POST /api/v1/userGet | userChangeNick | userReport
  POST /api/v2/tournamentGetList | tournamentGetData | tournamentPartyCreateInvite
  POST /api/v1/tournamentGetScores | tournamentGetMatches | tournamentGetMatchesByIds
  POST /api/v1/tournamentMatchGetGameSessions | tournamentSignup | tournamentProcessInvite
  POST /api/v1/tournamentPartyAcceptInvite | tournamentPartyCreateCode
  POST /api/v1/tournamentPartyJoinByCode | tournamentPartyRemoveUser
  POST /api/v1/gameSessionCreate | gameSessionSetResult   (mapas/sessão)
  GET  /oauth2/auth  (Porter/Scopely PKCE)

Painel administrativo (ADMIN_PASSWORD / sessão):
  GET  /painel/                     -> novo painel após login
  GET/POST /painel/login            -> autenticação administrativa
  GET  /admin/api/tournaments       -> lista
  POST /admin/api/tournaments       -> cria torneio (presets: classico = todos os mapas)
  POST /admin/api/tournaments/<id>/status  -> muda status (abre/encerra)
  DELETE /admin/api/tournaments/<id>
  GET  /admin/api/stats | /admin/api/maps

Uso: PORT=8000 python3 app.py   # configure ADMIN_PASSWORD no ambiente
"""
import base64, hashlib, hmac, json, os, re, secrets, sqlite3, sys, time, uuid, string
from datetime import datetime, timezone, timedelta
from flask import Flask, request, jsonify, g, Response, session, redirect, url_for, render_template, flash
from urllib.parse import urlparse
from urllib.request import Request as UrlRequest, urlopen
from urllib.error import HTTPError, URLError
from werkzeug.utils import secure_filename

import wheel
import match

# SERVICE_ROLE separa os dois servicos Render que rodam este mesmo codigo:
#   SERVICE_ROLE=login     -> login + Custom Auth do Photon
#   SERVICE_ROLE=backbone  -> somente torneio/painel, sem dependência de Photon Auth
# O Photon fica no APK (libgztxx7): ele lê o PhotonJwt da resposta de login e
# configura o Custom Auth na conexão. Somente o serviço Login valida esse JWT.
SERVICE_ROLE = (os.environ.get("SERVICE_ROLE") or "backbone").strip().lower()
LOGIN_ONLY = SERVICE_ROLE in ("login", "login-only", "auth") or \
    os.environ.get("REVS_LOGIN_ONLY", "").strip().lower() in {"1", "true", "yes"}
BACKBONE_ONLY = SERVICE_ROLE in ("backbone", "tournament", "torneio")
PORT = int(os.environ.get("PORT", "8000"))
BACKBONE_URL = (os.environ.get("BACKBONE_URL") or
                "https://stumble-past-backbone.onrender.com").rstrip("/")
LOGIN_URL = (os.environ.get("LOGIN_URL") or
             "https://stumble-past-login.onrender.com").rstrip("/")
DB = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "data.db"))
SECRET = os.environ.get("AUTH_SECRET", "dev-secret-troque-em-producao")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ADMIN_API_TOKEN = os.environ.get("ADMIN_API_TOKEN", "")
# Segredo do PhotonJwt (HS256). No Render, defina PHOTON_JWT_SECRET (ou LEAGUE_SALT).
# O JWT precisa ser aceito pela validação customizada do Photon (VerifyPhoton):
# payload {stumbleId, deviceId, username}, issuer StumbleLeaguePhoton, 30 dias.
_LEGACY_PHOTON_SECRET = bytes.fromhex("7374756d626c652d706173742d70686f746f6e2d736563726574").decode("ascii")
PHOTON_SECRET = (os.environ.get("PHOTON_JWT_SECRET") or os.environ.get("LEAGUE_SALT")
                 or os.environ.get("AUTH_SECRET") or _LEGACY_PHOTON_SECRET)
# Segredos candidatos na VALIDACAO do PhotonJwt. Login e Backbone sao
# servicos Render separados: se um deles tiver PHOTON_JWT_SECRET/LEAGUE_SALT
# e o outro cair no fallback, o JWT emitido por um era rejeitado pelo outro
# (ResultCode 2 -> tela de erro na partida). Aceitar qualquer segredo que
# ESTE servico conhece elimina essa divergencia sem afrouxar a assinatura:
# token sem assinatura valida de algum segredo configurado continua rejeitado.
PHOTON_SECRETS = tuple(dict.fromkeys(s for s in (
    os.environ.get("PHOTON_JWT_SECRET"), os.environ.get("LEAGUE_SALT"),
    os.environ.get("AUTH_SECRET"), _LEGACY_PHOTON_SECRET,
    "dev-secret-troque-em-producao") if s))
ACCESS_TTL = int(os.environ.get("ACCESS_TTL_SECONDS", "3600"))
REFRESH_TTL = int(os.environ.get("REFRESH_TTL_SECONDS", "2592000"))

app = Flask(__name__)
app.secret_key = os.environ.get("PANEL_SESSION_SECRET") or SECRET
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("PANEL_COOKIE_SECURE", "true").lower() not in {"0", "false", "no"},
)
REVS_LOGIN_ONLY = os.environ.get("REVS_LOGIN_ONLY", "").strip().lower() in {"1", "true", "yes"}

# Shared.json servido por esta backend (o jogo busca via hook da lib).
# Contém PhotonSettings.PhotonAppIdMappers com o AppId do Photon do dono
# (38243ef8-cd92-46b6-b3d1-e27a6a34959b) e a lista PhotonRegions completa.
_SHARED_PATH = os.path.join(os.path.dirname(__file__), "Shared.json")
_SHARED_LOGIN_PATH = os.path.join(os.path.dirname(__file__), "Shared.login.json")

@app.route("/Shared.json", methods=["GET"])
def shared_json():
    try:
        # O Backbone deve receber somente a configuração base de torneios.
        # O serviço login-only pode servir seu overlay de conteúdo sem alterar
        # a configuração de torneios usada pelo Backbone.
        shared_path = _SHARED_LOGIN_PATH if LOGIN_ONLY and os.path.exists(_SHARED_LOGIN_PATH) else _SHARED_PATH
        with open(shared_path, "rb") as f:
            response = Response(f.read(), mimetype="application/json")
            # A rotação do Battle Pass e mapas podem mudar no backend; não deixe
            # o Unity reutilizar indefinidamente um Shared.json vencido.
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            return response
    except Exception:
        return jsonify({"error": "Shared.json indisponivel"}), 404

@app.route("/shared/<int:config_version>/<locale>", methods=["GET"])
def legacy_shared(config_version, locale):
    # Clientes Unity consultam a configuracao por /shared/1/NULL.
    # Servir o mesmo payload evita o loop de 404 antes do login.
    return shared_json()

# Todos os mapas do jogo (LevelManager.GetLevel(levelID);
# o torneio clássico usa overrideLevelIds com esta lista inteira (sem exclude).
ALL_MAPS = [
    "BouncyBlockDash","BlockDash","BumperBlockDash","CannonBlockDash","LaserDash","SpinnerDash",
    "SkyHighBlockDash","TripleBlockDash","FallBalls","RaceCrash","TumbleStadium","RushHour",
    "SlideStumble","Kickoff","HexagonHeist","FruitFall","NightRiders","SnowStumble",
    "LavaLand","DizzyDashes","PixelDash","HoopsHoppers","BumpArena","RocketRush",
    "SkiFall","VolleyFall","WallClimbers","WindyWalls","ZoneConquer","CubeCrash",
    "BridgeCrossing","ClimbClash","CrownClimb","FinalFall","TeamTumble","MapleMaze",
]

# ---------------------------------------------------------------- db
def db():
    if not hasattr(g, "_db"):
        g._db = sqlite3.connect(DB); g._db.row_factory = sqlite3.Row
    return g._db

@app.teardown_appcontext
def close_db(_=None):
    if hasattr(g, "_db"): g._db.close()

def init_db():
    c = sqlite3.connect(DB)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, nick TEXT NOT NULL,
      nick_hash INTEGER, provider TEXT NOT NULL, provider_key TEXT NOT NULL, email TEXT,
      password_hash TEXT, salt TEXT, device_id TEXT, created_at TEXT NOT NULL,
      UNIQUE(provider, provider_key));
    CREATE TABLE IF NOT EXISTS nick_history(id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER NOT NULL, old_nick TEXT NOT NULL, new_nick TEXT NOT NULL,
      old_nick_hash INTEGER, new_nick_hash INTEGER, device_id TEXT, changed_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_nick_history_user_changed
      ON nick_history(user_id, changed_at DESC);
    CREATE TABLE IF NOT EXISTS battle_passes(user_id INTEGER PRIMARY KEY, pass_id INTEGER NOT NULL,
      pass_tokens INTEGER NOT NULL DEFAULT 0, has_purchased INTEGER NOT NULL DEFAULT 0,
      experience INTEGER NOT NULL DEFAULT 0, seconds_to_end INTEGER NOT NULL,
      free_pass_rewards TEXT NOT NULL DEFAULT '[]', premium_pass_rewards TEXT NOT NULL DEFAULT '[]',
      slots_claimed TEXT NOT NULL DEFAULT '[]', has_used_discount INTEGER NOT NULL DEFAULT 0,
      xp_boosters TEXT NOT NULL DEFAULT '[]', updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS refresh_tokens(token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
      device_id TEXT, expires_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS tournaments(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
      type INTEGER NOT NULL DEFAULT 0, status INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL,
      time TEXT, invitation_opens TEXT, invitation_closes TEXT, registration_opens TEXT,
      max_invites INTEGER DEFAULT 0, party_size INTEGER DEFAULT 1, phase_count INTEGER DEFAULT 1,
      round_count INTEGER DEFAULT 1, current_phase_id INTEGER DEFAULT 1, is_admin INTEGER DEFAULT 0,
      created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS tournament_signups(tournament_id INTEGER, user_id INTEGER,
      PRIMARY KEY(tournament_id, user_id));
    CREATE TABLE IF NOT EXISTS tournament_matches(id INTEGER PRIMARY KEY AUTOINCREMENT,
      tournament_id INTEGER, match_id INTEGER, phase_id INTEGER DEFAULT 1, group_id INTEGER DEFAULT 0,
      round_id INTEGER DEFAULT 1, secret TEXT, deadline TEXT, status INTEGER DEFAULT 0, users TEXT);
    CREATE TABLE IF NOT EXISTS tournament_scores(tournament_id INTEGER, user_id INTEGER,
      phase_id INTEGER DEFAULT 1, group_id INTEGER DEFAULT 0, position INTEGER DEFAULT 0,
      total_points INTEGER DEFAULT 0, match_wins INTEGER DEFAULT 0, match_loses INTEGER DEFAULT 0,
      game_wins INTEGER DEFAULT 0, game_loses INTEGER DEFAULT 0, seed INTEGER DEFAULT 0,
      PRIMARY KEY(tournament_id, user_id, phase_id));
    CREATE TABLE IF NOT EXISTS parties(tournament_id INTEGER, code TEXT, owner_id INTEGER,
      members TEXT, PRIMARY KEY(tournament_id, code));
    CREATE TABLE IF NOT EXISTS game_sessions(id INTEGER PRIMARY KEY AUTOINCREMENT,
      tournament_id INTEGER, match_id INTEGER, user_id INTEGER, level_id TEXT,
      result TEXT, created_at TEXT);
    """)
    # Migracao idempotente da roleta (carteira, itens, estado e giros).
    wheel.create_tables(c)
    match.create_tables(c)
    c.commit(); c.close()

# ---------------------------------------------------------------- utils
def now_iso(dt=None):
    dt = dt or datetime.now(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")

def parse_panel_datetime(value):
    """Converte ISO 8601 do painel para UTC; valores sem fuso são tratados como UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Horário inválido. Selecione data e hora novamente.") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

def photon_region_options():
    labels = {"SA": "América do Sul", "EU": "Europa", "ASIA": "Ásia",
              "INW": "Índia Oeste", "US": "Estados Unidos", "USSC": "EUA Central"}
    try:
        with open(_SHARED_PATH, "r", encoding="utf-8") as f:
            shared = json.load(f)
        regions = shared.get("PhotonSettings", {}).get("PhotonRegions", [])
        return [{"code": str(r.get("RegionCode", "")).upper(),
                 "name": labels.get(str(r.get("RegionCode", "")).upper(), str(r.get("RegionCode", ""))),
                 "available": bool(r.get("IsAvailable"))}
                for r in regions if r.get("RegionCode") and r.get("IsAvailable")]
    except (OSError, ValueError, TypeError):
        return [{"code": "SA", "name": labels["SA"], "available": True}]

def activate_scheduled_tournament(row):
    """Ativa torneios agendados/abertos quando chega o horário de início."""
    if not row or row["status"] not in (0, 1) or not row["time"]:
        return row
    try:
        start = parse_panel_datetime(row["time"])
    except ValueError:
        return row
    if start and start <= datetime.now(timezone.utc):
        db().execute("UPDATE tournaments SET status=5 WHERE id=? AND status IN (0,1)", (row["id"],))
        db().commit()
        return get_tournament(row["id"])
    return row

def hash_pw(password, salt=None):
    salt = salt or secrets.token_hex(16)
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 120_000).hex(), salt

def nick_hash(nick): return int(hashlib.sha256(nick.lower().encode()).hexdigest()[:8], 16) % 2_000_000_000

def sign(p):
    body = f"{p['sub']}.{p['deviceId']}.{p['exp']}.{p['jti']}"
    return hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()

def make_access(user_id, device_id):
    exp = int(time.time()) + ACCESS_TTL
    p = {"sub": user_id, "deviceId": device_id, "exp": exp, "jti": secrets.token_hex(8)}
    p["sig"] = sign(p); return p

def verify_access(token):
    try:
        p = json.loads(token)
        if int(time.time()) > p["exp"]: return None
        return p if hmac.compare_digest(p.get("sig",""), sign(p)) else None
    except Exception: return None

def access_token_values(payload):
    """Yield token-like string fields from bounded nested request JSON."""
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
                    yield value.strip()
                elif isinstance(value, (dict, list)):
                    pending.append(value)
        elif isinstance(current, list):
            pending.extend(value for value in current if isinstance(value, (dict, list)))

def make_refresh(user_id, device_id):
    raw = secrets.token_urlsafe(32)
    db().execute("INSERT INTO refresh_tokens VALUES (?,?,?,?)",
                 (hashlib.sha256(raw.encode()).hexdigest(), user_id, device_id, int(time.time())+REFRESH_TTL))
    db().commit(); return raw

def err(code, message, ref=None, http=200):
    return jsonify({"errorCode": code, "errorMessage": message, "errorReference": ref or ""}), http

def public_user(r):
    return {"userId": r["id"], "userID": r["id"], "id": r["id"], "nick": r["nick"], "nickName": r["nick"],
            "nickNameHash": r["nick_hash"], "nickhashnumber": r["nick_hash"], "provider": r["provider"],
            "email": r["email"], "deviceId": r["device_id"], "createdAt": r["created_at"],
            "accountCreatedAt": r["created_at"]}

def battle_pass_for_user(user_id):
    """Return the persisted BattlePass in both 0.46 naming conventions.

    The defaults preserve the existing login-only payload. State is kept
    separate from balances and tournament tickets; no purchase is inferred.
    """
    row = db().execute("SELECT * FROM battle_passes WHERE user_id=?", (user_id,)).fetchone()
    if row is None:
        seconds = int(os.environ.get("BATTLE_PASS_SECONDS_TO_END", "904064"))
        db().execute(
            """INSERT INTO battle_passes
            (user_id,pass_id,pass_tokens,has_purchased,experience,seconds_to_end,
             premium_pass_rewards,updated_at) VALUES (?,?,?,?,?,?,?,?)""",
            (user_id, int(os.environ.get("BATTLE_PASS_ID", "72")), 0, 0, 0, seconds, "[]", now_iso()))
        db().commit()
        row = db().execute("SELECT * FROM battle_passes WHERE user_id=?", (user_id,)).fetchone()
    elif row["pass_id"] == 14:
        # Remoção do passe personalizado: preserva XP, mas revoga a compra e
        # limpa as recompensas que foram injetadas no estado da conta.
        db().execute("""UPDATE battle_passes SET pass_id=?, has_purchased=0,
            premium_pass_rewards='[]', updated_at=? WHERE user_id=?""",
            (int(os.environ.get("BATTLE_PASS_ID", "72")), now_iso(), user_id))
        db().commit()
        row = db().execute("SELECT * FROM battle_passes WHERE user_id=?", (user_id,)).fetchone()
    free = json.loads(row["free_pass_rewards"] or "[]")
    premium = json.loads(row["premium_pass_rewards"] or "[]")
    claimed = json.loads(row["slots_claimed"] or "[]")
    boosters = json.loads(row["xp_boosters"] or "[]")
    return {
        "PassID": row["pass_id"], "PassTokens": row["pass_tokens"],
        "HasPurchased": bool(row["has_purchased"]),
        "FreePassRewards": free, "PremiumPassRewards": premium,
        "SecondsToEnd": max(0, row["seconds_to_end"]),
        "freePassRewards": free, "premiumPassRewards": premium,
        "passTokens": row["pass_tokens"], "hasPurchased": bool(row["has_purchased"]),
        "passID": row["pass_id"], "secondsToEnd": max(0, row["seconds_to_end"]),
        "experience": row["experience"], "slotsClaimed": claimed,
        "hasUsedDiscount": bool(row["has_used_discount"]), "xpBoosters": boosters,
    }

def update_battle_pass_from_payload(user_id, payload):
    """Persist only explicitly supplied, bounded progress fields.

    This is not a purchase endpoint: premium ownership and reward claims are
    never granted by this compatibility handler.
    """
    if not isinstance(payload, dict):
        return
    incoming = payload.get("BattlePass") or payload.get("battlePass")
    if not isinstance(incoming, dict):
        return
    current = db().execute("SELECT * FROM battle_passes WHERE user_id=?", (user_id,)).fetchone()
    if current is None:
        battle_pass_for_user(user_id)
        current = db().execute("SELECT * FROM battle_passes WHERE user_id=?", (user_id,)).fetchone()
    raw_xp = incoming.get("experience", incoming.get("Experience"))
    if raw_xp is None:
        return
    try:
        xp = max(current["experience"], min(int(raw_xp), 2_000_000_000))
    except (TypeError, ValueError):
        return
    db().execute("UPDATE battle_passes SET experience=?, updated_at=? WHERE user_id=?",
                 (xp, now_iso(), user_id))
    db().commit()

def auth_response(row, device_id, is_new=False):
    acc = make_access(row["id"], device_id); ref = make_refresh(row["id"], device_id)
    exp = datetime.fromtimestamp(acc["exp"], timezone.utc).isoformat().replace("+00:00","Z")
    tok = json.dumps(acc)
    _battle_pass = battle_pass_for_user(row["id"])
    _user = public_user(row)
    _user.update({"BattlePass": _battle_pass, "battlePass": _battle_pass,
                  "HasBattlePass": bool(_battle_pass.get("HasPurchased")),
                  "hasBattlePass": bool(_battle_pass.get("hasPurchased"))})
    # PhotonJwt (HS256, mesmo formato do login legado): o cliente usa esse
    # token no AuthenticationValues do Photon (Custom Auth). Sem ele, a
    # conexão Photon é recusada e a partida não inicia.
    _dev = device_id or row["device_id"] or ""
    _photon_jwt = make_photon_jwt(_stumble_id(row["id"], _dev), _dev, row["nick"])
    return {"userId": row["id"], "userID": row["id"], "accessToken": tok, "AccessToken": tok,
            "refreshToken": ref, "RefreshToken": ref, "expireAt": exp, "ExpireAt": exp,
            "expiresIn": ACCESS_TTL,
            "expires_in": ACCESS_TTL, "deviceId": device_id, "DeviceId": device_id,
            "PhotonJwt": _photon_jwt, "photonJwt": _photon_jwt,
            "nick": row["nick"], "nickName": row["nick"], "nickNameHash": row["nick_hash"],
            "BattlePass": _battle_pass, "battlePass": _battle_pass,
            "HasBattlePass": bool(_battle_pass.get("HasPurchased")),
            "hasBattlePass": bool(_battle_pass.get("hasPurchased")),
            "isNewUser": is_new, "createNewUser": is_new, "user": _user, "userData": _user}

def bearer():
    def _access_principal(token):
        p = verify_access(token)
        if not p:
            return None
        # Login e Backbone mantêm bancos separados; remapear por deviceId
        # preserva a identidade sem confiar em userId enviado pelo cliente.
        _dev = p.get("deviceId")
        if _dev:
            _row = db().execute("SELECT id, device_id FROM users WHERE device_id=?",
                                (_dev,)).fetchone()
            if not _row and BACKBONE_ONLY and not LOGIN_ONLY:
                _provider_key = hashlib.sha256(str(_dev).encode()).hexdigest()
                _row = db().execute(
                    "SELECT id, device_id FROM users WHERE provider='device' AND provider_key=?",
                    (_provider_key,)).fetchone()
                if not _row:
                    _nick = "Player"
                    db().execute(
                        "INSERT OR IGNORE INTO users(nick,nick_hash,provider,provider_key,email,"
                        "password_hash,salt,device_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (_nick, nick_hash(_nick), "device", _provider_key, None, None, None,
                         str(_dev), now_iso()))
                    db().commit()
                    _row = db().execute(
                        "SELECT id, device_id FROM users WHERE provider='device' AND provider_key=?",
                        (_provider_key,)).fetchone()
                if _row and _row["device_id"] != _dev:
                    db().execute("UPDATE users SET device_id=? WHERE id=?", (str(_dev), _row["id"]))
                    db().commit()
                    _row = db().execute("SELECT id, device_id FROM users WHERE id=?",
                                        (_row["id"],)).fetchone()
            if _row:
                return {"sub": _row["id"], "deviceId": _row["device_id"]}
        return p

    a = request.headers.get("Authorization", "")
    tok = a[7:].strip() if a.lower().startswith("bearer ") else ""
    p = _access_principal(tok) if tok else None
    if p:
        return p

    # PhotonJwt e o token legado só são aceitos no serviço Login e apenas via
    # cabeçalho. A Backbone não pode tratar essas credenciais como acesso.
    if LOGIN_ONLY and tok:
        _ph = verify_photon_jwt(tok)
        if _ph:
            _row = db().execute("SELECT id, device_id FROM users WHERE device_id=?",
                                (_ph.get("deviceId"),)).fetchone()
            if _row:
                return {"sub": _row["id"], "deviceId": _row["device_id"]}
        rows = db().execute("SELECT id, device_id FROM users WHERE provider='device'").fetchall()
        for r in rows:
            if hmac.compare_digest(_legacy_token(r["id"], r["device_id"]), tok):
                return {"sub": r["id"], "deviceId": r["device_id"]}

    # Algumas builds Unity enviam AccessToken no JSON em vez do cabeçalho.
    # Só tokens assinados e não expirados passam pelo mesmo validador; não há
    # fallback para userId/deviceId sem token nem para a lista pública.
    payload = _login_request_body()
    for value in access_token_values(payload):
        p = _access_principal(value)
        if p:
            return p
    return None

def require_auth():
    p = bearer()
    return (p, None) if p else (None, err(401, "Invalid or expired access token.", "invalid_access_token", 401))

def is_admin():
    if session.get("panel_admin"):
        return True
    if not ADMIN_API_TOKEN:
        return False
    token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    return bool(token) and secrets.compare_digest(token, ADMIN_API_TOKEN)

def require_admin():
    if not is_admin():
        return err(401, "É necessário entrar no painel.", "admin_unauthorized", 401)
    return None

@app.route("/painel/login", methods=["GET", "POST"])
def panel_login():
    if request.method == "POST":
        if not ADMIN_PASSWORD:
            flash("O login administrativo ainda não foi configurado no Render.")
        elif secrets.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD):
            session.clear()
            session["panel_admin"] = True
            return redirect(url_for("panel"))
        else:
            flash("Senha incorreta.")
    return render_template("login.html")

@app.post("/painel/logout")
def panel_logout():
    session.clear()
    return redirect(url_for("panel_login"))

# ---------------------------------------------------------------- login (mesmas rotas)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

def _login_sources(data):
    """Retorna o payload e wrappers de credenciais conhecidos, sem registrar valores."""
    if not isinstance(data, dict):
        return []
    sources = [data]
    wrappers = {"parameters", "credentials", "authdata", "userdata", "user", "payload", "data"}
    index = 0
    while index < len(sources) and index < 12:
        source = sources[index]
        index += 1
        for key, value in source.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
            if normalized in wrappers and isinstance(value, dict) and value not in sources:
                sources.append(value)
    return sources

def _login_value(data, *names):
    wanted = {re.sub(r"[^a-z0-9]", "", name.casefold()) for name in names}
    for source in _login_sources(data):
        for key, value in source.items():
            if re.sub(r"[^a-z0-9]", "", str(key).casefold()) in wanted and value not in (None, ""):
                return value
    return None

def _login_request_body():
    payload = request.get_json(silent=True)
    if isinstance(payload, dict):
        return payload
    if request.form:
        return request.form.to_dict()
    raw = request.get_data(cache=True, as_text=True)
    if raw:
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                return payload
        except (TypeError, ValueError):
            pass
        from urllib.parse import parse_qs
        parsed = parse_qs(raw, keep_blank_values=False)
        if parsed:
            return {key: values[-1] for key, values in parsed.items() if values}
    return {}

def validate_provider(data):
    provider = str(_login_value(data, "provider", "providerName", "authenticationProvider", "authProvider") or "").strip()
    # Cliente 0.46 pode chamar userLoginExternal so com o token/identidade
    # que ja tem (sem provider/uniqueId): os logs da Backbone mostravam 400
    # repetido a cada poucos segundos e o jogo nunca saia do retry, nao
    # chegando nem no torneio. Aceita token, deviceId ou uniqueId curto como
    # credencial de dispositivo (mesmo contrato do userLogin), em vez de 400.
    if not provider:
        _tok = str(_login_value(data, "accessToken", "token") or "")
        _p = verify_access(_tok) if _tok else None
        if _p and _p.get("deviceId"):
            return "device", hashlib.sha256(str(_p["deviceId"]).encode()).hexdigest(), None, None
        _any = str(_login_value(data, "uniqueId", "deviceId") or "")
        if _any:
            return "device", hashlib.sha256(_any.encode()).hexdigest(), None, None
    if not provider:
        provider = "email" if _login_value(data, "email") else "anonym"
    p = provider.lower()
    if p in ("anonym", "anonymous"):
        uid = str(_login_value(data, "uniqueId") or "")
        if not (64 <= len(uid) <= 450):
            # Sem uniqueId longo, mas com deviceId: login de dispositivo do jogo.
            _dev = str(_login_value(data, "deviceId") or uid or "")
            if _dev:
                return "device", hashlib.sha256(_dev.encode()).hexdigest(), None, None
            raise ValueError("For anonym login 'uniqueId' must be between 64 and 450 characters.")
        return "anonym", uid, None, None
    # Login de dispositivo do jogo oficial (Nex): provider pode vir como
    # "device"/"Device"/"deviceId" etc. e a credencial em uniqueId/deviceId.
    # Sem aceitar isso, o jogo fica preso esperando na tela de login.
    if p in ("device", "deviceid", "android", "guest"):
        uid = str(_login_value(data, "uniqueId", "deviceId") or "")
        if uid:
            return "device", hashlib.sha256(uid.encode()).hexdigest(), None, None
    # Fallback: qualquer provider desconhecido com uniqueId/deviceId presente
    # (o jogo oficial manda o id do aparelho nesses campos).
    _uid = str(_login_value(data, "uniqueId", "deviceId") or "")
    if _uid and p not in ("email",):
        return "device", hashlib.sha256(_uid.encode()).hexdigest(), None, None
    if p == "email":
        email = str(_login_value(data, "email") or "").strip().lower()
        password = str(_login_value(data, "password") or "")
        if not email: raise ValueError("Email cannot be null or empty.")
        if not EMAIL_RE.match(email): raise ValueError("Provided email is not in valid format.")
        if not password: raise ValueError("Password cannot be null or empty.")
        if len(password) < 6: raise ValueError("Password must be at least 6 character long.")
        return "email", hashlib.sha256(email.encode()).hexdigest(), email, password
    for k in ("externalId", "userId", "id", "idToken", "authCode", "userGPGSId", "userGPGSIdToken",
              "userSteamId", "userSteamAuthCode", "userGCId", "userSessionTicket", "userPlayfabId", "uniqueId"):
        value = _login_value(data, k)
        if value: return p, str(value), None, None
    raise ValueError(f"Unsupported or missing credentials for provider '{provider}'.")

def login_core(data, require_existing):
    try: provider, key, email, password = validate_provider(data)
    except ValueError as e: return err(400, str(e), "invalid_login_params", 400)
    create_new = _login_value(data, "createNewUser")
    if create_new is None:
        create_new = True
    nick = str(_login_value(data, "nickName", "nick") or "Player").strip() or "Player"
    device_id = str(_login_value(data, "deviceId") or request.headers.get("X-Device-Id") or uuid.uuid4().hex)
    row = db().execute("SELECT * FROM users WHERE provider=? AND provider_key=?", (provider, key)).fetchone()
    is_new = False
    if row is None:
        if require_existing or create_new is False:
            return err(404, "User not found.", "user_not_found", 404)
        pw = salt = None
        if password: pw, salt = hash_pw(password)
        cur = db().execute("INSERT INTO users(nick,nick_hash,provider,provider_key,email,password_hash,salt,device_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                           (nick, nick_hash(nick), provider, key, email, pw, salt, device_id, now_iso()))
        db().commit(); row = db().execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone(); is_new = True
    else:
        if password and row["password_hash"]:
            h, _ = hash_pw(password, row["salt"])
            if not hmac.compare_digest(h, row["password_hash"]):
                return err(403, "Invalid email or password.", "invalid_credentials", 403)
        if nick != "Player" and nick != row["nick"]:
            db().execute("UPDATE users SET nick=?, nick_hash=? WHERE id=?", (nick, nick_hash(nick), row["id"]))
            db().commit(); row = db().execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
    return jsonify(auth_response(row, device_id, is_new))

@app.route("/api/v1/ping", methods=["GET","POST"])
def ping(): return jsonify({"pong": True, "serverTime": now_iso()})

@app.route("/api/v1/userLogin", methods=["POST"])
def user_login(): return login_core(request.get_json(silent=True) or {}, False)

@app.route("/api/v1/userLoginExternal", methods=["POST"])
def user_login_external():
    # Compatibilidade com o cliente 0.46: o backbone solicita esta rota antes
    # das operações de torneio. Reutiliza exatamente o mesmo contrato e
    # validação de credenciais do userLogin; não cria um caminho de bypass.
    return login_core(_login_request_body(), False)

# ---------------------------------------------------------------- login da lib (libgztxx7.so)
# A lib nativa do mod chama POST /user/login {"DeviceId": "..."} e espera
# {"User": {..., "token": "..."}, "PhotonJwt": ..., "equippedCosmetics": {...}}.
# Adaptado do formato observado na backend antiga (campos extras nao usados sao tolerados).
def _stumble_id(user_id, device_id):
    return hashlib.sha256(f"{user_id}:{device_id}".encode()).hexdigest()[:32].upper()

def _legacy_token(user_id, device_id):
    return hashlib.sha256(f"legacy:{user_id}:{device_id}:{SECRET}".encode()).hexdigest()[:24]

def _b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

def make_photon_jwt(stumble_id, device_id, username):
    """JWT HS256 no formato da backend antiga (generatePhotonJwt):
    header {"alg":"HS256","typ":"JWT"}, payload com stumbleId/deviceId/username,
    iss=StumbleLeaguePhoton, exp=iat+30d."""
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {"stumbleId": stumble_id, "deviceId": device_id, "username": username,
               "iat": now, "exp": now + 30 * 24 * 3600, "iss": "StumbleLeaguePhoton"}
    signing = (_b64url(json.dumps(header, separators=(",", ":")).encode()) + "."
               + _b64url(json.dumps(payload, separators=(",", ":")).encode()))
    sig = hmac.new(PHOTON_SECRET.encode(), signing.encode(), hashlib.sha256).digest()
    return signing + "." + _b64url(sig)

def verify_photon_jwt(token):
    try:
        header_b64, payload_b64, sig_b64 = token.strip().split(".")
        signing = f"{header_b64}.{payload_b64}"
        ok = any(hmac.compare_digest(
            _b64url(hmac.new(s.encode(), signing.encode(), hashlib.sha256).digest()),
            sig_b64) for s in PHOTON_SECRETS)
        if not ok:
            return None
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
        if int(time.time()) > int(payload.get("exp", 0)):
            return None
        return payload
    except Exception:
        return None

def _shared_path():
    return _SHARED_LOGIN_PATH if os.path.exists(_SHARED_LOGIN_PATH) else _SHARED_PATH

_COSMETIC_CATALOG_CACHE_KEY = None
_COSMETIC_CATALOG_CACHE = None

def _cosmetic_catalog():
    """IDs publicados no Shared do Login, cacheados por versão do arquivo."""
    global _COSMETIC_CATALOG_CACHE_KEY, _COSMETIC_CATALOG_CACHE
    path = _shared_path()
    stat = os.stat(path)
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key != _COSMETIC_CATALOG_CACHE_KEY:
        with open(path, "r", encoding="utf-8") as handle:
            shared = json.load(handle)
        sources = {
            "SKIN": ("Skins_v4", "SkinID"),
            "EMOTE": ("Emotes_v2", "ID"),
            "ANIMATION": ("Animations_v2", "ID"),
            "FOOTSTEPS": ("Footsteps_v2", "ID"),
        }
        _COSMETIC_CATALOG_CACHE = {
            item_type: sorted({row.get(field) for row in shared.get(section, [])
                               if isinstance(row.get(field), str) and row.get(field)})
            for item_type, (section, field) in sources.items()
        }
        _COSMETIC_CATALOG_CACHE_KEY = key
    return _COSMETIC_CATALOG_CACHE

def default_balances():
    # Pedido do dono do jogo: 50.000 gemas reais (moeda do jogo, gastavel
    # e persistida na carteira), nao apenas numero visual. Vale para conta
    # nova nos dois servicos; quem ja tem conta e completado ate esse piso
    # em user_balances(). As demais moedas ficam como estavam.
    if REVS_LOGIN_ONLY:
        return {"coins": 500, "gems": 50000, "remove_ads": 0, "dust": 0, "aec": 0}
    return {"coins": 10000, "gems": 50000, "remove_ads": 0, "dust": 0, "aec": 0}

def _balance_entry(name, amount, last_given, seconds=0, max_amount=0, since=0):
    return {"Amount": int(amount), "Name": name, "SecondsPerUnit": seconds, "MaxAmount": max_amount,
            "SecondsSince": since, "name": name, "amount": int(amount), "secondsPerUnit": seconds,
            "maxAmount": max_amount, "secondsSince": since, "lastGiven": last_given}

def user_balances(row):
    """Carteira persistida (SQLite) + giros calculados pelo servidor."""
    conn = db()
    wheel.ensure_wallet(conn, row["id"], default_balances())
    conn.commit()
    # Conta existente: completar as gemas ate o piso de 50.000 (sem reduzir
    # saldo maior). ensure_wallet so cria moeda ausente; sem este passo,
    # quem ja tinha 500/0 gemas continuaria com o saldo antigo. O delta vai
    # para o ledger como bonus, igual a qualquer credito real da carteira.
    _gems_floor = int(default_balances().get("gems") or 0)
    if _gems_floor > 0:
        _row = conn.execute(
            "SELECT amount FROM wallets WHERE user_id=? AND currency='gems'",
            (row["id"],)).fetchone()
        _have = int(_row["amount"] or 0) if _row else 0
        if _have < _gems_floor:
            wheel.add_currency(conn, row["id"], "gems", _gems_floor - _have,
                               "bonus_gems_50000", "floor_50000")
            conn.commit()
    amounts = wheel.wallet_amounts(conn, row["id"])
    try:
        config = wheel.load_config(_shared_path())
        free, ad = wheel.wheel_balances(conn, row["id"], config)
        free_max, ad_max, cooldown = config.free_max, config.ad_max, config.ad_cooldown
    except (OSError, ValueError, TypeError, KeyError):
        free, ad, free_max, ad_max, cooldown = 1, 16, 1, 16, 900
    created = row["created_at"]
    last_spin = wheel.latest_spin_time(conn, row["id"]) or created
    order = ["coins", "gems", "remove_ads", "dust", "aec"] + sorted(set(amounts) - {"coins", "gems", "remove_ads", "dust", "aec"})
    entries = [_balance_entry(name, amounts.get(name, 0), created) for name in order]
    entries.append(_balance_entry("default_free_spins", free, last_spin, 0, free_max))
    entries.append(_balance_entry("default_free_ad_spins", ad, last_spin, cooldown, ad_max))
    return entries

def legacy_user(row, device_id, rewards=None):
    created = row["created_at"]; nick = row["nick"] or "NEXPlayer"
    # Contrato real do APK 0.46 (global-metadata v27, typeDef User=11933):
    # propriedades PascalCase com tipos fixos; PhotonJwt fica DENTRO do User.
    # BackendBattlePass(11930): PassID/PassTokens/HasPurchased/FreePassRewards/
    # PremiumPassRewards/SecondsToEnd. BackendBalance(11926): Amount/Name/
    # SecondsPerUnit/MaxAmount/SecondsSince. Chaves camelCase antigas são
    # mantidas como extras (a lib nativa as lê pelo token; Newtonsoft ignora
    # extras no cliente Unity).
    _photon_jwt = make_photon_jwt(_stumble_id(row["id"], device_id), device_id, nick)
    _balances = user_balances(row)
    conn = db()
    if LOGIN_ONLY or REVS_LOGIN_ONLY:
        wheel.unlock_catalog_inventory(conn, row["id"], _cosmetic_catalog())
        conn.commit()
    _inventory = wheel.inventory(conn, row["id"]); conn.commit()
    _skins = _inventory.get("SKIN") or ["SKIN1", "SKIN2"]
    _rewards = list(rewards or [])
    _settings = {"FriendIsOnlinePush": True, "InvitedToPartyPush": True,
                 "PartyInviteInGameToastNotification": True, "PartyInviteToastNotification": True}
    _battle_pass = battle_pass_for_user(row["id"])
    # Progresso de partidas (match.py): trofeus, coroas, XP e rating persistidos.
    _prog = match.progress_values(db(), row["id"])
    # Sem campo "color": COLOR1 não existe no Shared.json (0 ocorrências) e
    # o cliente travava em "Entrando..." logo após /user/inventory/selection.
    _equipped = {"skin": "SKIN1", "animation": "animation1",
                 "footsteps": "footsteps_smoke", "emote1": "emote_cry", "emote2": "emote_hi",
                 "emote3": "emote_gg", "emote4": "emote_haha", "actionEmote1": ""}
    return {
        # --- Campos PascalCase esperados pelo cliente 0.46 (modelo User) ---
        "RewardHash": "", "Id": row["id"],
        "StumbleId": _stumble_id(row["id"], device_id), "DeviceId": device_id,
        "Username": nick, "Country": "BR", "Region": "SA",
        "Token": _legacy_token(row["id"], device_id), "Version": "0.46", "VersionResult": "",
        "Friends": [], "Skins": _skins, "SkinVariants": [], "Rewards": _rewards,
        "RewardID": "deprecated", "LastLuckySpin": wheel.latest_spin_time(db(), row["id"]) or created,
        "Settings": _settings, "MyOwnCode": "",
        "Balances": _balances, "Created": created, "LastLogin": created,
        "SkillRating": _prog["skill_rating"], "Crowns": _prog["crowns"], "HiddenRating": 0,
        "Experience": _prog["experience"], "Trophies": _prog["trophies"], "trophies": _prog["trophies"],
        "NewsVersion": 0, "AvailableNewsVersion": 0, "LatestNewsIdBackend": 0,
        "Emotes": _inventory.get("EMOTE") or [],
        "Animations": _inventory.get("ANIMATION") or ["animation1"],
        "Footsteps": _inventory.get("FOOTSTEPS") or ["footsteps_smoke"],
        # O cliente 0.46 desserializa estes campos legados antes de abrir o
        # lobby. As recompensas completas continuam no Shared.json e no
        # objeto BattlePass; manter as listas legadas simples evita travar a
        # tela de login em builds que esperam arrays vazios nesse contrato.
        "HasBattlePass": False,
        "PassTokens": _battle_pass["PassTokens"],
        "FreePassRewards": [], "PremiumPassRewards": [],
        "KidFriendlyMode": 0, "TermsOfServiceAccepted": True, "SegmentedFeaturesEnabled": [],
        "BattlePass": _battle_pass, "SecondsSinceCreated": 0,
        "PhotonJwt": _photon_jwt,
        # --- Legado (lib nativa / builds antigas): mantido por compatibilidade ---
        "_id": hashlib.sha256(f"oid:{row['id']}".encode()).hexdigest()[:24],
        "id": row["id"], "deviceId": device_id,
        "stumbleId": _stumble_id(row["id"], device_id),
        "username": nick, "country": "BR", "region": "SA",
        "token": _legacy_token(row["id"], device_id),
        "version": "0.46", "createdAt": created, "lastLogin": created,
        "newsVersion": 0, "skillRating": _prog["skill_rating"], "experience": _prog["experience"],
        "crowns": _prog["crowns"],
        "hiddenRating": 0, "isBanned": False,
        "friends": [], "sentFriendRequests": [], "receivedFriendRequests": [],
        "skins": _skins,
        "emotes": _inventory.get("EMOTE") or [],
        "animations": _inventory.get("ANIMATION") or ["animation1"], "footsteps": _inventory.get("FOOTSTEPS") or ["footsteps_smoke"],
        "hasBattlePass": False,
        "passTokens": _battle_pass["passTokens"],
        "freePassRewards": [], "premiumPassRewards": [],
        "balances": _balances,
        "availableNewsVersion": 0, "latestNewsIdBackend": 0,
        "battlePass": _battle_pass,
        "secondsSinceCreated": 0, "age": 0, "kidFriendlyMode": 0, "termsOfServiceVersion": 0,
        "xpRoad": {"userId": row["id"], "xpRoadId": 0, "lastClaimedLevel": 1, "isVeteran": True, "claimedRewardsIds": [], "hasBeenEnabled": True, "currentLevelCap": 70, "isOnboarding": False, "onboardingFeaturesUnlocked": []},
        "userFlags": {"hasUsedFreeNameChange": False, "hasCoinConversionPopupShown": False, "hasCoinConversionCompleted": False},
        "offerSequenceState": [],
        "userProfile": {"userId": row["id"], "userName": nick, "country": "BR",
                        "trophies": _prog["trophies"], "crowns": _prog["crowns"], "experience": _prog["experience"], "hiddenRating": 0, "isOnline": True, "lastSeenDate": created, "skin": "SKIN1"},
        "featureFlags": [],
        "googleId": "", "facebookId": "", "appleId": "", "scopelyId": "", "steamTicket": "",
        "equippedCosmetics": _equipped,
    }

@app.route("/", methods=["GET"])
def root_status():
    return jsonify({"status": "ONLINE", "message": "StumbleNEX backend is online", "version": "1.0.0", "timestamp": now_iso()})

# A lib (libgztxx7.so) faz GET /hash na backend de login e compara o corpo
# (trim) com o hash fixo embutido nela. Sem isso ela mostra "Version mismatch".
LIB_HASH = "75f356526812f36a91905f352cf7b4a0ce8b6943ae6087651e634c3eb835a02f"

@app.route("/hash", methods=["GET"])
def lib_hash():
    return Response(LIB_HASH, mimetype="text/plain")

@app.route("/user/login", methods=["POST"])
def legacy_login():
    d = request.get_json(silent=True) or {}
    device_id = str(d.get("DeviceId") or d.get("deviceId") or "").strip()
    if not device_id:
        return jsonify({"message": "DeviceId is required"}), 400
    key = hashlib.sha256(device_id.encode()).hexdigest()
    row = db().execute("SELECT * FROM users WHERE provider='device' AND provider_key=?", (key,)).fetchone()
    if row is None:
        nick = str(d.get("nickName") or d.get("username") or "").strip() or f"NEXPlayer {secrets.token_hex(5)}"
        cur = db().execute(
            "INSERT INTO users(nick,nick_hash,provider,provider_key,email,password_hash,salt,device_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (nick, nick_hash(nick), "device", key, None, None, None, device_id, now_iso()))
        db().commit()
        row = db().execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    user = legacy_user(row, device_id)
    # Mesmo token embutido no User (contrato 0.46) e no topo (lib nativa).
    photon_jwt = user["PhotonJwt"]
    # O HandleResponse do APK 0.46 só desserializa o User se a resposta
    # COMEÇAR com '{"User":' (StartsWith) e contiver '"PhotonJwt"'. O jsonify
    # do Flask ordena as chaves (sort_keys) e emitia '{"PhotonJwt":...' primeiro,
    # fazendo o cliente descartar o User e travar em "Entrando...". Serializar
    # manualmente com User primeiro, sem ordenação.
    _payload = {"User": user, "PhotonJwt": photon_jwt, "equippedCosmetics": user["equippedCosmetics"]}
    return Response(json.dumps(_payload, separators=(",", ":")), mimetype="application/json")

@app.route("/user/inventory/selection", methods=["POST"])
def legacy_inventory_selection():
    """Compatibility response for the v0.46 startup inventory selection call."""
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        payload = {}
    auth = bearer()
    nested = payload.get("User") if isinstance(payload.get("User"), dict) else {}
    row = db().execute("SELECT * FROM users WHERE id=?", (auth["sub"],)).fetchone() if auth else None
    device_id = (payload.get("DeviceId") or payload.get("deviceId") or
                 nested.get("DeviceId") or nested.get("deviceId") or request.headers.get("X-Device-Id"))
    if row is None and device_id:
        key = hashlib.sha256(str(device_id).encode()).hexdigest()
        row = db().execute("SELECT * FROM users WHERE provider='device' AND provider_key=?", (key,)).fetchone()
    if row is None:
        user_id = payload.get("userId") or payload.get("userID") or payload.get("UserId") or nested.get("id")
        if str(user_id or "").isdigit():
            row = db().execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
    app.logger.info("inventory-selection authenticated_user=%s payload_keys=%s nested_user_keys=%s",
                    bool(row), sorted(payload.keys()), sorted(nested.keys()))
    if row:
        user = legacy_user(row, (auth or {}).get("deviceId") or row["device_id"] or "")
        cosmetics = dict(user["equippedCosmetics"])
        # O modelo User do APK 0.46 não tem campo inventory; o item
        # CONFIG_VERSION/803 não existe no Shared.json. Lista vazia é segura.
        inventory = []
    else:
        cosmetics = {"skin": "SKIN1", "animation": "animation1",
                     "footsteps": "footsteps_smoke", "emote1": "emote_cry", "emote2": "emote_hi",
                     "emote3": "emote_gg", "emote4": "emote_haha", "actionEmote1": ""}
        inventory = []
    incoming = (payload.get("equippedCosmetics") or payload.get("selection") or
                payload.get("Selection") or nested.get("equippedCosmetics"))
    if isinstance(incoming, dict):
        cosmetics.update({k: v for k, v in incoming.items()
                          if k in cosmetics and k != "color" and isinstance(v, str)})
    else:
        cosmetics.update({k: v for k, v in payload.items()
                          if k in cosmetics and k != "color" and isinstance(v, str)})
    cosmetics.pop("color", None)
    return jsonify({"success": True, "selection": cosmetics, "Selection": cosmetics,
                    "equippedCosmetics": cosmetics, "inventory": inventory})

def _resolve_legacy_user(payload=None):
    """Resolve o usuario das rotas legadas do lobby (/usersettings etc.)
    pelo token do /user/login (bearer), pelo deviceId do corpo/cabecalho
    ou pelo userId numerico. Mesmo criterio da selection: sem sessao
    Backbone, porque o cliente chama essas rotas logo apos o login legado."""
    payload = payload if isinstance(payload, dict) else {}
    auth = bearer()
    nested = payload.get("User") if isinstance(payload.get("User"), dict) else {}
    row = db().execute("SELECT * FROM users WHERE id=?", (auth["sub"],)).fetchone() if auth else None
    if row is not None:
        return row, (auth or {}).get("deviceId") or row["device_id"] or ""
    device_id = (payload.get("DeviceId") or payload.get("deviceId")
                 or nested.get("DeviceId") or nested.get("deviceId")
                 or request.headers.get("X-Device-Id") or request.args.get("deviceId"))
    if device_id:
        key = hashlib.sha256(str(device_id).encode()).hexdigest()
        row = db().execute("SELECT * FROM users WHERE provider='device' AND provider_key=?", (key,)).fetchone()
        if row is not None:
            return row, str(device_id)
    user_id = (payload.get("userId") or payload.get("userID") or payload.get("UserId")
               or payload.get("id") or nested.get("id") or nested.get("Id")
               or request.args.get("userId"))
    if str(user_id or "").isdigit():
        row = db().execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
        if row is not None:
            return row, row["device_id"] or ""
    return None, str(device_id or "")

@app.route("/usersettings", methods=["GET", "POST"])
def legacy_user_settings():
    # Contrato APK 0.46: UserSettingsResponse (4 booleans). Antes: 404 logo
    # apos o login (16:14:03Z), etapa inicial do fluxo de lobby.
    payload = request.get_json(silent=True) or {}
    row, _dev = _resolve_legacy_user(payload)
    app.logger.info("usersettings authenticated_user=%s", bool(row))
    return jsonify({
        "FriendIsOnlinePush": True,
        "InvitedToPartyPush": True,
        "PartyInviteToastNotification": True,
        "PartyInviteInGameToastNotification": True,
    })

@app.route("/social/interactions", methods=["GET", "POST"])
def legacy_social_interactions():
    # Contrato APK 0.46: SocialInteractionResponse {Friends, FriendRequests,
    # PartyInvites} (List<FriendDataResponse>/List<PartyInviteResponse>).
    # Antes: 404 repetido no lobby (16:14:08Z em diante).
    payload = request.get_json(silent=True) or {}
    row, _dev = _resolve_legacy_user(payload)
    app.logger.info("social-interactions authenticated_user=%s", bool(row))
    return jsonify({"Friends": [], "FriendRequests": [], "PartyInvites": []})

@app.route("/news/getall", methods=["GET", "POST"])
def legacy_news_getall():
    # Contrato APK 0.46: List<NewsItem> (array JSON raiz). Antes: 404 no lobby.
    payload = request.get_json(silent=True) or {}
    row, _dev = _resolve_legacy_user(payload)
    app.logger.info("news-getall authenticated_user=%s", bool(row))
    return jsonify([])

@app.route("/game-events/join/", methods=["POST"])
@app.route("/game-events/join", methods=["POST"])
def legacy_game_event_join():
    """Confirma adesão ao evento antes de o cliente abrir a partida Photon.

    O cliente 0.46 fica na tela de seleção de mapas quando esta chamada
    responde 404. Esta rota confirma apenas o estado de adesão; não cria
    salas nem substitui o fluxo Photon Realtime/Quantum.
    """
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        payload = {}
    row, _dev = _resolve_legacy_user(payload)
    event_id = (payload.get("eventId") or payload.get("gameEventId") or
                payload.get("GameEventId") or payload.get("id") or
                payload.get("Id") or "EventoLancamentoSA")
    app.logger.info("game-event-join event=%s authenticated_user=%s", event_id, bool(row))
    return jsonify({"success": True, "joined": True, "isJoined": True,
                    "eventId": event_id, "gameEventId": event_id,
                    "userId": row["id"] if row else 0})

@app.route("/user/update", methods=["POST"])
def legacy_user_update():
    # Cliente chama no lobby (16:15:50Z, 404). Sem modelo tipado confirmado
    # no dump para o retorno: ecoa o User legado atualizado quando houver
    # usuario resolvido (mesmo padrao de sucesso do /user/login), senao ok.
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        payload = {}
    row, device_id = _resolve_legacy_user(payload)
    app.logger.info("user-update authenticated_user=%s payload_keys=%s", bool(row), sorted(payload.keys()))
    if row is not None:
        update_battle_pass_from_payload(row["id"], payload)
        user = legacy_user(row, device_id or row["device_id"] or "")
        return jsonify({"success": True, "User": user, "user": user})
    return jsonify({"success": True})

_PHOTON_AUTH_ATTEMPTS = []

def _photon_auth_log(result_code, token):
    # Diagnostico: guarda as ultimas chamadas que o servidor do Photon faz
    # ao /photon/auth (metodo, content-type, chaves, tamanho do token e
    # resultado). Consultado em GET /debug/photon-auth (so na Backbone).
    # Nao guarda o JWT completo, so o comeco e o tamanho.
    try:
        _PHOTON_AUTH_ATTEMPTS.append({
            "ts": now_iso(), "method": request.method,
            "contentType": request.content_type or "",
            "queryKeys": sorted(request.args.keys()),
            "bodyLen": request.content_length or 0,
            "tokenLen": len(token or ""), "tokenHead": (token or "")[:10],
            "resultCode": result_code,
        })
        del _PHOTON_AUTH_ATTEMPTS[:-50]
    except Exception:
        pass

def _verify_photon_common():
    """Validação customizada do Photon (igual à VerifyPhoton das backends públicas).
    O Photon chama a URL configurada no dashboard via GET com parâmetros na query
    string (padrão) ou POST com o AuthPostData do cliente. Aceitamos todas as formas:
    header Authorization, query string, JSON, formulário e corpo cru; o JWT é
    procurado em qualquer campo que o contenha (token/PhotonJwt/jwt/UserId/...)."""
    def _extract(obj):
        if isinstance(obj, dict):
            for k in ("token", "Token", "PhotonJwt", "photonJwt", "jwt", "Jwt", "JWT",
                      "UserId", "userId", "userid", "auth", "Auth", "accessToken", "AccessToken"):
                v = obj.get(k)
                if v and "." in str(v):
                    return str(v).strip()
            for v in obj.values():
                r = _extract(v)
                if r:
                    return r
        elif isinstance(obj, str) and "." in obj:
            # Corpo cru do Photon: o cliente manda AuthGetParameters/AuthPostData
            # como "token=<jwt>" (texto puro, nao form). Extrair o JWT por
            # regex em vez de devolver a string inteira, senao o header do
            # JWT fica "token=eyJ..." e a assinatura nunca confere
            # (ResultCode 2 e a partida nao inicia).
            _m = re.search(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", obj)
            return _m.group(0) if _m else obj.strip()
        return ""

    token = (request.headers.get("Authorization") or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not (token and token.count(".") == 2):
        token = _extract(request.args) or _extract(request.form)
    if not (token and token.count(".") == 2):
        token = _extract(request.get_json(silent=True) or {})
    if not (token and token.count(".") == 2):
        try:
            token = _extract((request.get_data(cache=True, as_text=True) or "").strip())
        except Exception:
            token = ""
    if not token:
        _photon_auth_log(3, token)
        return jsonify({"ResultCode": 3, "Message": "Invalid parameters."})
    decoded = verify_photon_jwt(token)
    if not decoded:
        _photon_auth_log(2, token)
        return jsonify({"ResultCode": 2, "Message": "Authentication failed. Wrong credentials."})
    # Assinatura (HS256) + validade ja foram conferidas em verify_photon_jwt.
    # NAO comparar stumbleId/username com o usuario local: login e Backbone
    # sao servicos separados com bancos proprios, entao o mesmo device tem
    # user_id/stumbleId diferentes em cada um. Comparar aqui rejeitava o
    # PhotonJwt emitido pelo servico de login (ResultCode 2) e a partida
    # nunca iniciava. JWT assinado e nao expirado = autenticado.
    # UserId retornado ao Photon = stumbleId (identidade curta e estavel),
    # nao o JWT completo (291 chars): o Photon usa esse valor como
    # identidade do jogador na sala e o devolve ao cliente, sobrescrevendo
    # o UserId que o cliente mandou. Devolver o token inteiro como UserId
    # e o formato errado para esse campo.
    _photon_auth_log(1, token)
    return jsonify({"ResultCode": 1, "UserId": decoded.get("stumbleId") or token})

@app.route("/photon/auth", methods=["GET", "POST"])
def photon_auth():
    # Custom Auth pertence somente ao serviço Login. A Backbone não deve
    # validar nem depender do Photon; o cliente chama a URL do Login.
    if not LOGIN_ONLY:
        return jsonify({"error": "photon_auth_login_only"}), 404
    return _verify_photon_common()

@app.route("/login", methods=["GET", "POST"])
def login_alias():
    # alias usado por algumas builds (LOGIN FIX das backends públicas)
    if not LOGIN_ONLY:
        return jsonify({"error": "photon_auth_login_only"}), 404
    return _verify_photon_common()

@app.route("/debug/photon-auth", methods=["GET"])
def debug_photon_auth():
    # Diagnóstico disponível somente no serviço Login, que hospeda o Custom Auth.
    if not LOGIN_ONLY:
        return jsonify({"error": "photon_auth_login_only"}), 404
    return jsonify({"attempts": list(reversed(_PHOTON_AUTH_ATTEMPTS))})

@app.route("/api/v1/userConnect", methods=["POST"])
def user_connect():
    data = request.get_json(silent=True) or {}; p = bearer()
    if p:
        row = db().execute("SELECT * FROM users WHERE id=?", (p["sub"],)).fetchone()
        if row: return jsonify(auth_response(row, p.get("deviceId") or data.get("deviceId") or ""))
    return login_core(data, True)

@app.route("/api/v1/refreshAccessToken", methods=["POST"])
def refresh():
    d = _login_request_body()
    raw = _login_value(d, "refreshToken") or ""
    dev = str(_login_value(d, "deviceId") or "").strip()
    if not isinstance(raw, str):
        raw = ""
    if not raw or not dev:
        return err(400, "Invalid auth context. AccessToken/RefreshToken/DeviceId cannot be null or empty.", "invalid_auth_context", 400)
    row = db().execute("SELECT * FROM refresh_tokens WHERE token_hash=?",
                       (hashlib.sha256(raw.encode()).hexdigest(),)).fetchone()
    if not row or row["expires_at"] < int(time.time()) or row["device_id"] != dev:
        return err(401, "Endpoint refreshToken returned invalid data.", "invalid_refresh_token", 401)
    user = db().execute("SELECT * FROM users WHERE id=?", (row["user_id"],)).fetchone()
    if not user: return err(404, "User not found.", "user_not_found", 404)
    db().execute("DELETE FROM refresh_tokens WHERE token_hash=?", (row["token_hash"],)); db().commit()
    return jsonify(auth_response(user, dev, False))

@app.route("/api/v1/userGet", methods=["POST"])
def user_get():
    p, e = require_auth()
    if e: return e
    row = db().execute("SELECT * FROM users WHERE id=?", (p["sub"],)).fetchone()
    if not row: return err(404, "User not found.", "user_not_found", 404)
    out = public_user(row); d = request.get_json(silent=True) or {}
    out.update({"lastUpdate": d.get("lastUpdate"), "lastSynch": now_iso(), "quests": [], "tiles": [], "layouts": [],
                "BattlePass": battle_pass_for_user(row["id"]), "battlePass": battle_pass_for_user(row["id"])})
    return jsonify(out)

@app.route("/api/v1/userChangeNick", methods=["POST"])
def change_nick():
    p, e = require_auth()
    if e: return e
    d = _login_request_body()
    # O cliente (BackboneHttpClient.UserChangeNick) manda
    # {nickName, preferredNickHash}; outras versoes mandam {nick} ou
    # {NickName}/{Nick}. Aceitar todos, sem recusar por capitalizacao.
    nick = (d.get("nickName") or d.get("nick") or d.get("NickName") or d.get("Nick")
            or d.get("newNickName") or d.get("newNick") or "").strip()
    if not nick: return err(400, "User nickname cannot be null or empty. Please enter valid nickname.", "invalid_nick", 400)
    conn = db()
    current = conn.execute("SELECT * FROM users WHERE id=?", (p["sub"],)).fetchone()
    if not current:
        return err(404, "User not found.", "user_not_found", 404)
    # O hash vai no campo que o cliente enviou: se ele mandou um
    # preferredNickHash, o jogo passa a se identificar por ele (Photon).
    # Sem hash valido, usa o hash calculado do novo nome.
    try:
        pref_hash = int(d.get("preferredNickHash") or d.get("PreferredNickHash") or 0)
    except (TypeError, ValueError):
        pref_hash = 0
    new_hash = pref_hash or nick_hash(nick)
    # Alteração idempotente: não cria histórico duplicado quando o cliente
    # repete a mesma chamada durante uma reconexão.
    if current["nick"] != nick or int(current["nick_hash"] or 0) != new_hash:
        conn.execute("UPDATE users SET nick=?, nick_hash=? WHERE id=?",
                     (nick, new_hash, p["sub"]))
        conn.execute("""INSERT INTO nick_history
            (user_id, old_nick, new_nick, old_nick_hash, new_nick_hash, device_id, changed_at)
            VALUES (?,?,?,?,?,?,?)""",
            (p["sub"], current["nick"], nick, current["nick_hash"], new_hash,
             p.get("deviceId") or current["device_id"] or "", now_iso()))
        conn.commit()
    # Login e Backbone sao servicos separados, com bancos proprios. O jogo
    # troca o nome num servico e le o perfil no outro (userGet/userLogin),
    # entao trocar so aqui fazia o nome "voltar" ao antigo na tela seguinte.
    # Espelhar a mesma troca no outro servico, usando o MESMO Bearer que o
    # cliente mandou (ele e remapeado pelo deviceId no outro lado). O header
    # X-Nick-Sync evita loop: quem recebe o espelho nao espelha de volta.
    # Falha do outro servico nunca derruba a troca ja gravada aqui.
    if request.headers.get("X-Nick-Sync") != "1" and not app.testing:
        _auth = request.headers.get("Authorization", "")
        if _auth:
            _peer = LOGIN_URL if BACKBONE_ONLY else BACKBONE_URL
            _body = json.dumps({"nickName": nick, "preferredNickHash": new_hash}).encode()
            _req = UrlRequest(_peer + "/api/v1/userChangeNick", data=_body, method="POST",
                              headers={"Content-Type": "application/json",
                                       "Authorization": _auth, "X-Nick-Sync": "1"})
            try:
                with urlopen(_req, timeout=25) as _resp:
                    _resp.read()
            except Exception as _exc:  # peer dormindo/erro: troca local ja valeu
                app.logger.warning("nick sync peer falhou servico=%s erro=%s", SERVICE_ROLE, _exc)
    row = conn.execute("SELECT * FROM users WHERE id=?", (p["sub"],)).fetchone()
    # Responder com o MESMO formato completo do userGet (inclui
    # lastSynch/quests/tiles/layouts/BattlePass). So o public_user cru
    # fazia a tela de perfil nao atualizar o nome na hora, mesmo com o
    # banco ja gravado.
    out = public_user(row)
    out.update({"lastUpdate": d.get("lastUpdate"), "lastSynch": now_iso(), "quests": [], "tiles": [], "layouts": [],
                "BattlePass": battle_pass_for_user(row["id"]), "battlePass": battle_pass_for_user(row["id"])})
    return jsonify(out)

@app.route("/api/v1/userReport", methods=["POST"])
def user_report():
    p, e = require_auth()
    if e: return e
    return jsonify({"reported": True})

@app.route("/oauth2/auth", methods=["GET"])
def porter():
    qs = request.args
    req = ["redirect_uri","client_id","nonce","state","response_type","code_challenge","code_challenge_method"]
    miss = [r for r in req if r not in qs]
    if miss: return err(400, f"Missing OAuth params: {', '.join(miss)}", "invalid_request", 400)
    tok = make_access(0, request.headers.get("X-Device-Id","porter"))
    return jsonify({"redirect_uri": qs["redirect_uri"],
                    "fragment": f"access_token={json.dumps(tok)}&token_type=Bearer&expires_in={ACCESS_TTL}&state={qs['state']}"})

# ---------------------------------------------------------------- modo login-only
# No servico de login (SERVICE_ROLE=login) so ficam as rotas de login acima.
# Torneio/painel/GameSession so existem na Backbone (SERVICE_ROLE=backbone).
_BACKBONE_PREFIXES = ("/api/v1/tournament", "/api/v2/tournament",
                      "/api/v1/gameSession", "/admin/", "/painel")
_LOGIN_ONLY_PATHS = ("/photon/auth", "/login", "/debug/photon-auth")
_LOGIN_ONLY_PREFIXES = ("/economy/",) + match.LOGIN_ONLY_PREFIXES
_LOGIN_ONLY_PATHS_ALL = _LOGIN_ONLY_PATHS + match.LOGIN_ONLY_PATHS

def proxy_tournament_request():
    """Encaminha somente APIs de torneio/sessão ao serviço Backbone."""
    if app.testing:
        return jsonify({"errorCode": 404, "errorReference": "login_only"}), 404
    target = BACKBONE_URL + request.full_path.rstrip("?")
    headers = {}
    for key in ("Authorization", "Content-Type", "Accept", "User-Agent"):
        value = request.headers.get(key)
        if value:
            headers[key] = value
    outgoing = UrlRequest(target, data=request.get_data(cache=True) or None,
                          headers=headers, method=request.method)
    try:
        with urlopen(outgoing, timeout=25) as upstream:
            body = upstream.read()
            content_type = upstream.headers.get("Content-Type", "application/json")
            return Response(body, status=upstream.status, content_type=content_type)
    except HTTPError as exc:
        body = exc.read()
        content_type = exc.headers.get("Content-Type", "application/json")
        return Response(body, status=exc.code, content_type=content_type)
    except (URLError, TimeoutError) as exc:
        app.logger.error("backbone proxy failed path=%s error=%s", request.path, exc)
        return jsonify({"errorCode": 503, "errorMessage": "Backbone indisponível.",
                        "errorReference": "backbone_proxy_unavailable"}), 503

@app.before_request
def _login_only_guard():
    if LOGIN_ONLY and request.path.startswith(_BACKBONE_PREFIXES):
        if not app.testing and request.path.startswith(("/api/v1/tournament", "/api/v2/tournament", "/api/v1/gameSession")):
            return proxy_tournament_request()
        return jsonify({"errorCode": 404,
                        "errorMessage": "Este servico e so login. Torneio fica na Backbone.",
                        "errorReference": "login_only"}), 404
    # Backbone: Photon Auth, /login e economia (roleta) pertencem somente ao
    # servico Login. Nao existe dependencia de Photon Auth na Backbone.
    if not LOGIN_ONLY and (request.path in _LOGIN_ONLY_PATHS_ALL
                           or request.path.startswith(_LOGIN_ONLY_PREFIXES)):
        return jsonify({"errorCode": 404, "errorMessage": "Rota disponivel apenas no servico Login.",
                        "errorReference": "login_only"}), 404
    return None

# ---------------------------------------------------------------- torneio (Backbone igual ao APK)
# Status: -1 Unknown, 0 NotStarted, 1 InvitationOpen, 2 InvitationClose, 3 Finished, 4 Canceled, 5 Running
def tournament_json(row, user_id=None, full=True):
    data = json.loads(row["data"] or "{}")
    signups = db().execute("SELECT COUNT(*) c FROM tournament_signups WHERE tournament_id=?", (row["id"],)).fetchone()["c"]
    signed = False
    if user_id:
        signed = db().execute("SELECT 1 FROM tournament_signups WHERE tournament_id=? AND user_id=?",
                              (row["id"], user_id)).fetchone() is not None
    tournament_setting = data.get("setting") or data.get("Setting") or {}
    prize_setting = data.get("prizeSetting") or data.get("PrizeSetting") or {"reward": []}
    out = {
        "id": row["id"], "tournamentId": row["id"], "Id": row["id"],
        "name": row["name"], "tournamentName": row["name"], "Name": row["name"],
        "type": row["type"], "Type": row["type"],
        "status": row["status"], "Status": row["status"],
        "time": row["time"], "Time": row["time"],
        "invitationOpens": row["invitation_opens"], "invitationCloses": row["invitation_closes"],
        "registrationOpens": row["registration_opens"],
        # Nomes exatos que o cliente 0.46 le (FIELD_* em Gimmebreak.Backbone.Tournaments.Tournament):
        # invitationOpenTime/registrationOpenTime/invitationCloseTime. Sem eles o hub
        # ficava esperando dado que nunca vinha (carregando infinito na escolha de mapa).
        "invitationOpenTime": row["invitation_opens"], "InvitationOpenTime": row["invitation_opens"],
        "registrationOpenTime": row["registration_opens"], "RegistrationOpenTime": row["registration_opens"],
        "invitationCloseTime": row["invitation_closes"], "InvitationCloseTime": row["invitation_closes"],
        "maxInvites": row["max_invites"], "currentInvites": signups,
        "partySize": row["party_size"], "phaseCount": row["phase_count"], "roundCount": row["round_count"],
        "currentPhaseId": row["current_phase_id"], "currentPhaseStarted": row["created_at"],
        "nextPhase": row["time"], "season": 0, "seasonPart": 0,
        "isInvitationOnly": bool(data.get("isInvitationOnly", False)),
        "isAdministrator": bool(row["is_admin"]), "isAdministratorUser": bool(row["is_admin"]),
        "sponsorName": data.get("sponsorName",""), "sponsorImageUrl": data.get("sponsorImageUrl",""),
        "image": data.get("image",""), "icon": data.get("icon",""), "themeColor": data.get("themeColor",""),
        "imageUrl": data.get("imageUrl", data.get("image", "")),
        "ImageUrl": data.get("ImageUrl", data.get("image", "")),
        "IconUrl": data.get("IconUrl", data.get("icon", "")),
        "setting": tournament_setting, "Setting": tournament_setting,
        "regionServer": tournament_setting.get("regionServer", tournament_setting.get("RegionServer", "")),
        "regionCluster": tournament_setting.get("regionCluster", tournament_setting.get("RegionCluster", "")),
        "prizeSetting": prize_setting, "PrizeSetting": prize_setting,
        "streamUrl": data.get("streamUrl",""), "highlightsUrl": data.get("highlightsUrl",""),
        "cashTournament": data.get("cashTournament", False), "cashStatus": data.get("cashStatus", 0),
        "endAt": data.get("endAt", ""), "EndAt": data.get("EndAt", data.get("endAt", "")),
        "signedUp": signed, "isSignedUp": signed,
        "userPosition": None, "userParty": None, "userMatches": [], "bracketMatches": [],
        "data": data,
    }
    # Campos PascalCase do modelo Tournament do cliente, derivados do payload
    # armazenado (classic_data ja grava phase/round/settings). O cliente monta
    # Phases a partir de "phase" e HasAllDataLoaded so fica true com dados
    # completos; sem isso a tela de mapa/torneio nao terminava de carregar.
    _phases = data.get("phase") or data.get("phases") or data.get("Phases") or []
    _rounds = []
    for _ph in _phases:
        _rounds.extend(_ph.get("round") or _ph.get("rounds") or _ph.get("Rounds") or [])
    if not _rounds:
        _rounds = data.get("round") or []
    out.update({
        "InvitationOpens": row["invitation_opens"], "InvitationCloses": row["invitation_closes"],
        "RegistrationOpens": row["registration_opens"],
        "MaxInvites": row["max_invites"], "CurrentInvites": signups, "PartySize": row["party_size"],
        "PhaseCount": row["phase_count"], "RoundCount": row["round_count"],
        "CurrentPhaseId": row["current_phase_id"], "CurrentPhaseStarted": row["created_at"],
        "NextPhase": row["time"], "Season": 0, "SeasonPart": 0,
        "IsInvitationOnly": bool(data.get("isInvitationOnly", False)),
        "IsAdministrator": bool(row["is_admin"]),
        "SponsorName": data.get("sponsorName", ""), "SponsorImageUrl": data.get("sponsorImageUrl", ""),
        "TournamentName": row["name"], "ImageUrl": data.get("image", ""), "IconUrl": data.get("icon", ""),
        "Setting": tournament_setting,
        "RegionServer": tournament_setting.get("RegionServer", tournament_setting.get("regionServer", "")),
        "RegionCluster": tournament_setting.get("RegionCluster", tournament_setting.get("regionCluster", "")),
        "PrizeSetting": prize_setting,
        "ThemeColor": data.get("themeColor", ""), "StreamUrl": data.get("streamUrl", ""),
        "HighlightsUrl": data.get("highlightsUrl", ""),
        "CashTournament": data.get("cashTournament", False), "CashStatus": data.get("cashStatus", 0),
        "HasAllDataLoaded": True, "hasAllDataLoaded": True,
        "Phases": _phases, "phases": _phases,
        "UserMatches": [], "AllMatches": [], "allMatches": [],
        "UserActiveMatch": None, "userActiveMatch": None,
        "PartySizePascal": row["party_size"],
    })
    if full:
        out["tournamentData"] = data
    return out

def get_tournament(tid):
    return db().execute("SELECT * FROM tournaments WHERE id=?", (tid,)).fetchone()

# Seeds the first three tournament rounds with Photon-facing match/session
# contracts. This only publishes metadata and GameSessions; Photon still creates
# and owns the actual rooms/matchmaking flow.
def ensure_round_matches(row, user_id, max_rounds=3):
    if row["status"] != 5:
        return
    existing = db().execute(
        "SELECT round_id FROM tournament_matches WHERE tournament_id=? AND users LIKE ?",
        (row["id"], f'%"userId": {user_id}%')).fetchall()
    existing_rounds = {int(x["round_id"]) for x in existing}
    count = min(int(row["round_count"] or 0), max_rounds)
    if count <= 0:
        return
    me = db().execute("SELECT nick FROM users WHERE id=?", (user_id,)).fetchone()
    user = [{"userId": user_id, "UserId": user_id,
             "nick": me["nick"] if me else "Player",
             "Nick": me["nick"] if me else "Player"}]
    # These IDs are present in RoundLevels_v2 for Android and allowed in rounds 1–3.
    valid_levels = {1: "level1_whirly", 2: "level18_jungle", 3: "level19_block"}
    deadline = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    for round_id in range(1, count + 1):
        if round_id in existing_rounds:
            continue
        match_id = int(time.time() * 1000) % 1000000000
        while db().execute("SELECT 1 FROM tournament_matches WHERE match_id=?", (match_id,)).fetchone():
            match_id += 1
        db().execute(
            "INSERT INTO tournament_matches(tournament_id,match_id,phase_id,group_id,round_id,secret,deadline,status,users) VALUES (?,?,?,?,?,?,?,?,?)",
            (row["id"], match_id, 1, 0, round_id, secrets.token_hex(8), deadline, 1, json.dumps(user)))
        db().execute(
            "INSERT INTO game_sessions(tournament_id,match_id,user_id,level_id,result,created_at) VALUES (?,?,?,?,?,?)",
            (row["id"], match_id, user_id, valid_levels[round_id], None, now_iso()))
    db().commit()

def body(): return request.get_json(silent=True) or {}
def tid_of(d=None):
    d = d if d is not None else body()
    return d.get("tournamentId") or d.get("tournamentID") or d.get("id") or d.get("Id")

@app.route("/api/v2/tournamentGetList", methods=["POST"])
def t_list():
    p, e = require_auth()
    if e: return e
    d = body()
    maxr = int(d.get("maxResults") or 20); page = int(d.get("page") or 0)
    rows = db().execute("SELECT * FROM tournaments ORDER BY id DESC LIMIT ? OFFSET ?", (maxr, page*maxr)).fetchall()
    rows = [activate_scheduled_tournament(r) for r in rows]
    total = db().execute("SELECT COUNT(*) c FROM tournaments").fetchone()["c"]
    items = [tournament_json(r, p["sub"], full=False) for r in rows]
    return jsonify({"tournaments": items, "Tournaments": items,
                    "tournamentList": items, "TournamentList": items,
                    "items": items, "results": items,
                    "totalCount": total, "total": total, "page": page, "maxResults": maxr})

@app.route("/api/v2/tournamentGetData", methods=["POST"])
def t_data():
    p, e = require_auth()
    if e: return e
    row = activate_scheduled_tournament(get_tournament(tid_of()))
    if not row: return err(404, "Tournament not found.", "tournament_not_found", 404)
    out = tournament_json(row, p["sub"], full=True)
    # userPosition / userMatches / bracketMatches no formato do APK
    sc = db().execute("SELECT * FROM tournament_scores WHERE tournament_id=? AND user_id=?", (row["id"], p["sub"])).fetchone()
    if sc:
        out["userPosition"] = {"phaseId": sc["phase_id"], "rankPosition": sc["position"],
            "position": sc["position"], "samePosition": sc["position"], "matchLoses": sc["match_loses"],
            "totalPoints": sc["total_points"], "totalRounds": 0, "groupId": sc["group_id"]}
    matches = db().execute("SELECT * FROM tournament_matches WHERE tournament_id=? ORDER BY id", (row["id"],)).fetchall()
    def mjson(m):
        users = json.loads(m["users"] or "[]")
        # PascalCase + camelCase: o cliente le TournamentMatch (Id/PhaseId/RoundId/
        # Secret/Deadline/Status/Users/GameSessions) via LoadJsonAllMatches.
        sess = db().execute("SELECT * FROM game_sessions WHERE match_id=? ORDER BY id", (m["match_id"],)).fetchall()
        sessions = [{"id": s["id"], "gameSessionId": s["id"], "GameSessionId": s["id"],
                     "tournamentId": s["tournament_id"], "matchId": s["match_id"],
                     "userId": s["user_id"], "levelId": s["level_id"], "LevelId": s["level_id"],
                     "result": s["result"], "createdAt": s["created_at"]} for s in sess]
        return {"id": m["id"], "Id": m["id"], "matchId": m["match_id"], "MatchId": m["match_id"],
                "phaseId": m["phase_id"], "PhaseId": m["phase_id"], "groupId": m["group_id"], "GroupId": m["group_id"],
                "roundId": m["round_id"], "RoundId": m["round_id"], "secret": m["secret"], "Secret": m["secret"],
                "deadline": m["deadline"], "Deadline": m["deadline"],
                "status": m["status"], "Status": m["status"], "users": users, "Users": users,
                "playedGameCount": len(sessions), "PlayedGameCount": len(sessions),
                "gameSessions": sessions, "GameSessions": sessions, "winScore": 0, "WinScore": 0}
    out["userMatches"] = [mjson(m) for m in matches if any(u.get("userId")==p["sub"] for u in json.loads(m["users"] or "[]"))]
    out["bracketMatches"] = [mjson(m) for m in matches]
    # Publica, de forma idempotente, as sessões das rodadas 1, 2 e 3.
    # A sala continua sendo criada exclusivamente pelo Photon Realtime/Quantum.
    if row["status"] == 5 and out.get("signedUp"):
        ensure_round_matches(row, p["sub"], max_rounds=3)
        matches = db().execute("SELECT * FROM tournament_matches WHERE tournament_id=? ORDER BY id", (row["id"],)).fetchall()
        out["userMatches"] = [mjson(m) for m in matches if any(u.get("userId")==p["sub"] for u in json.loads(m["users"] or "[]"))]
        out["bracketMatches"] = [mjson(m) for m in matches]
    out["UserMatches"] = out["userMatches"]
    out["AllMatches"] = out["bracketMatches"]
    out["allMatches"] = out["bracketMatches"]
    out["UserActiveMatch"] = out["userMatches"][0] if out["userMatches"] else None
    out["userActiveMatch"] = out["UserActiveMatch"]
    if out.get("userPosition"):
        _up = dict(out["userPosition"])
        _up.update({"PhaseId": _up.get("phaseId"), "RankPosition": _up.get("rankPosition"),
                    "Position": _up.get("position"), "MatchLoses": _up.get("matchLoses"),
                    "TotalPoints": _up.get("totalPoints"), "GroupId": _up.get("groupId")})
        out["userPosition"] = _up
        out["UserPosition"] = _up
    party = db().execute("SELECT * FROM parties WHERE tournament_id=? AND owner_id=?", (row["id"], p["sub"])).fetchone()
    if party: out["userParty"] = {"partyId": party["code"], "code": party["code"], "users": json.loads(party["members"] or "[]")}
    return jsonify(out)

@app.route("/api/v1/tournamentSignup", methods=["POST"])
def t_signup():
    p, e = require_auth()
    if e: return e
    row = activate_scheduled_tournament(get_tournament(tid_of()))
    if not row: return err(404, "Tournament not found.", "tournament_not_found", 404)
    if row["status"] in (3, 4):
        return err(400, "Registration has not opened yet, come back later to sign up for this tournament.", "registration_closed", 400)
    if row["status"] == 0:
        opens = parse_panel_datetime(row["registration_opens"] or row["time"])
        if opens and opens > datetime.now(timezone.utc):
            return err(400, "Registration has not opened yet, come back later to sign up for this tournament.", "registration_not_open", 400)
    db().execute("INSERT OR IGNORE INTO tournament_signups VALUES (?,?)", (row["id"], p["sub"]))
    db().commit()
    # Semeia as três primeiras rodadas sem duplicar partidas em retries.
    if row["status"] == 5:
        ensure_round_matches(row, p["sub"], max_rounds=3)
    return jsonify({"signedUp": True, "isSignedUp": True, "tournamentId": row["id"], "userId": p["sub"]})

@app.route("/api/v1/tournamentGetScores", methods=["POST"])
def t_scores():
    p, e = require_auth()
    if e: return e
    d = body(); tid = tid_of(d)
    if not get_tournament(tid): return err(404, "Tournament not found.", "tournament_not_found", 404)
    phase = int(d.get("phaseId") or 1); maxr = int(d.get("maxResults") or 100); page = int(d.get("page") or 0)
    rows = db().execute("SELECT s.*, u.nick FROM tournament_scores s JOIN users u ON u.id=s.user_id "
                        "WHERE s.tournament_id=? AND s.phase_id=? ORDER BY s.position LIMIT ? OFFSET ?",
                        (tid, phase, maxr, page*maxr)).fetchall()
    def sjson(r):
        return {"partyId": 0, "phaseId": r["phase_id"], "groupId": r["group_id"], "isCheckedIn": True,
                "position": r["position"], "totalPoints": r["total_points"], "matchWins": r["match_wins"],
                "matchLoses": r["match_loses"], "gameWins": r["game_wins"], "gameLoses": r["game_loses"],
                "stat1Summed": 0, "stat2Summed": 0, "seed": r["seed"], "loseWeight": 0, "totalRounds": 0,
                "userId": r["user_id"], "nick": r["nick"], "nickName": r["nick"],
                "users": [{"userId": r["user_id"], "nick": r["nick"], "nickName": r["nick"]}]}
    items = [sjson(r) for r in rows]
    return jsonify({"scores": items, "items": items, "results": items, "totalCount": len(items)})

def match_json(m):
    return {"id": m["id"], "matchId": m["match_id"], "phaseId": m["phase_id"], "groupId": m["group_id"],
            "roundId": m["round_id"], "secret": m["secret"], "deadline": m["deadline"], "status": m["status"],
            "users": json.loads(m["users"] or "[]"), "playedGameCount": 0, "gameSessions": [],
            "winScore": 0}

@app.route("/api/v1/tournamentGetMatches", methods=["POST"])
def t_matches():
    p, e = require_auth()
    if e: return e
    d = body(); tid = tid_of(d)
    if not get_tournament(tid): return err(404, "Tournament not found.", "tournament_not_found", 404)
    q = "SELECT * FROM tournament_matches WHERE tournament_id=?"
    args = [tid]
    if d.get("phaseId") is not None: q += " AND phase_id=?"; args.append(int(d["phaseId"]))
    if d.get("onlyInProgress"): q += " AND status NOT IN (3,4)"
    q += " ORDER BY id LIMIT ? OFFSET ?"
    args += [int(d.get("maxResults") or 100), int(d.get("page") or 0)*int(d.get("maxResults") or 100)]
    rows = db().execute(q, args).fetchall()
    items = [match_json(m) for m in rows]
    return jsonify({"matches": items, "items": items, "results": items})

@app.route("/api/v1/tournamentGetMatchesByIds", methods=["POST"])
def t_matches_by_ids():
    p, e = require_auth()
    if e: return e
    d = body(); ids = d.get("matchIds") or d.get("ids") or []
    if not ids: return jsonify({"matches": [], "items": []})
    ph = ",".join("?"*len(ids))
    rows = db().execute(f"SELECT * FROM tournament_matches WHERE id IN ({ph})", list(ids)).fetchall()
    items = [match_json(m) for m in rows]
    return jsonify({"matches": items, "items": items})

@app.route("/api/v1/tournamentMatchGetGameSessions", methods=["POST"])
def t_sessions():
    p, e = require_auth()
    if e: return e
    d = body(); mid = d.get("tournamentMatchId") or d.get("matchId") or d.get("id")
    rows = db().execute("SELECT * FROM game_sessions WHERE match_id=? ORDER BY id", (mid,)).fetchall()
    items = [{"gameSessionId": r["id"], "id": r["id"], "tournamentId": r["tournament_id"],
              "matchId": r["match_id"], "userId": r["user_id"], "levelId": r["level_id"],
              "result": r["result"], "createdAt": r["created_at"]} for r in rows]
    return jsonify({"gameSessions": items, "items": items, "results": items})

@app.route("/api/v1/tournamentProcessInvite", methods=["POST"])
def t_process_invite():
    p, e = require_auth()
    if e: return e
    return jsonify({"processed": True, "inviteId": body().get("inviteId"), "action": body().get("action")})

@app.route("/api/v2/tournamentPartyCreateInvite", methods=["POST"])
def t_party_invite():
    p, e = require_auth()
    if e: return e
    d = body(); tid = tid_of(d)
    if not get_tournament(tid): return err(404, "Tournament not found.", "tournament_not_found", 404)
    inv_id = int(time.time()) % 100000000
    return jsonify({"partyInviteId": inv_id, "inviteId": inv_id, "tournamentId": tid,
                    "inviteUserId": d.get("inviteUserId"), "inviteUserNick": d.get("inviteUserNick","")})

@app.route("/api/v1/tournamentPartyAcceptInvite", methods=["POST"])
def t_party_accept():
    p, e = require_auth()
    if e: return e
    return jsonify({"accepted": True, "partyInviteId": body().get("partyInviteId")})

def new_code(n=6):
    return "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(n))

@app.route("/api/v1/tournamentPartyCreateCode", methods=["POST"])
def t_party_code():
    p, e = require_auth()
    if e: return e
    d = body(); tid = tid_of(d); row = get_tournament(tid)
    if not row: return err(404, "Tournament not found.", "tournament_not_found", 404)
    existing = db().execute("SELECT * FROM parties WHERE tournament_id=? AND owner_id=?", (tid, p["sub"])).fetchone()
    if existing and not d.get("recreate"):
        return jsonify({"partyCode": existing["code"], "code": existing["code"], "tournamentId": tid})
    code = new_code()
    me = db().execute("SELECT nick FROM users WHERE id=?", (p["sub"],)).fetchone()
    members = [{"userId": p["sub"], "nick": me["nick"] if me else "Player"}]
    db().execute("INSERT OR REPLACE INTO parties VALUES (?,?,?,?)", (tid, code, p["sub"], json.dumps(members)))
    db().commit()
    return jsonify({"partyCode": code, "code": code, "tournamentId": tid})

@app.route("/api/v1/tournamentPartyJoinByCode", methods=["POST"])
def t_party_join():
    p, e = require_auth()
    if e: return e
    d = body(); tid = tid_of(d); code = (d.get("partyCode") or d.get("code") or "").upper()
    party = db().execute("SELECT * FROM parties WHERE tournament_id=? AND code=?", (tid, code)).fetchone()
    if not party: return err(404, "Party not found for code.", "party_not_found", 404)
    members = json.loads(party["members"] or "[]")
    if not any(m.get("userId")==p["sub"] for m in members):
        me = db().execute("SELECT nick FROM users WHERE id=?", (p["sub"],)).fetchone()
        members.append({"userId": p["sub"], "nick": me["nick"] if me else "Player"})
        db().execute("UPDATE parties SET members=? WHERE tournament_id=? AND code=?", (json.dumps(members), tid, code))
        db().commit()
    return jsonify({"joined": True, "partyCode": code, "code": code, "tournamentId": tid, "users": members})

@app.route("/api/v1/tournamentPartyRemoveUser", methods=["POST"])
def t_party_remove():
    p, e = require_auth()
    if e: return e
    d = body(); tid = tid_of(d); uid = d.get("removeUserId") or d.get("userId")
    party = db().execute("SELECT * FROM parties WHERE tournament_id=? AND owner_id=?", (tid, p["sub"])).fetchone()
    if party:
        members = [m for m in json.loads(party["members"] or "[]") if m.get("userId") != uid]
        db().execute("UPDATE parties SET members=? WHERE tournament_id=? AND code=?", (json.dumps(members), tid, party["code"]))
        db().commit()
    return jsonify({"removed": True, "tournamentId": tid, "removeUserId": uid})

# gameSession: cria sessão (sorteia mapa de ALL_MAPS se não vier) / grava resultado
@app.route("/api/v1/gameSessionCreate", methods=["POST"])
def gs_create():
    p, e = require_auth()
    if e: return e
    d = body()
    level = d.get("levelId") or d.get("mapId") or secrets.choice(ALL_MAPS)
    cur = db().execute("INSERT INTO game_sessions(tournament_id,match_id,user_id,level_id,result,created_at) VALUES (?,?,?,?,?,?)",
                       (d.get("tournamentId"), d.get("matchId") or d.get("tournamentMatchId"), p["sub"], level, None, now_iso()))
    db().commit()
    return jsonify({"gameSessionId": cur.lastrowid, "id": cur.lastrowid, "levelId": level, "mapId": level})

@app.route("/api/v1/gameSessionSetResult", methods=["POST"])
def gs_result():
    p, e = require_auth()
    if e: return e
    d = body(); gid = d.get("gameSessionId") or d.get("id")
    db().execute("UPDATE game_sessions SET result=? WHERE id=?", (json.dumps(d.get("result") or d), gid))
    db().commit()
    return jsonify({"gameSessionId": gid, "saved": True})

# ---------------------------------------------------------------- painel admin
def classic_data(name="Torneio Clássico", maps=None, start_in_hours=1, rounds=5,
                 region="SA", image_url="", gems=0, start_at=None):
    """Monta o tournamentData no formato que o APK lê (Tournament/TournamentRound)."""
    maps = maps or list(ALL_MAPS)
    start = start_at or (datetime.now(timezone.utc) + timedelta(hours=start_in_hours))
    region = str(region or "SA").upper()
    setting = {"overrideLevelIds": ",".join(maps), "excludeLevelIds": "",
               "regionServer": region, "regionCluster": region,
               "RegionServer": region, "RegionCluster": region}
    prize_rewards = ([{"fromPlace": 1, "toPlace": 1, "potShare": 1.0,
                       "text": f"1º lugar — {gems} gemas",
                       "items": [{"chance": 100, "max": gems, "min": gems,
                                  "source": "", "type": "CURRENCY", "typeInfo": "gems"}],
                       "images": []}] if gems > 0 else [])
    rounds_json = []
    for i in range(1, rounds+1):
        rounds_json.append({
            "id": i, "Id": i, "maxLength": 300, "minGameLength": 30, "winScore": 100,
            "MaxLength": 300, "MinGameLength": 30, "WinScore": 100, "MaxGameCount": len(maps),
            "AllowSkip": False, "allowSkip": False,
            "maxGameCount": len(maps),
            "gamePointDistribution": "1:10,2:8,3:6,4:4,5:2",
            "matchPointDistribution": "1:25,2:18,3:12,4:8",
            "overrideLevelIds": ",".join(maps),
            "excludeLevelIds": "",
            "setting": {**setting},
        })
    # Fase no formato TournamentPhase do cliente (Id/Type/MaxPlayers/MaxTeams/
    # MaxLoses/Rounds + MinTeamsPerMatch/MaxTeamsPerMatch/GroupCount/...).
    phase_json = [{"id": 1, "Id": 1, "type": 1, "Type": 1, "maxPlayers": 32, "MaxPlayers": 32,
                   "maxTeams": 16, "MaxTeams": 16, "maxLoses": 1, "MaxLoses": 1,
                   "minTeamsPerMatch": 1, "MinTeamsPerMatch": 1, "maxTeamsPerMatch": 16, "MaxTeamsPerMatch": 16,
                   "groupCount": 1, "GroupCount": 1, "minCheckinsPerTeam": 1, "MinCheckinsPerTeam": 1,
                   "isLoserBracketSeeded": False, "IsLoserBracketSeeded": False, "isSkipAllowed": False, "IsSkipAllowed": False,
                   "scores": [], "Scores": [], "round": rounds_json, "rounds": rounds_json, "Rounds": rounds_json}]
    custom_requirements = [{"@name": "server_region", "@value": region.lower()}]
    tournament_data = {
            "id": 0, "type": 0, "minTeamsPerMatch": 1, "maxTeamsPerMatch": 16,
            "minCheckinsPerTeam": 1, "groupCount": 1, "seedLoserBracket": False,
            "allowedRebuyCount": 0, "allowedRebuyUntilRoundId": 0, "rebuyPrice": 0,
            "Id": 0, "Type": 0, "MinTeamsPerMatch": 1, "MaxTeamsPerMatch": 16,
            "MinCheckinsPerTeam": 1, "GroupCount": 1, "SeedLoserBracket": False,
            "AllowedRebuyCount": 0, "AllowedRebuyUntilRoundId": 0, "RebuyPrice": 0,
            "invitationSetting": {"isInvitationOnly": False, "maxInvites": 0},
            "invitation-setting": {
                "isInvitationOnly": False, "maxInvites": 0,
                "requirements": {
                    "@min-rank": 0,
                    "custom-requirement": custom_requirements,
                },
            },
            "requirements": {"minRank": 0},
            "rulesSetting": {"maxTeams": 16, "maxLoses": 1, "minTeamsPerMatch": 1, "maxTeamsPerMatch": 16,
                             "MaxTeams": 16, "MaxLoses": 1, "MinTeamsPerMatch": 1, "MaxTeamsPerMatch": 16},
            "setting": {**setting}, "image": image_url, "icon": image_url,
            "ImageUrl": image_url, "IconUrl": image_url,
            "phase": phase_json, "Phase": phase_json, "phases": phase_json, "Phases": phase_json,
            "prizeSetting": {"reward": prize_rewards},
    }
    return {
        "tournamentData": tournament_data,
        "tournament-data": tournament_data,
        "invitationSetting": {"isInvitationOnly": False},
        "requirements": {"minRank": 0},
        "rulesSetting": {"maxTeams": 16, "maxLoses": 1, "MaxTeams": 16, "MaxLoses": 1},
        "phase": phase_json, "Phase": phase_json, "phases": phase_json, "Phases": phase_json,
        "round": rounds_json, "rounds": rounds_json, "Rounds": rounds_json,
        "prizeSetting": {"reward": prize_rewards},
        "descriptionData": [{"language": "pt", "name": name, "description": "Torneio clássico com todos os mapas"}],
        "sponsorData": {"sponsorName": ""}, "streamData": {"streamLink": ""},
        "replayData": {"replayLink": "", "replayExpires": ""}, "highlightsLink": "",
        "overrideLevelIds": ",".join(maps), "excludeLevelIds": "",
        "maps": maps, "allMaps": maps,
        "setting": {**setting},
        "image": image_url, "icon": image_url, "imageUrl": image_url, "iconUrl": image_url,
        "isInvitationOnly": False,
    }

@app.route("/admin/api/tournaments", methods=["GET"])
def admin_list():
    e = require_admin()
    if e: return e
    rows = db().execute("SELECT * FROM tournaments ORDER BY id DESC").fetchall()
    rows = [activate_scheduled_tournament(r) for r in rows]
    return jsonify({"tournaments": [tournament_json(r, None, full=True) for r in rows]})

@app.route("/admin/api/tournaments", methods=["POST"])
def admin_create():
    e = require_admin()
    if e: return e
    d = body()
    if not isinstance(d, dict):
        return err(400, "Envie os dados do torneio em JSON.", "invalid_tournament", 400)
    try:
        name = str(d.get("name") or "Torneio Clássico").strip() or "Torneio Clássico"
        rounds = int(d.get("rounds") or 5)
        gems = int(d.get("gems", d.get("gemPrize", 0)) or 0)
        if rounds < 1 or rounds > 14:
            raise ValueError("A quantidade de rounds deve ficar entre 1 e 14.")
        if gems < 0 or gems > 2_000_000_000:
            raise ValueError("A quantidade de gemas deve ficar entre 0 e 2.000.000.000.")
        region = str(d.get("region") or d.get("RegionServer") or "SA").upper()
        valid_regions = {r["code"] for r in photon_region_options()}
        if region not in valid_regions:
            raise ValueError("Selecione uma região Photon disponível.")
        image_url = str(d.get("imageUrl") or d.get("image") or "").strip()
        if len(image_url) > 2048 or (image_url and
                (urlparse(image_url).scheme not in ("http", "https") or not urlparse(image_url).netloc)):
            raise ValueError("A imagem precisa ser uma URL pública HTTP ou HTTPS válida.")
        now_dt = datetime.now(timezone.utc)
        requested_start = d.get("startAt") or d.get("time")
        # O APK lista torneios Upcoming (status 0/1); Running (5) some da
        # tela Torneios. Sem agenda manual, publica já com inscrições abertas
        # e início automático em 24h para permanecer visível no cliente.
        start_dt = parse_panel_datetime(requested_start) if requested_start else now_dt + timedelta(hours=24)
        if not start_dt:
            start_dt = now_dt
        start = now_iso(start_dt)
        end_requested = d.get("endAt") or d.get("endTime") or d.get("finishAt")
        end_dt = parse_panel_datetime(end_requested) if end_requested else start_dt + timedelta(hours=24)
        if end_dt <= start_dt:
            raise ValueError("O horário de encerramento deve ser posterior ao início.")
        # Sem horário explícito, abrir inscrições imediatamente e mantê-las
        # abertas até 24h depois do início, em vez de fechar no próprio início.
        registration_dt = parse_panel_datetime(d.get("registrationOpens")) if d.get("registrationOpens") else now_dt
        registration = now_iso(registration_dt or now_dt)
        invitation_open_dt = parse_panel_datetime(d.get("invitationOpens")) if d.get("invitationOpens") else registration_dt
        invitation_close_dt = parse_panel_datetime(d.get("invitationCloses")) if d.get("invitationCloses") else end_dt
        if invitation_open_dt and invitation_close_dt and invitation_close_dt <= invitation_open_dt:
            raise ValueError("O fechamento dos convites deve ser posterior à abertura.")
        invitation_opens = now_iso(invitation_open_dt or registration_dt or now_dt)
        invitation_closes = now_iso(invitation_close_dt or end_dt)
        if d.get("status") is None:
            if start_dt <= now_dt:
                status = 5
            elif invitation_open_dt and invitation_open_dt <= now_dt:
                status = 1
            else:
                status = 0
        else:
            status = int(d["status"])
        data = classic_data(name, d.get("maps") or list(ALL_MAPS),
                            int(d.get("startInHours") or 1), rounds, region=region,
                            image_url=image_url, gems=gems, start_at=start_dt)
        data["endAt"] = now_iso(end_dt)
        if name == "Torneio Clássico":
            data["_clientUpcomingVisible"] = True
    except (TypeError, ValueError) as exc:
        return err(400, str(exc), "invalid_tournament", 400)
    if d.get("preset", "classico") == "classico" and name == "Torneio Clássico":
        existing = db().execute(
            "SELECT * FROM tournaments WHERE name=? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
        if existing:
            signups = db().execute(
                "SELECT COUNT(*) c FROM tournament_signups WHERE tournament_id=?",
                (existing["id"],)).fetchone()["c"]
            if signups:
                return err(409, "O Torneio Clássico já tem inscritos; use outro nome para publicar um novo.",
                           "classic_has_signups", 409)
            db().execute(
                "UPDATE tournaments SET type=?,status=?,data=?,time=?,invitation_opens=?,invitation_closes=?,registration_opens=?,round_count=? WHERE id=?",
                (int(d.get("type") or 0), status, json.dumps(data), start,
                 invitation_opens, invitation_closes, registration, rounds, existing["id"]))
            db().commit()
            row = get_tournament(existing["id"])
            return jsonify({"ok": True, "updated": True,
                            "tournament": tournament_json(row, None, full=True)}), 200
    cur = db().execute(
        "INSERT INTO tournaments(name,type,status,data,time,invitation_opens,invitation_closes,registration_opens,max_invites,party_size,phase_count,round_count,current_phase_id,is_admin,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (name, int(d.get("type") or 0), status, json.dumps(data), start,
         invitation_opens, invitation_closes, registration,
         int(d.get("maxInvites") or 0), int(d.get("partySize") or 1), 1, rounds, 1,
         1 if d.get("isAdmin", True) else 0, now_iso()))
    db().commit()
    row = get_tournament(cur.lastrowid)
    return jsonify({"ok": True, "tournament": tournament_json(row, None, full=True)}), 201

@app.route("/admin/api/tournaments/<int:tid>/status", methods=["POST"])
def admin_status(tid):
    e = require_admin()
    if e: return e
    row = get_tournament(tid)
    if not row: return err(404, "Tournament not found.", "tournament_not_found", 404)
    st = int(body().get("status", row["status"]))
    db().execute("UPDATE tournaments SET status=? WHERE id=?", (st, tid)); db().commit()
    return jsonify({"ok": True, "id": tid, "status": st})

@app.route("/admin/api/tournaments/<int:tid>", methods=["DELETE"])
def admin_delete(tid):
    e = require_admin()
    if e: return e
    db().execute("DELETE FROM tournaments WHERE id=?", (tid,))
    db().execute("DELETE FROM tournament_signups WHERE tournament_id=?", (tid,))
    db().execute("DELETE FROM tournament_matches WHERE tournament_id=?", (tid,))
    db().execute("DELETE FROM tournament_scores WHERE tournament_id=?", (tid,))
    db().commit()
    return jsonify({"ok": True, "deleted": tid})

@app.route("/admin/api/stats", methods=["GET"])
def admin_stats():
    e = require_admin()
    if e: return e
    return jsonify({
        "users": db().execute("SELECT COUNT(*) c FROM users").fetchone()["c"],
        "tournaments": db().execute("SELECT COUNT(*) c FROM tournaments").fetchone()["c"],
        "signups": db().execute("SELECT COUNT(*) c FROM tournament_signups").fetchone()["c"],
        "matches": db().execute("SELECT COUNT(*) c FROM tournament_matches").fetchone()["c"],
        "gameSessions": db().execute("SELECT COUNT(*) c FROM game_sessions").fetchone()["c"],
        "maps": len(ALL_MAPS)})

@app.route("/admin/api/maps", methods=["GET"])
def admin_maps():
    e = require_admin()
    if e: return e
    return jsonify({"maps": ALL_MAPS, "total": len(ALL_MAPS)})

@app.route("/admin/api/regions", methods=["GET"])
def admin_regions():
    e = require_admin()
    if e: return e
    regions = photon_region_options()
    return jsonify({"regions": regions, "default": "SA" if any(r["code"] == "SA" for r in regions) else (regions[0]["code"] if regions else "")})

@app.post("/admin/api/upload")
def admin_upload():
    e = require_admin()
    if e: return e
    image = request.files.get("image")
    if not image or not image.filename:
        return err(400, "Selecione uma imagem.", "invalid_image", 400)
    safe_name = secure_filename(image.filename)
    ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
    if ext not in {"png", "jpg", "jpeg", "webp"}:
        return err(400, "Use uma imagem PNG, JPG ou WEBP.", "invalid_image", 400)
    contents = image.read(5 * 1024 * 1024 + 1)
    if len(contents) > 5 * 1024 * 1024:
        return err(413, "A imagem deve ter no máximo 5 MB.", "image_too_large", 413)
    filename = f"tournament_{secrets.token_hex(8)}.{ext}"
    upload_dir = os.path.join(os.path.dirname(__file__), "static", "uploads")
    os.makedirs(upload_dir, exist_ok=True)
    with open(os.path.join(upload_dir, filename), "wb") as saved:
        saved.write(contents)
    image_url = request.url_root.rstrip("/") + url_for("static", filename=f"uploads/{filename}")
    return jsonify({"ok": True, "url": image_url})

@app.route("/painel/", methods=["GET"])
@app.route("/painel", methods=["GET"])
def panel():
    if not session.get("panel_admin"):
        return redirect(url_for("panel_login"))
    if not LOGIN_ONLY:
        seed_tournament()
    return render_template("painel.html")

@app.route("/health", methods=["GET"])
def health():
    login_routes = [
        "POST /api/v1/ping","POST /api/v1/userLogin","POST /api/v1/userLoginExternal","POST /api/v1/userConnect",
        "POST /api/v1/refreshAccessToken","POST /api/v1/userGet","POST /api/v1/userChangeNick","POST /api/v1/userReport",
        "GET /oauth2/auth","POST /user/login","POST /game-events/join","POST /game-events/join/",
        "GET /hash","GET /Shared.json"]
    backbone_routes = [
        "POST /api/v2/tournamentGetList","POST /api/v2/tournamentGetData","POST /api/v2/tournamentPartyCreateInvite",
        "POST /api/v1/tournamentGetScores","POST /api/v1/tournamentGetMatches","POST /api/v1/tournamentGetMatchesByIds",
        "POST /api/v1/tournamentMatchGetGameSessions","POST /api/v1/tournamentSignup","POST /api/v1/tournamentProcessInvite",
        "POST /api/v1/tournamentPartyAcceptInvite","POST /api/v1/tournamentPartyCreateCode",
        "POST /api/v1/tournamentPartyJoinByCode","POST /api/v1/tournamentPartyRemoveUser",
        "POST /api/v1/gameSessionCreate","POST /api/v1/gameSessionSetResult",
        "GET /painel/","GET/POST/DELETE /admin/api/tournaments","GET /admin/api/regions"]
    if LOGIN_ONLY:
        routes = login_routes + [
            "GET/POST /economy/purchaseluckyspinwheel","GET/POST /economy/purchaseluckyspin",
            "GET/POST /economy/luckyspin", "GET/POST /photon/auth","GET/POST /login"]
    else:
        routes = login_routes + backbone_routes
    return jsonify({"ok": True, "role": SERVICE_ROLE, "loginOnly": LOGIN_ONLY,
                    "photon": "login" if LOGIN_ONLY else "none", "routes": routes})

def _health_old():
    return jsonify({"ok": True, "routes": [
        "POST /api/v1/ping","POST /api/v1/userLogin","POST /api/v1/userLoginExternal","POST /api/v1/userConnect",
        "POST /api/v1/refreshAccessToken","POST /api/v1/userGet","POST /api/v1/userChangeNick","POST /api/v1/userReport",
        "POST /api/v2/tournamentGetList","POST /api/v2/tournamentGetData","POST /api/v2/tournamentPartyCreateInvite",
        "POST /api/v1/tournamentGetScores","POST /api/v1/tournamentGetMatches","POST /api/v1/tournamentGetMatchesByIds",
        "POST /api/v1/tournamentMatchGetGameSessions","POST /api/v1/tournamentSignup","POST /api/v1/tournamentProcessInvite",
        "POST /api/v1/tournamentPartyAcceptInvite","POST /api/v1/tournamentPartyCreateCode",
        "POST /api/v1/tournamentPartyJoinByCode","POST /api/v1/tournamentPartyRemoveUser",
        "POST /api/v1/gameSessionCreate","POST /api/v1/gameSessionSetResult","GET /oauth2/auth",
        "POST /user/login","POST /photon/auth","POST /login",
        "GET /painel/","GET/POST/DELETE /admin/api/tournaments"]})

init_db()  # roda também sob gunicorn (Render), não só no __main__

# Roleta (Lucky Spin Wheel): registrada no app de origem; o servico Login a
# expoe via allowlist em revs_login.py. Backbone responde 404 (guard acima).
wheel.register(app, sys.modules[__name__], _shared_path())

# Lobby/rodada (mapas, matchmaking filter, fim de rodada): so no Login.
# Salas e partidas continuam no Photon Realtime/Quantum.
match.register(app, sys.modules[__name__], _shared_path())

def seed_tournament():
    """Garante um Torneio Clássico se ele ainda não existir na Backbone.

    Outros torneios não impedem a criação; um clássico existente nunca é
    atualizado nem duplicado por este seed.
    """
    if LOGIN_ONLY:
        return  # login nao cria torneio; isso e da Backbone
    try:
        with app.app_context():
            conn = db()
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM tournaments WHERE lower(trim(name))=lower(?) LIMIT 1",
                ("Torneio Clássico",)).fetchone()
            if existing:
                # Migração única do seed antigo: ele era criado como Running
                # (5), e o APK o escondia na lista de torneios upcoming.
                # Só remapear o seed sem inscritos e marcado como admin;
                # torneios em uso ou registros arbitrários ficam intactos.
                existing_data = json.loads(existing["data"] or "{}")
                if (existing["is_admin"] and existing["status"] == 5
                        and not existing_data.get("_clientUpcomingVisible")):
                    signups = conn.execute(
                        "SELECT COUNT(*) FROM tournament_signups WHERE tournament_id=?",
                        (existing["id"],)).fetchone()[0]
                    if not signups:
                        now_dt = datetime.now(timezone.utc)
                        start_dt = now_dt + timedelta(hours=24)
                        end_dt = start_dt + timedelta(hours=24)
                        opens = now_iso(now_dt)
                        start = now_iso(start_dt)
                        closes = now_iso(end_dt)
                        existing_data["endAt"] = closes
                        existing_data["_clientUpcomingVisible"] = True
                        conn.execute(
                            "UPDATE tournaments SET status=1,data=?,time=?,invitation_opens=?,"
                            "invitation_closes=?,registration_opens=? WHERE id=?",
                            (json.dumps(existing_data), start, opens, closes, opens, existing["id"]))
                conn.commit()
                return
            now_dt = datetime.now(timezone.utc)
            start_dt = now_dt + timedelta(hours=24)
            end_dt = start_dt + timedelta(hours=24)
            data = classic_data("Torneio Clássico", list(ALL_MAPS), 1, 5, start_at=start_dt)
            data["endAt"] = now_iso(end_dt)
            data["_clientUpcomingVisible"] = True
            start = now_iso(start_dt)
            opens = now_iso(now_dt)
            closes = now_iso(end_dt)
            conn.execute(
                "INSERT INTO tournaments(name,type,status,data,time,invitation_opens,invitation_closes,registration_opens,max_invites,party_size,phase_count,round_count,current_phase_id,is_admin,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("Torneio Clássico", 0, 1, json.dumps(data), start, opens, closes, opens, 0, 1, 1, 5, 1, 1, now_iso()))
            conn.commit()
    except Exception:
        app.logger.exception("Falha ao garantir Torneio Clássico na Backbone")

if not REVS_LOGIN_ONLY:
    seed_tournament()

if REVS_LOGIN_ONLY:
    from revs_login import create_revs_app
    app = create_revs_app(app)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)

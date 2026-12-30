"""Lucky Spin Wheel para o cliente StumbleNEX 0.46 (somente servico Login).

Contrato observado no cliente/backends de referencia do mesmo jogo
(Gimmebreak.Backend):
  POST/GET /economy/purchaseluckyspinwheel  -> giro da roleta (ShopDef.LuckySpinWheel)
  GET      /economy/purchaseluckyspin       -> alias do mesmo giro
  GET      /economy/luckyspin               -> alias do mesmo giro
  GET      /economy/purchasedrop/<categoria>/<quantidade>
      -> botoes VISUAL COMUM/RARO/... da Loja (55/90/... gemas por skin,
         x1 ou x10). Sem esta rota o cliente mostrava "Erro!" (HTTP 404).
Resposta: {"User": {...Balances, Rewards, LastLuckySpin...}} (PascalCase + camelCase).
Autenticacao: Authorization como JSON do User (DeviceId/StumbleId/Token),
Bearer <accessToken ou token legado do /user/login> ou deviceId no corpo.

Regras: preco, saldo, probabilidade e recompensa sao decididos no servidor a
partir de Shared.login.json. O cliente nunca informa valor de premio.
Nada aqui cria salas, chama servidores de partida ou toca em torneios.
"""
import hashlib
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone

DEFAULT_WHEEL_ID = "lucky_spin_wheel"
SUPPORTED_COSMETIC_TYPES = ("SKIN", "EMOTE", "FOOTSTEPS", "ANIMATION")
ITEM_FIELD_NAMES = (
    "purchasableItem", "PurchasableItem", "purchaseID", "PurchaseID", "purchaseId",
    "itemId", "ItemId", "itemID", "ItemID", "dropDefID", "DropDefID",
    "wheelId", "WheelId", "luckySpinWheelId", "LuckySpinWheelId", "Name", "name",
)
IDEMPOTENCY_HEADERS = ("Idempotency-Key", "X-Idempotency-Key", "X-Request-Id", "ClientRequestId")
IDEMPOTENCY_BODY_FIELDS = ("IdempotencyKey", "idempotencyKey", "ClientRequestId",
                           "clientRequestId", "RequestId", "requestId", "TransactionId")

DEFAULT_INVENTORY = {
    # SKIN5 (Punk Dude) e SKIN11 (Viking Bjorn): raridade UNCOMMON no
    # Shared.json, desbloqueadas por padrao para todo jogador. SKIN1/SKIN2
    # seguem como estavam; nada mais do inventario padrao muda.
    "SKIN": ["SKIN1", "SKIN2", "SKIN5", "SKIN11"],
    "EMOTE": ["emote_cry", "emote_hi", "emote_gg", "emote_haha", "emote_happy"],
    "ANIMATION": ["animation1"],
    "FOOTSTEPS": ["footsteps_smoke"],
}


SPECIAL_SKIN_MAX_VERSION = (0, 46, 0)


def _version_tuple(value):
    parts = re.findall(r"\d+", str(value or ""))
    if not parts:
        return None
    numbers = [int(part) for part in parts[:3]]
    return tuple(numbers + [0] * (3 - len(numbers)))


def now_iso(dt=None):
    dt = dt or datetime.now(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------------ schema
def create_tables(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS wallets(user_id INTEGER NOT NULL, currency TEXT NOT NULL,
      amount INTEGER NOT NULL DEFAULT 0, last_given TEXT, PRIMARY KEY(user_id, currency));
    CREATE TABLE IF NOT EXISTS wallet_ledger(id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER NOT NULL, currency TEXT NOT NULL, delta INTEGER NOT NULL,
      reason TEXT NOT NULL, ref TEXT, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS user_items(user_id INTEGER NOT NULL, item_type TEXT NOT NULL,
      item_id TEXT NOT NULL, source TEXT, acquired_at TEXT NOT NULL,
      PRIMARY KEY(user_id, item_type, item_id));
    CREATE TABLE IF NOT EXISTS user_catalog_unlocks(user_id INTEGER PRIMARY KEY,
      catalog_hash TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS wheel_state(user_id INTEGER PRIMARY KEY, wheel_id TEXT NOT NULL,
      cycle INTEGER NOT NULL DEFAULT 0, free_used INTEGER NOT NULL DEFAULT 0,
      ad_tokens REAL NOT NULL DEFAULT 0, ad_updated INTEGER NOT NULL DEFAULT 0,
      last_spin TEXT, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS wheel_spins(id INTEGER PRIMARY KEY AUTOINCREMENT,
      tx_id TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL, wheel_id TEXT NOT NULL,
      item_id TEXT NOT NULL, spin_type TEXT NOT NULL, cost INTEGER NOT NULL,
      currency TEXT NOT NULL, drop_group TEXT NOT NULL, reward_type TEXT NOT NULL,
      reward_type_info TEXT NOT NULL, reward_amount INTEGER NOT NULL,
      duplicate_currency TEXT, duplicate_amount INTEGER NOT NULL DEFAULT 0,
      idempotency_key TEXT UNIQUE, request_hash TEXT, response TEXT, created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_wheel_spins_user ON wheel_spins(user_id, created_at DESC);
    """)


# ------------------------------------------------------------------ config
class WheelConfig:
    def __init__(self, shared):
        shop = shared.get("ShopDef") or {}
        self.wheel = dict(shop.get("LuckySpinWheel") or {})
        self.wheels = [self.wheel, *(shop.get("LuckySpinWheels") or [])]
        self.items = {str(i.get("name")): i for i in (shop.get("LuckySpinWheelPurchasableItems") or [])}
        self.drop_defs = {str(d.get("ID")): d
                          for d in (shared.get("GeneralSettings", {}).get("DropSettings", {})
                                    .get("DropDefs_v2") or [])}
        self.skin_rarity = {s.get("SkinID"): str(s.get("Rarity") or "").upper()
                            for s in shared.get("Skins_v4") or []}
        # Skins visiveis por raridade (pool do purchasedrop). Ocultas e
        # fallback ficam fora; o resto do catalogo e sorteavel.
        self.skins_by_rarity = {}
        self.special_skins_v046 = []
        for s in shared.get("Skins_v4") or []:
            if s.get("Hidden") or s.get("IsFallback"):
                continue
            rarity = str(s.get("Rarity") or "").upper()
            if rarity == "MYTHICAL":
                rarity = "MYTHIC"
            if s.get("SkinID"):
                self.skins_by_rarity.setdefault(rarity, []).append(str(s["SkinID"]))
                version = _version_tuple(s.get("Version"))
                if rarity == "SPECIAL" and version is not None and version <= SPECIAL_SKIN_MAX_VERSION:
                    self.special_skins_v046.append(str(s["SkinID"]))
        # Preco por skin de cada categoria, do GeneralSettings.SkinDrops do
        # Shared. O botao da Loja mostra 55/90/... (preco com desconto da
        # oferta); sem campo de desconto no Shared, o servidor cobra o
        # preco da tabela SkinDrops -- nunca um valor vindo do cliente.
        general = shared.get("GeneralSettings", {})
        self.drop_prices = {}
        for row in general.get("SkinDrops") or []:
            name = str(row.get("Name") or row.get("Rarity") or "").upper()
            if name == "LEGANDARY":
                name = "LEGENDARY"
            try:
                self.drop_prices[name] = max(0, int(row.get("Cost") or 0))
            except (TypeError, ValueError):
                continue
        self.upgrade_percent = 0.5
        try:
            _drops_cfg = shared.get("GeneralSettings", {}).get("DropSettings", {})
            self.upgrade_percent = float((_drops_cfg.get("SkinUpgradePercent")
                                          if isinstance(_drops_cfg, dict) else None) or 0.5)
        except (TypeError, ValueError):
            pass
        self.emote_rarity = {e.get("ID"): str(e.get("Rarity") or "").upper()
                             for e in shared.get("Emotes_v2") or []}
        drops = shared.get("GeneralSettings", {}).get("DropSettings", {})
        self.store_purchases = {str(p.get("ID") or "").upper(): p
                                for p in drops.get("Purchases") or [] if p.get("ID")}
        self.dup_skin = drops.get("DuplicateSkinRewards") or []
        self.dup_other = drops.get("DuplicateNonCosmeticRewards") or []
        self.currencies = set()
        for d in self.drop_defs.values():
            for r in d.get("rewards") or []:
                if str(r.get("type", "")).upper() == "CURRENCY" and r.get("typeInfo"):
                    self.currencies.add(str(r["typeInfo"]))
        for name in ("gems", "coins", "dust", "aec", "aes"):
            self.currencies.add(name)
        self.item_id = str(self.wheel.get("LuckySpinWheelPurchasableItem") or DEFAULT_WHEEL_ID)
        self.wheel_id = str(self.wheel.get("Id") or self.item_id)

    # limites (LuckySpinWheel)
    def _int(self, key, default):
        try:
            return max(0, int(self.wheel.get(key, default)))
        except (TypeError, ValueError):
            return default

    @property
    def free_max(self):
        return self._int("FreeSpinMaxAmountPerCycle", 1)

    @property
    def ad_max(self):
        return self._int("AdSpinMaxAmountPerCycle", 16)

    @property
    def ad_cooldown(self):
        return self._int("AdSpinCooldownSeconds", 900)

    @property
    def reset_seconds(self):
        return self._int("RawGlobalResetTimeSeconds", 43200) or self._int("GlobalResetTimeSeconds", 43200) or 43200

    @property
    def reset_offset(self):
        return self._int("GlobalResetTimeOffsetSeconds", 0)

    def cycle_at(self, epoch):
        return (int(epoch) - self.reset_offset) // self.reset_seconds

    def item(self, name=None):
        if name is None:
            name = self.item_id
        if name in self.items:
            return name, self.items[name]
        for key, value in self.items.items():
            if key.casefold() == str(name).casefold():
                return key, value
        if str(name).casefold() in {self.wheel_id.casefold(), self.item_id.casefold()}:
            return self.item_id, self.items.get(self.item_id)
        return None, None

    def pool(self, item):
        out = []
        for r in item.get("rewards") or []:
            if not isinstance(r, dict):
                continue
            rtype = str(r.get("type") or "").upper()
            info = r.get("typeInfo")
            chance = r.get("chance")
            group = r.get("dropGroup")
            if not info or not isinstance(chance, (int, float)) or chance <= 0:
                continue
            if group not in self.drop_defs:
                continue
            if rtype == "CURRENCY":
                if info not in self.currencies:
                    continue
            elif rtype in SUPPORTED_COSMETIC_TYPES:
                pass
            else:
                continue
            out.append(r)
        return out

    def duplicate_value(self, rtype, info):
        if rtype == "SKIN":
            rarity = self.skin_rarity.get(info, "")
            for row in self.dup_skin:
                if str(row.get("Rarity", "")).upper() == rarity:
                    return str(row.get("Currency") or "dust"), int(row.get("Value") or 0)
            return "dust", 5
        if rtype == "EMOTE":
            rarity = self.emote_rarity.get(info, "")
            for row in self.dup_other:
                if str(row.get("Kind", "")).lower() == "emote" and str(row.get("Rarity", "")).upper() == rarity:
                    return str(row.get("Currency") or "dust"), int(row.get("Value") or 0)
        return "dust", 1

    def store_drop_pool(self, category):
        """Retorna grupo visual e pool real do drop configurado para a loja."""
        category = str(category or "").upper()
        purchase = self.store_purchases.get(category) or {}
        groups = purchase.get("Drops") or []
        if not groups:
            return category.lower(), self.skins_by_rarity.get(category) or []
        group = str(secrets.choice(groups))
        drop_def = self.drop_defs.get(group)
        rewards = (drop_def or {}).get("rewards") or []
        if not rewards:
            return group, []
        reward = rewards[0]
        if str(reward.get("type") or "").upper() != "SKIN":
            return group, []
        type_info = str(reward.get("typeInfo") or "")
        target_rarity = type_info.upper()
        if target_rarity == "SPECIAL":
            return group, list(self.special_skins_v046)
        pool = self.skins_by_rarity.get(target_rarity) or []
        if not pool and type_info in self.skin_rarity:
            pool = [type_info]
        return group, list(pool)


_CONFIG_CACHE = {"mtime": None, "config": None}


def load_config(shared_path):
    try:
        mtime = os.stat(shared_path).st_mtime
    except OSError:
        mtime = None
    if mtime is not None and _CONFIG_CACHE["mtime"] == mtime and _CONFIG_CACHE["config"]:
        return _CONFIG_CACHE["config"]
    with open(shared_path, "r", encoding="utf-8") as handle:
        config = WheelConfig(json.load(handle))
    _CONFIG_CACHE.update({"mtime": mtime, "config": config})
    return config


# ------------------------------------------------------------------ carteira
def ensure_wallet(conn, user_id, defaults):
    rows = conn.execute("SELECT currency, amount, last_given FROM wallets WHERE user_id=?",
                        (user_id,)).fetchall()
    have = {r["currency"] for r in rows}
    for currency, amount in defaults.items():
        if currency not in have:
            conn.execute("INSERT OR IGNORE INTO wallets(user_id,currency,amount,last_given) VALUES (?,?,?,?)",
                         (user_id, currency, int(amount), now_iso()))


def wallet_amounts(conn, user_id):
    return {r["currency"]: int(r["amount"] or 0)
            for r in conn.execute("SELECT currency, amount FROM wallets WHERE user_id=?", (user_id,))}


def add_currency(conn, user_id, currency, delta, reason, ref):
    if not delta:
        return
    conn.execute("INSERT INTO wallets(user_id,currency,amount,last_given) VALUES (?,?,?,?) "
                 "ON CONFLICT(user_id,currency) DO UPDATE SET amount=MAX(0, amount+excluded.amount), "
                 "last_given=excluded.last_given", (user_id, currency, int(delta), now_iso()))
    conn.execute("INSERT INTO wallet_ledger(user_id,currency,delta,reason,ref,created_at) VALUES (?,?,?,?,?,?)",
                 (user_id, currency, int(delta), reason, ref, now_iso()))


def ensure_inventory(conn, user_id):
    for item_type, items in DEFAULT_INVENTORY.items():
        for item_id in items:
            conn.execute("INSERT OR IGNORE INTO user_items(user_id,item_type,item_id,source,acquired_at) "
                         "VALUES (?,?,?,?,?)", (user_id, item_type, item_id, "default", now_iso()))


# Pedido do dono do jogo: bloquear esta skin comum de proposito para
# testar a roleta -- ela NAO entra no desbloqueio automatico do catalogo
# nem no inventario padrao, entao pode vir como premio novo no giro.
# SKIN40 = Inmate 613 (COMUM no Shared). Para liberar de novo, basta
# remover o par daqui; a roleta continua podendo entrega-la normalmente.
BLOCKED_CATALOG_ITEMS = {
    "SKIN": {"SKIN40"},
}


def unlock_catalog_inventory(conn, user_id, catalog):
    """Grant catalog cosmetics once per catalog revision, without touching currency."""
    normalized = {
        item_type: sorted({item for item in (catalog.get(item_type) or [])
                           if isinstance(item, str) and item
                           and item not in BLOCKED_CATALOG_ITEMS.get(item_type, set())})
        for item_type in SUPPORTED_COSMETIC_TYPES
    }
    fingerprint = hashlib.sha256(json.dumps(normalized, sort_keys=True,
                                             separators=(",", ":")).encode()).hexdigest()
    existing = conn.execute("SELECT catalog_hash FROM user_catalog_unlocks WHERE user_id=?",
                            (user_id,)).fetchone()
    if existing and existing["catalog_hash"] == fingerprint:
        return False
    acquired_at = now_iso()
    rows = [(user_id, item_type, item_id, "catalog_unlock", acquired_at)
            for item_type, items in normalized.items() for item_id in items]
    conn.executemany("INSERT OR IGNORE INTO user_items(user_id,item_type,item_id,source,acquired_at) "
                     "VALUES (?,?,?,?,?)", rows)
    # Quem ja tinha a skin bloqueada salva no inventario (desbloqueio
    # antigo do catalogo) perde so ela -- o resto do inventario fica.
    for item_type, blocked in BLOCKED_CATALOG_ITEMS.items():
        for item_id in blocked:
            conn.execute("DELETE FROM user_items WHERE user_id=? AND item_type=? AND item_id=?",
                         (user_id, item_type, item_id))
    conn.execute("INSERT INTO user_catalog_unlocks(user_id,catalog_hash,updated_at) VALUES (?,?,?) "
                 "ON CONFLICT(user_id) DO UPDATE SET catalog_hash=excluded.catalog_hash, "
                 "updated_at=excluded.updated_at", (user_id, fingerprint, acquired_at))
    return True


def inventory(conn, user_id):
    ensure_inventory(conn, user_id)
    out = {k: [] for k in DEFAULT_INVENTORY}
    for row in conn.execute("SELECT item_type, item_id FROM user_items WHERE user_id=? ORDER BY acquired_at, item_id",
                            (user_id,)):
        out.setdefault(row["item_type"], []).append(row["item_id"])
    return out


# ------------------------------------------------------------------ estado de giro
def _state(conn, user_id, config, now):
    row = conn.execute("SELECT * FROM wheel_state WHERE user_id=?", (user_id,)).fetchone()
    cycle = config.cycle_at(now)
    if row is None or row["wheel_id"] != config.wheel_id:
        conn.execute("INSERT OR REPLACE INTO wheel_state(user_id,wheel_id,cycle,free_used,ad_tokens,ad_updated,last_spin,updated_at) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (user_id, config.wheel_id, cycle, 0, config.ad_max, now, None, now_iso()))
        row = conn.execute("SELECT * FROM wheel_state WHERE user_id=?", (user_id,)).fetchone()
    free_used = 0 if row["cycle"] != cycle else int(row["free_used"] or 0)
    ad_tokens = float(config.ad_max if row["cycle"] != cycle else (row["ad_tokens"] or 0))
    ad_updated = now if row["cycle"] != cycle else int(row["ad_updated"] or now)
    return {"cycle": cycle, "free_used": free_used, "ad_tokens": ad_tokens,
            "ad_updated": ad_updated, "last_spin": row["last_spin"]}


def spin_availability(state, config, now):
    free = max(0, config.free_max - state["free_used"])
    tokens = state["ad_tokens"]
    if config.ad_cooldown > 0:
        tokens = min(float(config.ad_max), tokens + max(0, now - state["ad_updated"]) / config.ad_cooldown)
    ad = int(tokens) if tokens >= 1 else 0
    retry = 0
    if ad == 0 and config.ad_cooldown > 0:
        retry = max(1, int(config.ad_cooldown - (now - state["ad_updated"])))
    return free, ad, tokens, retry


def wheel_balances(conn, user_id, config, now=None):
    """Saldos de giros visiveis ao cliente (fonte: servidor)."""
    now = now or int(time.time())
    row = conn.execute("SELECT * FROM wheel_state WHERE user_id=?", (user_id,)).fetchone()
    if row is None or row["wheel_id"] != config.wheel_id:
        return config.free_max, config.ad_max
    state = _state_readonly(row, config, now)
    free, ad, _tokens, _retry = spin_availability(state, config, now)
    return free, ad


def _state_readonly(row, config, now):
    cycle = config.cycle_at(now)
    if row["cycle"] != cycle:
        return {"cycle": cycle, "free_used": 0, "ad_tokens": float(config.ad_max),
                "ad_updated": now, "last_spin": row["last_spin"]}
    return {"cycle": cycle, "free_used": int(row["free_used"] or 0),
            "ad_tokens": float(row["ad_tokens"] or 0), "ad_updated": int(row["ad_updated"] or now),
            "last_spin": row["last_spin"]}


# ------------------------------------------------------------------ autenticacao
def _json_object(raw):
    if not raw or not raw.strip().startswith("{"):
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def request_identity(backend):
    """Resolve o usuario da roleta sem registrar o conteudo do token."""
    conn = backend.db()
    header = (backend.request.headers.get("Authorization") or "").strip()
    body = backend.request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    for source in (body, body.get("User") if isinstance(body.get("User"), dict) else {}):
        header = header or ""
    auth = _json_object(header)
    candidates = []
    if auth is not None:
        if auth.get("Encrypted"):
            # Nao e possivel validar sem o segredo do cliente; recusa explicita.
            return None, "encrypted_auth_unsupported"
        nested = auth.get("User") if isinstance(auth.get("User"), dict) else {}
        for src in (auth, nested):
            for key in ("DeviceId", "deviceId", "StumbleId", "stumbleId"):
                value = src.get(key)
                if value:
                    candidates.append((key, str(value)))
            for key in ("Token", "token"):
                if src.get(key):
                    candidates.append(("token", str(src[key])))
    for key in ("DeviceId", "deviceId", "X-Device-Id"):
        value = body.get(key) or (backend.request.headers.get("X-Device-Id") if key == "X-Device-Id" else None)
        if value:
            candidates.append(("device", str(value)))
            break
    bearer_user = backend.bearer()
    if bearer_user:
        row = conn.execute("SELECT * FROM users WHERE id=?", (bearer_user["sub"],)).fetchone()
        if row is not None:
            return row, None
    device_id = None
    stumble_id = None
    token = None
    for kind, value in candidates:
        if kind in ("DeviceId", "deviceId", "device"):
            device_id = device_id or value
        elif kind in ("StumbleId", "stumbleId"):
            stumble_id = stumble_id or value
        elif kind == "token":
            token = token or value
    rows = []
    if device_id:
        rows = conn.execute("SELECT * FROM users WHERE device_id=?", (device_id,)).fetchall()
    if not rows and stumble_id:
        rows = [r for r in conn.execute("SELECT * FROM users WHERE provider='device'").fetchall()
                if backend._stumble_id(r["id"], r["device_id"] or "") == stumble_id.upper()]
    if not rows and token:
        rows = [r for r in conn.execute("SELECT * FROM users WHERE provider='device'").fetchall()
                if secrets.compare_digest(backend._legacy_token(r["id"], r["device_id"]), token)]
    if len(rows) == 1:
        row = rows[0]
        if stumble_id and backend._stumble_id(row["id"], row["device_id"] or "") != stumble_id.upper():
            return None, "identity_mismatch"
        return row, None
    return None, "unauthenticated"


def _error(message, http, code):
    from flask import jsonify
    return jsonify({"error": code, "errorCode": code, "errorMessage": message}), http


def _idempotency_key(request):
    for header in IDEMPOTENCY_HEADERS:
        value = (request.headers.get(header) or "").strip()
        if value:
            return value[:200]
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        for field in IDEMPOTENCY_BODY_FIELDS:
            value = body.get(field)
            if value not in (None, ""):
                return str(value)[:200]
    return None


def _requested_item(backend):
    request = backend.request
    body = request.get_json(silent=True)
    sources = [body if isinstance(body, dict) else {}, request.args.to_dict()]
    for source in sources:
        for field in ITEM_FIELD_NAMES:
            value = source.get(field)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


# ------------------------------------------------------------------ rota
def register(app, backend, shared_path):
    """Registra as rotas de giro no app de origem (allowlist em revs_login)."""
    from flask import Response

    def _spin():
        request = backend.request
        if not backend.LOGIN_ONLY:
            return _error("Rotina de roleta disponivel apenas no servico Login.", 404, "login_only")
        config = load_config(shared_path)
        row, failure = request_identity(backend)
        if row is None:
            backend.app.logger.info("wheel spin rejected path=%s reason=%s", request.path, failure)
            return _error("Autenticacao obrigatoria para girar a roleta.", 401, "invalid_auth")
        requested = _requested_item(backend)
        item_name, item = config.item(requested) if requested else config.item()
        if item is None:
            backend.app.logger.info("wheel spin unknown item user=%s", row["id"])
            return _error("Item de roleta desconhecido.", 404, "ITEM_NOT_FOUND")
        pool = config.pool(item)
        if not pool:
            return _error("Roleta sem recompensas validas configuradas.", 503, "SPIN_NOT_CONFIGURED")
        key = _idempotency_key(request)
        request_hash = hashlib.sha256(
            (request.method + "|" + request.path + "|" + item_name + "|"
             + (request.get_data(cache=True, as_text=True) or "")).encode()).hexdigest()

        conn = backend.db()
        now = int(time.time())
        tx_id = uuid_like()
        device_id = row["device_id"] or ""
        try:
            conn.execute("BEGIN IMMEDIATE")
            if key:
                previous = conn.execute("SELECT * FROM wheel_spins WHERE idempotency_key=?",
                                        (key,)).fetchone()
                if previous is not None:
                    conn.rollback()
                    if previous["user_id"] != row["id"]:
                        return _error("Chave de transacao ja utilizada.", 409, "IDEMPOTENCY_CONFLICT")
                    return _spin_response(backend, row, device_id, previous, replay=True)
            state = _state(conn, row["id"], config, now)
            free, ad, tokens, retry = spin_availability(state, config, now)
            if free <= 0 and ad <= 0:
                conn.rollback()
                if retry:
                    payload, status = _error("Aguarde o tempo do anuncio para girar novamente.", 429,
                                             "AD_SPIN_COOLDOWN")
                    payload.headers["Retry-After"] = str(retry)
                    return payload, status
                return _error("Nenhum giro disponivel.", 402, "NO_SPINS_AVAILABLE")
            if free > 0:
                spin_type, currency = "FreeSpins", "default_free_spins"
                state["free_used"] = config.free_max - (free - 1)
            else:
                spin_type, currency = "AdSpins", "default_free_ad_spins"
                new_tokens = tokens - 1
                state["ad_tokens"] = new_tokens
                state["ad_updated"] = now - int((new_tokens - int(new_tokens)) * config.ad_cooldown) \
                    if new_tokens < 1 else now
            reward = pick_reward(pool)
            reward_type = str(reward.get("type") or "").upper()
            info = str(reward.get("typeInfo"))
            amount = max(1, int(reward.get("min") or 1)) if reward_type == "CURRENCY" else 1
            dup_currency, dup_amount = None, 0
            if reward_type == "CURRENCY":
                add_currency(conn, row["id"], info, amount, "wheel_reward", tx_id)
            else:
                owned = conn.execute("SELECT 1 FROM user_items WHERE user_id=? AND item_type=? AND item_id=?",
                                     (row["id"], reward_type, info)).fetchone()
                if owned:
                    dup_currency, dup_amount = config.duplicate_value(reward_type, info)
                    add_currency(conn, row["id"], dup_currency, dup_amount, "wheel_duplicate", tx_id)
                else:
                    conn.execute("INSERT INTO user_items(user_id,item_type,item_id,source,acquired_at) VALUES (?,?,?,?,?)",
                                 (row["id"], reward_type, info, "wheel", now_iso()))
            conn.execute("UPDATE wheel_state SET cycle=?, free_used=?, ad_tokens=?, ad_updated=?, last_spin=?, updated_at=? "
                         "WHERE user_id=?",
                         (state["cycle"], state["free_used"], state["ad_tokens"], state["ad_updated"],
                          now_iso(), now_iso(), row["id"]))
            conn.execute("""INSERT INTO wheel_spins(tx_id,user_id,wheel_id,item_id,spin_type,cost,currency,drop_group,
                reward_type,reward_type_info,reward_amount,duplicate_currency,duplicate_amount,idempotency_key,
                request_hash,response,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (tx_id, row["id"], config.wheel_id, item_name, spin_type, 1, currency,
                          str(reward.get("dropGroup")), reward_type, info, amount, dup_currency, dup_amount,
                          key, request_hash, None, now_iso()))
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            backend.app.logger.error("wheel spin failed user=%s error=%s", row["id"], type(exc).__name__)
            return _error("Falha ao processar o giro.", 500, "INTERNAL_SERVER_ERROR")
        backend.app.logger.info("wheel spin ok user=%s item=%s spin=%s tx=%s", row["id"], item_name,
                                spin_type, tx_id)
        spin = conn.execute("SELECT * FROM wheel_spins WHERE tx_id=?", (tx_id,)).fetchone()
        return _spin_response(backend, row, device_id, spin, replay=False)

    def _spin_response(backend_, row, device_id, spin, replay):
        conn = backend_.db()
        reward = spin_reward(spin)
        user = backend_.legacy_user(row, device_id, rewards=[reward])
        body = {"success": True, "spinType": spin["spin_type"], "SpinType": spin["spin_type"],
                "transactionId": spin["tx_id"], "TransactionId": spin["tx_id"],
                "replayed": bool(replay),
                "reward": camel_reward(reward), "rewards": [camel_reward(reward)],
                "User": user}
        backend_.app.logger.info("wheel response user=%s spin=%s replay=%s", row["id"],
                                 spin["spin_type"], bool(replay))
        return Response(json.dumps(body, separators=(",", ":")), mimetype="application/json")

    def _purchase_drop(category, count):
        """GET /economy/purchasedrop/<categoria>/<quantidade> (botoes da Loja).

        O preco vem da tabela SkinDrops e e cobrado em gemas. Na categoria
        EPIC, cada resultado respeita GeneralSettings.DropSettings.Purchases:
        88% EPIC, 11% LEGENDARY e 1% SPECIAL no Shared atual. A categoria
        SPECIAL usa apenas skins com assets compativeis com o APK 0.46.
        Duplicadas viram dust conforme DuplicateSkinRewards.
        """
        if not backend.LOGIN_ONLY:
            return _error("Rotina de compra disponivel apenas no servico Login.", 404, "login_only")
        config = load_config(shared_path)
        row, failure = request_identity(backend)
        if row is None:
            backend.app.logger.info("purchasedrop rejected category=%s reason=%s", category, failure)
            return _error("Autenticacao obrigatoria para comprar.", 401, "invalid_auth")
        rarity = str(category or "").strip().upper()
        if rarity == "LEGANDARY":
            rarity = "LEGENDARY"
        elif rarity == "MYTHICAL":
            rarity = "MYTHIC"
        pool = config.skins_by_rarity.get(rarity) or []
        price_each = config.drop_prices.get(rarity)
        if not pool or price_each is None:
            backend.app.logger.info("purchasedrop unknown category=%s", category)
            return _error("Categoria de drop desconhecida.", 404, "DROP_NOT_FOUND")
        try:
            quantity = max(1, min(10, int(count or 1)))
        except (TypeError, ValueError):
            return _error("Quantidade invalida.", 400, "INVALID_COUNT")
        total_cost = price_each * quantity
        conn = backend.db()
        tx_id = uuid_like()
        device_id = row["device_id"] or ""
        try:
            conn.execute("BEGIN IMMEDIATE")
            wallet = conn.execute("SELECT amount FROM wallets WHERE user_id=? AND currency='gems'",
                                  (row["id"],)).fetchone()
            gems = int(wallet["amount"] or 0) if wallet else 0
            if gems < total_cost:
                conn.rollback()
                return _error("Gemas insuficientes.", 402, "INSUFFICIENT_GEMS")
            if total_cost:
                add_currency(conn, row["id"], "gems", -total_cost, "drop_purchase", tx_id)
            rewards = []
            for _ in range(quantity):
                drop_group, reward_pool = (config.store_drop_pool(rarity) if rarity == "EPIC"
                                           else (rarity.lower(), pool))
                if not reward_pool:
                    conn.rollback()
                    return _error("Tabela de premios da loja sem recompensas validas.", 503,
                                  "DROP_NOT_CONFIGURED")
                owned_rows = conn.execute(
                    "SELECT item_id FROM user_items WHERE user_id=? AND item_type='SKIN'",
                    (row["id"],)).fetchall()
                owned = {r["item_id"] for r in owned_rows}
                unowned = [s for s in reward_pool if s not in owned]
                candidates = unowned or reward_pool
                skin_id = candidates[secrets.randbelow(len(candidates))]
                reward_rarity = config.skin_rarity.get(skin_id, rarity)
                # Upgrade de raridade: como no jogo oficial, skin repetida
                # pode virar a raridade seguinte (SkinUpgradePercent).
                if skin_id in owned and config.upgrade_percent > 0 \
                        and secrets.randbelow(1000000) / 1000000.0 < config.upgrade_percent:
                    upgraded = _next_rarity(config, reward_rarity)
                    if upgraded and config.skins_by_rarity.get(upgraded):
                        up_pool = config.skins_by_rarity[upgraded]
                        up_candidates = [s for s in up_pool if s not in owned] or up_pool
                        skin_id = up_candidates[secrets.randbelow(len(up_candidates))]
                        reward_rarity = upgraded
                        drop_group = upgraded.lower()
                dup_currency, dup_amount = None, 0
                if skin_id in owned:
                    dup_currency, dup_amount = config.duplicate_value("SKIN", skin_id)
                    add_currency(conn, row["id"], dup_currency, dup_amount, "drop_duplicate", tx_id)
                else:
                    conn.execute("INSERT OR IGNORE INTO user_items(user_id,item_type,item_id,source,acquired_at) "
                                 "VALUES (?,?,?,?,?)",
                                 (row["id"], "SKIN", skin_id, "drop_purchase", now_iso()))
                rewards.append({
                    # BackendReward do APK (enum RewardType SKIN=1);
                    # extras mantidos para compatibilidade.
                    "Type": 1,
                    "TypeInfo": skin_id,
                    "Source": drop_group,
                    "Amount": 1,
                    "Image": "",
                    "duplicate": int(dup_amount or 0) > 0,
                    "duplicateValue": int(dup_amount or 0),
                    "Amount": 1,
                    "DuplicateCurrency": dup_currency,
                    "DuplicateCurrencyAmount": int(dup_amount or 0),
                    "NestedRewards": [],
                    "DropGroup": drop_group,
                    "TransactionId": tx_id,
                    "SpinType": "PurchaseDrop",
                })
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            backend.app.logger.error("purchasedrop failed user=%s error=%s", row["id"], type(exc).__name__,
                                     exc_info=True)
            return _error("Falha ao processar a compra.", 500, "INTERNAL_SERVER_ERROR")
        backend.app.logger.info("purchasedrop ok user=%s category=%s count=%s cost=%s tx=%s",
                                row["id"], rarity, quantity, total_cost, tx_id)
        user = backend.legacy_user(row, device_id, rewards=rewards)
        body = {"success": True, "transactionId": tx_id, "TransactionId": tx_id,
                "category": rarity, "count": quantity, "cost": total_cost,
                "reward": camel_reward(rewards[0]), "rewards": [camel_reward(r) for r in rewards],
                "User": user}
        return Response(json.dumps(body, separators=(",", ":")), mimetype="application/json")

    for rule in ("/economy/purchaseluckyspinwheel", "/economy/purchaseluckyspin", "/economy/luckyspin"):
        app.add_url_rule(rule, endpoint=f"wheel_spin_{rule.rsplit('/', 1)[-1]}", view_func=_spin,
                         methods=["GET", "POST"])
    app.add_url_rule("/economy/purchasedrop/<string:category>/<int:count>",
                     endpoint="wheel_purchasedrop", view_func=_purchase_drop,
                     methods=["GET", "POST"])
    app.add_url_rule("/economy/purchasedrop/<string:category>",
                     endpoint="wheel_purchasedrop_one", view_func=_purchase_drop,
                     methods=["GET", "POST"], defaults={"count": 1})


def uuid_like():
    return "ws_" + secrets.token_hex(12)


RARITY_ORDER = ("COMMON", "UNCOMMON", "RARE", "EPIC", "LEGENDARY", "MYTHIC", "SPECIAL")


def _next_rarity(config, rarity):
    rarity = str(rarity or "").upper()
    if rarity not in RARITY_ORDER:
        return None
    idx = RARITY_ORDER.index(rarity)
    for nxt in RARITY_ORDER[idx + 1:]:
        if config.skins_by_rarity.get(nxt):
            return nxt
    return None


def pick_reward(pool):
    total = sum(float(r["chance"]) for r in pool)
    roll = secrets.SystemRandom().random() * total
    upto = 0.0
    for reward in pool:
        upto += float(reward["chance"])
        if roll < upto:
            return reward
    return pool[-1]


def spin_reward(spin):
    # Contrato real do APK 0.46 (dump.cs BackendReward, TypeDefIndex 11929):
    # campos Type (enum RewardType: CURRENCY=0, SKIN=1, ANIMATION=2,
    # EMOTE=3, FOOTSTEPS=4), TypeInfo, Source, Amount, Image,
    # duplicate (bool) e duplicateValue (int). A animacao da roleta
    # (LuckySpinHelper.CreateItems/SpinViewController.ParseReward) le
    # ESTE formato de User.Rewards; o formato antigo com strings
    # "SKIN"/"CURRENCY" e chaves extras nao casava com o enum e a tela
    # de giro ficava vazia/parada. As chaves extras sao mantidas para
    # nao quebrar nada que ja funcionava.
    dup_amount = int(spin["duplicate_amount"] or 0)
    return {
        "Type": _reward_type_code(spin["reward_type"]),
        "TypeInfo": spin["reward_type_info"],
        "Source": spin["drop_group"],
        "Amount": int(spin["reward_amount"]),
        "Image": "",
        "duplicate": dup_amount > 0,
        "duplicateValue": dup_amount,
        # --- extras (compatibilidade com testes/contrato antigo) ---
        "Amount": int(spin["reward_amount"]),
        "DuplicateCurrency": spin["duplicate_currency"],
        "DuplicateCurrencyAmount": dup_amount,
        "NestedRewards": [],
        "DropGroup": spin["drop_group"],
        "TransactionId": spin["tx_id"],
        "SpinType": spin["spin_type"],
    }


REWARD_TYPE_CODES = {"CURRENCY": 0, "SKIN": 1, "ANIMATION": 2, "EMOTE": 3,
                     "FOOTSTEPS": 4, "PASSTOKENS": 5, "XP": 6, "TROPHIES": 7,
                     "CROWNS": 8}


def _reward_type_code(rtype):
    # Aceita a string do Shared ("SKIN") e o numero ja convertido (1).
    if isinstance(rtype, bool):
        return 0
    if isinstance(rtype, int):
        return rtype
    code = REWARD_TYPE_CODES.get(str(rtype or "").upper())
    return 0 if code is None else code


def camel_reward(reward):
    # Espelho camelCase do BackendReward (Type->type como numero do enum,
    # duplicate/duplicateValue), mais os extras antigos.
    return {"type": _reward_type_code(reward.get("Type")),
            "typeInfo": reward.get("TypeInfo"), "source": reward.get("Source"),
            "amount": int(reward.get("Amount") or 0), "image": reward.get("Image") or "",
            "duplicate": bool(reward.get("duplicate")),
            "duplicateValue": int(reward.get("duplicateValue") or 0),
            "duplicateCurrency": reward.get("DuplicateCurrency"),
            "duplicateCurrencyAmount": int(reward.get("DuplicateCurrencyAmount") or 0),
            "nestedRewards": [], "sourceType": "UNKNOWN",
            "dropGroup": reward.get("DropGroup"), "transactionId": reward.get("TransactionId"),
            "spinType": reward.get("SpinType")}


def latest_spin_time(conn, user_id):
    row = conn.execute("SELECT last_spin FROM wheel_state WHERE user_id=?", (user_id,)).fetchone()
    return row["last_spin"] if row else None


_UNUSED = re  # mantido para compatibilidade de import

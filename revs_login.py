"""Login-only Flask application for the StumbleNEX 0.46 client.

The existing Render host is intentionally retained so the unchanged client URL
continues to work. Routes are reused from app.py to preserve the established
wire contract, while the public surface is explicitly allow-listed here.
"""
from flask import Flask, g, jsonify, Response, request

LOGIN_ROUTE_RULES = frozenset({
    "/hash",
    "/Shared.json",
    "/shared/<int:config_version>/<locale>",
    "/api/v1/ping",
    "/api/v1/userLogin",
    "/api/v1/userLoginExternal",
    "/api/v1/userConnect",
    "/api/v1/refreshAccessToken",
    "/api/v1/userGet",
    "/api/v1/userChangeNick",
    "/api/v1/userReport",
    "/user/login",
    "/user/inventory/selection",
    "/usersettings",
    "/social/interactions",
    "/news/getall",
    "/game-events/join",
    "/game-events/join/",
    "/user/update",
    "/oauth2/auth",
    # Custom Auth do Photon: a URL do painel e unica. Se ela apontar para
    # este servico de login e a rota nao existir aqui, o Photon responde
    # erro e o jogo cai na tela de desconectado ao criar sala/partida.
    # A validacao e stateless (assinatura HS256 + expiracao), sem banco.
    "/photon/auth",
    "/login",
    "/debug/photon-auth",
    # Roleta (Lucky Spin Wheel): giros pelo servico Login com persistencia
    # atomica. O Backbone nao expoe economia/roleta.
    "/economy/purchaseluckyspinwheel",
    "/economy/purchaseluckyspin",
    "/economy/luckyspin",
    # Botoes VISUAL COMUM/RARO/... da Loja (GET purchasedrop/<raridade>/<qtd>):
    # sem esta rota o toque voltava "Erro!" (404) no cliente.
    "/economy/purchasedrop/<string:category>/<int:count>",
    "/economy/purchasedrop/<string:category>",
    # Lobby/rodada em volta da partida Photon (match.py): o cliente 0.46
    # consulta estas rotas antes/depois da partida. Sem elas, os mapas da
    # lobby nao aparecem (thumbnails/playcount) e a rodada nao fecha.
    "/onlinecheck",
    "/matchmaking/filter",
    "/matchmaking/filter/",
    "/discoverability/interactions",
    "/discoverability/interactions/",
    "/playcount",
    "/bots",
    "/bots/",
    "/user/config",
    "/feature-flags",
    "/user/news",
    "/missions",
    "/highscore/<string:kind>/list",
    "/highscore/<string:kind>/list/",
    "/round/check",
    "/game-events/me",
    "/usersettings/photonregion",
    "/user-equipped-cosmetics/update",
    "/user/terms-of-service",
    "/user/age",
    "/round/finish/<int:round>",
    "/round/finishv2/<int:round>",
    "/round/finish/v3",
    "/round/finish/v3/",
    "/round/finish/v3/<int:round>",
    "/round/finish/v4",
    "/round/finish/v4/",
    "/round/finish/v4/<int:round>",
    "/round/finish/v4/<int:round>/",
    "/round/eventfinish/v3",
    "/round/eventfinish/v3/<int:round>",
    "/round/eventfinish/v3/<string:region>/<string:appid>/<string:jwt>/<string:event_id>",
    "/round/eventfinish/v4",
    "/round/eventfinish/v4/",
    "/round/eventfinish/v4/<int:round>",
    "/round/eventfinish/v4/<int:round>/",
    "/round/customroundfinish",
    "/round/customroundfinish/",
    "/round/customroundfinish/<path:rest>",
    "/debug/requests",
    # APIs de torneio/sessão entram pelo Login e são encaminhadas à Backbone.
    "/api/v2/tournamentGetList",
    "/api/v2/tournamentGetData",
    "/api/v1/tournamentGetScores",
    "/api/v1/tournamentGetMatches",
    "/api/v1/tournamentGetMatchesByIds",
    "/api/v1/tournamentMatchGetGameSessions",
    "/api/v1/tournamentSignup",
    "/api/v1/tournamentProcessInvite",
    "/api/v2/tournamentPartyCreateInvite",
    "/api/v1/tournamentPartyAcceptInvite",
    "/api/v1/tournamentPartyCreateCode",
    "/api/v1/tournamentPartyJoinByCode",
    "/api/v1/tournamentPartyRemoveUser",
    "/api/v1/gameSessionCreate",
    "/api/v1/gameSessionSetResult",
})

PROXY_ROUTE_RULES = frozenset(rule for rule in LOGIN_ROUTE_RULES
                               if "tournament" in rule or "gameSession" in rule)


def create_revs_app(source_app):
    """Build a Revs-only app by reusing vetted login handlers from app.py."""
    revs = Flask("Revs", static_folder=None)
    proxy_handler = getattr(__import__("app"), "proxy_tournament_request")
    maintenance_check = getattr(__import__("app"), "_maintenance_enabled")

    @revs.before_request
    def maintenance_gate():
        if request.path in ("/", "/health", "/internal/maintenance-state"):
            return None
        if maintenance_check():
            return Response("MAINTENANCE", status=200, mimetype="text/plain")
        return None

    # Diagnostico de chamadas do cliente (/debug/requests): registrado no app
    # Revs tambem, porque ele e uma instancia Flask propria.
    from match import after_request as _match_after_request
    revs.after_request(_match_after_request)

    @revs.teardown_appcontext
    def close_revs_db(_error=None):
        if hasattr(g, "_db"):
            g._db.close()

    @revs.get("/")
    def revs_status():
        return jsonify({"status": "ONLINE", "service": "Revs", "version": "0.46-login"})

    @revs.get("/health")
    def revs_health():
        exposed = []
        for rule in revs.url_map.iter_rules():
            methods = sorted(rule.methods - {"HEAD", "OPTIONS"})
            if methods:
                exposed.extend(f"{method} {rule.rule}" for method in methods)
        return jsonify({"ok": True, "service": "Revs", "mode": "login-only", "routes": sorted(exposed)})

    for index, rule in enumerate(source_app.url_map.iter_rules()):
        if rule.rule not in LOGIN_ROUTE_RULES:
            continue
        methods = sorted(rule.methods - {"HEAD", "OPTIONS"})
        if not methods:
            continue
        view_func = (proxy_handler
                     if rule.rule in PROXY_ROUTE_RULES
                     else source_app.view_functions[rule.endpoint])
        revs.add_url_rule(
            rule.rule,
            endpoint=f"revs_{rule.endpoint}_{index}",
            view_func=view_func,
            methods=methods,
            defaults=rule.defaults,
            strict_slashes=rule.strict_slashes,
        )

    return revs

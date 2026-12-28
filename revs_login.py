"""Login-only Flask application for the Stumble Past 0.46 client.

The existing Render host is intentionally retained so the unchanged client URL
continues to work. Routes are reused from app.py to preserve the established
wire contract, while the public surface is explicitly allow-listed here.
"""
from flask import Flask, g, jsonify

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
})


def create_revs_app(source_app):
    """Build a Revs-only app by reusing vetted login handlers from app.py."""
    revs = Flask("Revs", static_folder=None)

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
        revs.add_url_rule(
            rule.rule,
            endpoint=f"revs_{rule.endpoint}_{index}",
            view_func=source_app.view_functions[rule.endpoint],
            methods=methods,
            defaults=rule.defaults,
            strict_slashes=rule.strict_slashes,
        )

    return revs

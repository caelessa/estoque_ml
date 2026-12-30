"""Integração inicial: consultas, nunca movimentação de estoque."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cryptography.fernet import Fernet, InvalidToken
from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

API = "https://api.mercadolibre.com"
AUTH = "https://auth.mercadolivre.com.br/authorization"
DEFAULT_ORIGIN = "https://estoque-ml-wev3.onrender.com"
bp = Blueprint("ml", __name__, url_prefix="/ml")
_db = None
_cfg = {}
_attempts = deque()
_attempt_lock = Lock()
ITEM_ID = re.compile(r"^MLB\d+$")
KNOWN_NON_FULL = {"drop_off", "cross_docking", "xd_drop_off", "self_service"}
PAGE_ORDERS = 10
PAGE_ITEMS = 50


class MLFailure(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(path, token=None, params=None, form=None):
    # Caminhos são construídos exclusivamente pelo servidor.
    if not path.startswith("/") or path.startswith("//"):
        raise MLFailure("Recurso inválido.")
    url = API + path + (("?" + urlencode(params)) if params else "")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = None
    if form is not None:
        body = urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        with build_opener(NoRedirect()).open(Request(url, data=body, headers=headers), timeout=8) as res:
            raw = res.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise MLFailure("Resposta muito extensa. Consulte uma página menor.")
            return json.loads(raw)
    except HTTPError as exc:
        # Não exibir payload, URL, token ou credenciais.
        raise MLFailure(f"Mercado Livre respondeu HTTP {exc.code}. Verifique a autorização e as permissões.") from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise MLFailure("Não foi possível consultar o Mercado Livre. Tente novamente.") from None


def _cipher():
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(
        ("gutos-ml-token-v1:" + _cfg["token_key"]).encode()).digest()))


def _encrypt(value):
    return _cipher().encrypt(value.encode()).decode()


def _decrypt(value):
    try:
        return _cipher().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError, AttributeError):
        raise MLFailure("Não foi possível ler a autorização salva. Verifique ML_TOKEN_KEY.") from None


def _csrf():
    if not session.get("csrf"):
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def _check_csrf():
    actual = request.form.get("csrf", "")
    expected = session.get("csrf", "")
    if not expected or not hmac.compare_digest(actual, expected):
        abort(403)


def _origin_of(value):
    p = urlsplit(value)
    return f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else ""


def setup(app, get_conn):
    global _db, _cfg
    _db = get_conn
    origin = os.environ.get("APP_PUBLIC_URL", DEFAULT_ORIGIN).rstrip("/")
    secret = os.environ.get("SECRET_KEY", "")
    password = os.environ.get("APP_ADMIN_PASSWORD", "")
    key = os.environ.get("ML_TOKEN_KEY", "")
    _cfg = {
        "origin": origin,
        "auth_ready": len(secret) >= 32 and len(password) >= 16,
        "password_hash": generate_password_hash(password) if len(password) >= 16 else "",
        "client_id": os.environ.get("ML_CLIENT_ID", ""),
        "client_secret": os.environ.get("ML_CLIENT_SECRET", ""),
        "redirect_uri": os.environ.get("ML_REDIRECT_URI", origin + "/ml/callback"),
        "expected_seller": os.environ.get("ML_EXPECTED_SELLER_ID", ""),
        "token_key": key,
    }
    # Nunca utilizar a chave de desenvolvimento do sistema anterior.
    app.secret_key = secret if len(secret) >= 32 else secrets.token_urlsafe(48)
    app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=timedelta(hours=8))
    app.jinja_env.globals["ml_csrf"] = _csrf
    app.register_blueprint(bp)

    @app.before_request
    def protect():
        if request.endpoint == "ml.health" or (request.path == "/" and request.method == "HEAD"):
            return None
        if not _cfg["auth_ready"]:
            return "Acesso indisponível: configure SECRET_KEY e APP_ADMIN_PASSWORD no Render.", 503
        # Protege também os formulários legados. Ausência ou divergência de
        # Origin/Referer em métodos mutáveis é rejeitada.
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin_header = request.headers.get("Origin")
            referer = request.headers.get("Referer", "")
            if (origin_header or _origin_of(referer)) != _cfg["origin"]:
                abort(403)
        if request.endpoint == "ml.login":
            return None
        if not session.get("admin"):
            return redirect(url_for("ml.login"))
        # A chave de sessão pode ser mantida enquanto a senha muda.
        version = _cfg["auth_version"]
        if not hmac.compare_digest(session.get("auth_version", ""), version):
            session.clear()
            return redirect(url_for("ml.login"))
        return None

    @app.after_request
    def secure_headers(resp):
        resp.headers["Cache-Control"] = "no-store"
        # same-origin preserva Referer para navegadores/formulários legados;
        # o callback OAuth redireciona sem renderizar links externos.
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        return resp

    _cfg["auth_version"] = hmac.new(app.secret_key.encode(), password.encode(), hashlib.sha256).hexdigest()


@bp.route("/health")
def health():
    return "", 200


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        _check_csrf()
        now = time.monotonic()
        with _attempt_lock:
            while _attempts and _attempts[0] < now - 60:
                _attempts.popleft()
            if len(_attempts) >= 12:
                return render_template("ml_login.html", error="Muitas tentativas. Aguarde um minuto."), 429
            _attempts.append(now)
        supplied = request.form.get("password", "")
        if len(supplied) <= 512 and check_password_hash(_cfg["password_hash"], supplied):
            session.clear()
            session.permanent = True
            session["admin"] = True
            session["auth_version"] = _cfg["auth_version"]
            return redirect(url_for("index"))
        return render_template("ml_login.html", error="Senha inválida."), 401
    return render_template("ml_login.html", error=None)


@bp.post("/sair")
def logout():
    _check_csrf()
    session.clear()
    return redirect(url_for("ml.login"))


def _ready():
    return (bool(_cfg["client_id"].isdigit() and _cfg["client_secret"])
            and len(_cfg["token_key"]) >= 32
            and _cfg["redirect_uri"] == _cfg["origin"] + "/ml/callback"
            and _cfg["origin"].startswith("https://"))


def _ensure_table():
    # Apenas tabela nova, separada das tabelas operacionais.
    with _db() as conn, conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ml_oauth_connection (
                singleton SMALLINT PRIMARY KEY CHECK (singleton=1),
                seller_id TEXT NOT NULL,
                access_enc TEXT NOT NULL,
                refresh_enc TEXT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)


def _snapshot():
    _ensure_table()
    with _db() as conn, conn.cursor() as cur:
        cur.execute("SELECT seller_id, expires_at, updated_at FROM ml_oauth_connection WHERE singleton=1")
        return cur.fetchone()


def _token_fields(payload):
    access = payload.get("access_token")
    refresh = payload.get("refresh_token")
    seller = str(payload.get("user_id", ""))
    try:
        expires = int(payload["expires_in"])
    except (TypeError, ValueError, KeyError):
        raise MLFailure("Resposta de autorização incompleta.") from None
    if not access or not refresh or not seller.isdigit() or expires <= 0:
        raise MLFailure("Resposta de autorização incompleta.")
    if _cfg["expected_seller"] and seller != _cfg["expected_seller"]:
        raise MLFailure("Conta autorizada diferente do vendedor configurado.")
    return seller, _encrypt(access), _encrypt(refresh), datetime.now(timezone.utc) + timedelta(seconds=expires)


def _exchange(**data):
    return _http("/oauth/token", form={"client_id": _cfg["client_id"],
                 "client_secret": _cfg["client_secret"], **data})


def _valid_token():
    _ensure_table()
    # O bloqueio serializa a renovação, pois o refresh token é de uso único.
    with _db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM ml_oauth_connection WHERE singleton=1 FOR UPDATE")
        row = cur.fetchone()
        if not row:
            raise MLFailure("Conecte a conta antes da consulta.")
        if _cfg["expected_seller"] and row["seller_id"] != _cfg["expected_seller"]:
            raise MLFailure("Vendedor conectado diferente do configurado.")
        if row["expires_at"] > datetime.now(timezone.utc) + timedelta(minutes=5):
            return row["seller_id"], _decrypt(row["access_enc"])
        refreshed = _exchange(grant_type="refresh_token", refresh_token=_decrypt(row["refresh_enc"]))
        fields = _token_fields(refreshed)
        if fields[0] != row["seller_id"]:
            raise MLFailure("A renovação retornou uma conta diferente.")
        cur.execute("""UPDATE ml_oauth_connection SET seller_id=%s,access_enc=%s,
                     refresh_enc=%s,expires_at=%s,updated_at=NOW() WHERE singleton=1""", fields)
        return fields[0], _decrypt(fields[1])


@bp.get("/")
def panel():
    connection = None
    if _ready():
        try:
            connection = _snapshot()
        except Exception:
            flash("Não foi possível consultar a configuração da integração.", "danger")
    return render_template("ml_panel.html", configured=_ready(), connection=connection)


@bp.post("/conectar")
def connect():
    _check_csrf()
    if not _ready():
        flash("Configure as credenciais da aplicação no Render.", "warning")
        return redirect(url_for("ml.panel"))
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    session["oauth"] = {"state": state, "verifier": _encrypt(verifier), "started": int(time.time())}
    return redirect(AUTH + "?" + urlencode({"response_type": "code", "client_id": _cfg["client_id"],
                    "redirect_uri": _cfg["redirect_uri"], "state": state,
                    "code_challenge": challenge, "code_challenge_method": "S256"}))


@bp.get("/callback")
def callback():
    pending = session.pop("oauth", None)
    returned = request.args.get("state", "")
    code = request.args.get("code", "")
    if (not _ready() or not pending or not returned or not hmac.compare_digest(pending["state"], returned)
            or not (0 <= int(time.time()) - pending["started"] <= 600)
            or not code or request.args.get("error")):
        flash("Autorização inválida, cancelada ou expirada. Inicie novamente.", "warning")
        return redirect(url_for("ml.panel"))
    try:
        _ensure_table()
        with _db() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(541902771)")
            cur.execute("SELECT seller_id FROM ml_oauth_connection WHERE singleton=1 FOR UPDATE")
            previous = cur.fetchone()
            payload = _exchange(grant_type="authorization_code", code=code,
                                redirect_uri=_cfg["redirect_uri"], code_verifier=_decrypt(pending["verifier"]))
            fields = _token_fields(payload)
            if previous and previous["seller_id"] != fields[0]:
                raise MLFailure("A conta retornada não é a mesma já vinculada.")
            cur.execute("""INSERT INTO ml_oauth_connection(singleton,seller_id,access_enc,refresh_enc,expires_at)
                         VALUES(1,%s,%s,%s,%s) ON CONFLICT(singleton) DO UPDATE SET
                         seller_id=EXCLUDED.seller_id,access_enc=EXCLUDED.access_enc,
                         refresh_enc=EXCLUDED.refresh_enc,expires_at=EXCLUDED.expires_at,updated_at=NOW()""", fields)
        flash("Conta autorizada. Consultas disponíveis em modo de conferência.", "success")
    except MLFailure as exc:
        flash(str(exc), "danger")
    except Exception:
        flash("Não foi possível salvar a autorização. Tente novamente.", "danger")
    return redirect(url_for("ml.panel"))


def _page(size):
    return max(0, min(990, request.args.get("offset", 0, type=int) or 0)) // size * size


def _local_items(ids):
    if not ids:
        return {}
    with _db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT a.codigo_anuncio_ml,a.titulo,a.ativo,
            (SELECT COUNT(*) FROM composicao_anuncio c WHERE c.anuncio_id=a.id) AS componentes
            FROM anuncios_ml a WHERE a.codigo_anuncio_ml=ANY(%s)""", (ids,))
        return {r["codigo_anuncio_ml"]: r for r in cur.fetchall()}


@bp.get("/anuncios")
def listings():
    offset = _page(PAGE_ITEMS)
    try:
        seller, token = _valid_token()
        result = _http(f"/users/{seller}/items/search", token, {"limit": PAGE_ITEMS, "offset": offset})
        ids = [str(i) for i in result.get("results", []) if ITEM_ID.fullmatch(str(i))]
        locals_ = _local_items(ids)
        # Bulk atual; dados de quantidade do anúncio não são estoque interno.
        remote = {}
        for start in range(0, len(ids), 20):
            batch = _http("/items/bulk", token, {"ids": ",".join(ids[start:start+20]),
                                                "attributes": "body.id,body.title,body.status"})
            for entry in batch if isinstance(batch, list) else []:
                body = entry.get("body") or {}
                itemid = str(entry.get("id") or body.get("id", ""))
                if entry.get("status_code") == 200 and itemid in ids:
                    remote[itemid] = body
        rows = [{"codigo": i, "titulo": remote.get(i, {}).get("title", ""),
                 "status": remote.get(i, {}).get("status", "Não consultado"),
                 "local": locals_.get(i)} for i in ids]
        return render_template("ml_listings.html", rows=rows, offset=offset, size=PAGE_ITEMS,
                               total=int(result.get("paging", {}).get("total", len(rows))))
    except MLFailure as exc:
        flash(str(exc), "danger")
    except Exception:
        flash("Não foi possível comparar os anúncios.", "danger")
    return redirect(url_for("ml.panel"))


def classify_shipping(data):
    logistic = data.get("logistic_type") if isinstance(data, dict) else None
    if logistic == "fulfillment":
        return "Full"
    if logistic in KNOWN_NON_FULL:
        return "Não Full"
    return "Indeterminado"


def _existing_orders(numbers, ids):
    if not numbers or not ids:
        return set()
    with _db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT numero_venda,codigo_anuncio_ml FROM vendas_ml
            WHERE numero_venda=ANY(%s) AND codigo_anuncio_ml=ANY(%s)""", (numbers, ids))
        return {(str(r["numero_venda"]), r["codigo_anuncio_ml"]) for r in cur.fetchall()}


@bp.get("/vendas")
def orders():
    offset = _page(PAGE_ORDERS)
    try:
        seller, token = _valid_token()
        result = _http("/orders/search", token, {"seller": seller, "sort": "date_desc",
                                                "limit": PAGE_ORDERS, "offset": offset})
        raw = result.get("results", [])
        ids, numbers = set(), set()
        for order in raw:
            numbers.update(str(order[k]) for k in ("id", "pack_id") if order.get(k))
            for line in order.get("order_items", []):
                itemid = str(line.get("item", {}).get("id", ""))
                if ITEM_ID.fullmatch(itemid):
                    ids.add(itemid)
        locals_ = _local_items(list(ids))
        existing = _existing_orders(list(numbers), list(ids))
        rows, shipping_cache = [], {}
        for order in raw:
            oid = str(order.get("id", ""))
            pack = str(order.get("pack_id") or "")
            ship = str((order.get("shipping") or {}).get("id") or "")
            shipping = "Indeterminado"
            if ship.isdigit():
                if ship not in shipping_cache:
                    try:
                        shipping_cache[ship] = classify_shipping(_http("/shipments/" + ship, token))
                    except MLFailure:
                        shipping_cache[ship] = "Indeterminado"
                shipping = shipping_cache[ship]
            for line in order.get("order_items", []):
                item = line.get("item") or {}
                itemid = str(item.get("id", ""))
                local = locals_.get(itemid)
                match = (oid, itemid) in existing or (pack, itemid) in existing
                status = order.get("status", "")
                if match:
                    diagnostic = "Possível venda já importada"
                elif status != "paid":
                    diagnostic = "Revisar status; sem baixa"
                elif shipping == "Full":
                    diagnostic = "Full — sem baixa interna"
                elif shipping == "Indeterminado":
                    diagnostic = "Logística não confirmada"
                elif not local or not local["componentes"] or not local["ativo"]:
                    diagnostic = "Anúncio sem composição ativa"
                else:
                    diagnostic = "Candidato à conferência"
                rows.append({"pedido": oid, "pacote": pack, "codigo": itemid,
                             "titulo": item.get("title", ""), "qtd": line.get("quantity"),
                             "status": status, "logistica": shipping, "diagnostico": diagnostic})
        return render_template("ml_orders.html", rows=rows, offset=offset, size=PAGE_ORDERS,
                               total=int(result.get("paging", {}).get("total", len(raw))))
    except MLFailure as exc:
        flash(str(exc), "danger")
    except Exception:
        flash("Não foi possível comparar as vendas.", "danger")
    return redirect(url_for("ml.panel"))

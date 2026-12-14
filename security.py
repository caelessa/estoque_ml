"""Autenticação para uma única conta e uma instância Linux com vários workers."""
import fcntl
import hashlib
import os
import re
import secrets
import time
from datetime import timedelta
from pathlib import Path

from flask import abort, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash


def reserve_attempt(path):
    """Janela móvel global. Reserva antes do scrypt para limitar concorrência."""
    with path.open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        now = time.time()
        recent = [float(t) for t in stream if float(t) > now - 300]
        if len(recent) >= 5:
            return False
        stream.seek(0)
        stream.truncate()
        stream.writelines(f"{t}\n" for t in recent + [now])
        stream.flush()
        return True


def configure_security(app):
    username = os.environ["AUTH_USERNAME"].strip()
    password_hash = os.environ["AUTH_PASSWORD_HASH"]
    key = os.environ["SECRET_KEY"]
    if not username or len(key.strip()) < 32:
        raise RuntimeError("Configure AUTH_USERNAME e SECRET_KEY (mínimo 32 caracteres).")
    if not re.fullmatch(r"scrypt:32768:8:1\$[a-zA-Z0-9]{16}\$[a-f0-9]{128}", password_hash):
        raise RuntimeError("Gere AUTH_PASSWORD_HASH conforme o README.")
    version = hashlib.sha256(f"{username}:{password_hash}".encode()).hexdigest()
    app.config.update(
        SECRET_KEY=key,
        SESSION_COOKIE_NAME="__Host-estoque",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=32 * 1024 * 1024,
        LOGIN_ATTEMPTS=Path(app.instance_path) / "login-attempts",
    )
    Path(app.instance_path).mkdir(mode=0o700, exist_ok=True)

    @app.template_global()
    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    @app.before_request
    def protect():
        g.nonce = secrets.token_urlsafe(24)
        if request.endpoint not in {"login", "sobre"} and session.get("auth") != version:
            if request.path.startswith("/api/") or request.is_json:
                abort(401)
            return redirect(url_for("login"), code=303)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            token = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
            if not token or not secrets.compare_digest(token.encode(), session.get("csrf", "").encode()):
                abort(400, "Token inválido ou expirado. Recarregue a página.")

    @app.after_request
    def headers(response):
        response.headers.update({
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Strict-Transport-Security": "max-age=31536000",
            "Content-Security-Policy": (
                "default-src 'self'; base-uri 'none'; object-src 'none'; "
                "frame-ancestors 'none'; form-action 'self'; img-src 'self' data:; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                f"script-src 'nonce-{g.get('nonce', '')}'"
            ),
        })
        return response

    @app.get("/sobre")
    def sobre():
        return render_template("publico.html", login=False)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            return render_template("publico.html", login=True)
        if not reserve_attempt(app.config["LOGIN_ATTEMPTS"]):
            return "Limite de tentativas. Aguarde cinco minutos.", 429, {"Retry-After": "300"}
        password = request.form.get("password", "")
        valid = len(password) <= 1024 and check_password_hash(password_hash, password)
        if valid and secrets.compare_digest(request.form.get("username", "").encode(), username.encode()):
            session.clear()
            session.permanent = True
            session["auth"] = version
            return redirect(url_for("index"), code=303)
        return render_template("publico.html", login=True, error="Usuário ou senha inválidos."), 401

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"), code=303)

"""VoltFleet EV Service Center ERP — Main Flask Entry Point & Blueprint Registry."""

from __future__ import annotations

import hmac
import os
import secrets

from flask import Flask, abort, g, render_template, request, session

from core.auth import current_staff, get_sidebar_nav
from core.database import get_secret_key, release_pooled_connection
from modules.admin.routes import admin_bp
from modules.m1_procurement.routes import m1_bp
from modules.m2_inventory.routes import m2_bp
from modules.m3_packages.routes import m3_bp
from modules.m4_workorders.routes import m4_bp
from modules.m5_fleet.routes import m5_bp
from modules.m6_billing.routes import m6_bp


def generate_csrf_token() -> str:
    """Return or create a per-session CSRF token."""
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def create_app(schema: str | None = None) -> Flask:
    """Application factory supporting isolated DB_SCHEMA and TEST_CONN injection."""
    app = Flask(__name__)
    app.secret_key = get_secret_key()
    app.config["DB_SCHEMA"] = schema
    app.config["TEST_CONN"] = None
    app.config["ALLOW_DEMO_RESET"] = os.environ.get("ALLOW_DEMO_RESET") == "1"
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get("FLASK_COOKIE_SECURE") == "1"

    @app.teardown_appcontext
    def close_request_db(_exc=None):
        req_conn = g.pop("_request_db_conn", None)
        req_schema = g.pop("_request_db_schema", None)
        if req_conn is not None:
            release_pooled_connection(req_conn, schema=req_schema)

    app.register_blueprint(admin_bp)
    app.register_blueprint(m1_bp)
    app.register_blueprint(m2_bp)
    app.register_blueprint(m3_bp)
    app.register_blueprint(m4_bp)
    app.register_blueprint(m5_bp)
    app.register_blueprint(m6_bp)

    @app.before_request
    def verify_csrf():
        if request.method != "POST":
            return
        enforce = (not app.config.get("TESTING")) or (
            request.headers.get("X-Enforce-CSRF") == "1"
        )
        if not enforce:
            return
        expected = session.get("_csrf_token") or ""
        submitted = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
        if not expected or not submitted or not hmac.compare_digest(expected, submitted):
            abort(403, description="Invalid or missing CSRF token.")

    @app.context_processor
    def inject_navigation():
        staff = current_staff()
        role = staff["role"] if staff else None
        return {
            "staff": staff,
            "sidebar_nav": get_sidebar_nav(role),
            "csrf_token": generate_csrf_token,
        }

    @app.errorhandler(403)
    def forbidden(err):
        is_csrf = getattr(err, "description", "") == "Invalid or missing CSRF token."
        return render_template("shared/403.html", required_roles=(), is_csrf=is_csrf), 403

    return app


if __name__ == "__main__":
    application = create_app()
    application.run(host="127.0.0.1", port=5000, debug=os.environ.get("FLASK_DEBUG") == "1")

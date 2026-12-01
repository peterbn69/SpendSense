import logging
from collections.abc import Mapping
from typing import Any, cast

from flask import Flask, Response, abort, render_template, request
from flask.logging import default_handler
from flask_login import current_user
from flask_wtf.csrf import CSRFError
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from app import models  # noqa: F401
from app.blueprints.auth import bp as auth_bp
from app.blueprints.dashboard import bp as dashboard_bp
from app.blueprints.expenses import bp as expenses_bp
from app.blueprints.public import bp as public_bp
from app.cli import register_commands
from app.config import get_config_class, settings_from_env, validate_settings
from app.extensions import csrf, db, limiter, login_manager, migrate
from app.formatting import register_filters
from app.services import auth

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# Every error page is errors/error.html: a heading, then one paragraph per remaining string.
ERROR_PAGES: dict[int, tuple[str, ...]] = {
    400: (
        "Request not accepted",
        "We couldn't understand that request, so nothing was changed. Please go back and try again.",
    ),
    403: ("Not allowed", "You don't have permission to do that."),
    404: ("Page not found", "We couldn't find that page. The link may be wrong, or the page may have moved."),
    405: ("That doesn't work here", "That page can't be used this way. Please use the links and buttons on the site."),
    413: ("That was too much", "That submission was too large to accept. Please shorten it and try again."),
    429: ("Too many attempts", "Please wait a minute, then try again."),
    500: ("Something went wrong", "Sorry, something went wrong on our side. Please try again in a moment."),
}
CSRF_ERROR_PAGE = (
    "This form has expired",
    "For your security, forms expire after a while or when you log in or out in another tab. Nothing was saved.",
    "Go back, reload the page, and try again.",
)
DEFAULT_ERROR_PAGE = ("Something went wrong", "That request didn't work. Please go back and try again.")

# Headers that cost nothing and close common holes
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    # Only this site's own files run or load. Styles also allow inline `style=` for the dashboard bar widths.
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
}


def create_app(config_name: str | None = None, overrides: Mapping[str, Any] | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_object(get_config_class(config_name))
    app.config.update(settings_from_env())
    if overrides:
        app.config.update(overrides)
    validate_settings(app.config)

    # Behind a proxy, take the client's address from X-Forwarded-For, so the rate limit and the logs
    # see each visitor rather than the proxy. Without a proxy, the header is ignored: anyone could fake it.
    if app.config["PROXY_COUNT"]:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=app.config["PROXY_COUNT"])

    _configure_logging(app)
    _init_extensions(app)
    _register_blueprints(app)
    _register_request_hooks(app)
    _register_error_handlers(app)
    register_commands(app)
    register_filters(app)
    return app


def _configure_logging(app: Flask) -> None:
    default_handler.setFormatter(logging.Formatter(LOG_FORMAT))
    app.logger.setLevel(str(app.config["LOG_LEVEL"]).upper())


def _init_extensions(app: Flask) -> None:
    db.init_app(app)
    migrate.init_app(app, db)
    csrf.init_app(app)
    limiter.init_app(app)
    login_manager.init_app(app)
    login_manager.user_loader(auth.load_user)


def _register_blueprints(app: Flask) -> None:
    app.register_blueprint(public_bp)
    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(dashboard_bp, url_prefix="/dashboard")
    app.register_blueprint(expenses_bp, url_prefix="/expenses")


def _register_request_hooks(app: Flask) -> None:
    @app.before_request
    def reject_nul_characters() -> None:
        # PostgreSQL text can't hold a NUL character, so such input would fail at the database as a 500.
        # No real form value contains one; refuse the request up front instead.
        # multi=True: every value of a repeated field, not only the first.
        for values in (request.args, request.form):
            for key, value in values.items(multi=True):
                if "\x00" in key or "\x00" in value:
                    abort(400)

    @app.after_request
    def add_security_headers(response: Response) -> Response:
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        # A logged-in page holds the user's spending: keep it out of the browser cache, so Back after
        # logging out can't show it. Static files stay cacheable.
        if request.endpoint != "static" and current_user.is_authenticated:
            response.headers["Cache-Control"] = "no-store"
        return response


ErrorResponse = tuple[str, int, list[tuple[str, str]]]


def _error_page(error: HTTPException, page: tuple[str, ...] | None = None) -> ErrorResponse:
    # Flask passes handlers only errors with a code; it returns redirects and codeless errors itself.
    code = cast(int, error.code)
    heading, *paragraphs = page or ERROR_PAGES.get(code, DEFAULT_ERROR_PAGE)
    # Keep the error's own headers (e.g. Allow on a 405), but not its plain-text Content-Type.
    headers = [(name, value) for name, value in error.get_headers() if name.lower() != "content-type"]
    return render_template("errors/error.html", heading=heading, paragraphs=paragraphs), code, headers


def _register_error_handlers(app: Flask) -> None:
    @app.errorhandler(400)
    def bad_request(error: HTTPException) -> ErrorResponse:
        if isinstance(error, CSRFError):
            app.logger.warning("Rejected %s %s: missing or expired CSRF token", request.method, request.path)
            return _error_page(error, CSRF_ERROR_PAGE)
        return _error_page(error)

    @app.errorhandler(HTTPException)
    def http_error(error: HTTPException) -> ErrorResponse:
        if error.code == 429:
            app.logger.warning("Rate limit hit: %s %s from %s", request.method, request.path, request.remote_addr)
        return _error_page(error)

    @app.errorhandler(500)
    def internal_error(error: HTTPException) -> ErrorResponse:
        # Flask has already logged the exception with its traceback.
        db.session.rollback()
        return _error_page(error)

"""M12: friendly error pages, every form fed bad input (never a 500), logging, production config, rate limit."""

import logging
import re
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal

import pytest
from flask import Flask, abort, request, request_started
from flask.testing import FlaskClient
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, select, text
from werkzeug.datastructures import MultiDict
from werkzeug.test import TestResponse

from app import create_app
from app.extensions import db as _db
from app.extensions import limiter
from app.models import User
from app.repositories import expenses as expenses_repo
from tests.conftest import PASSWORD, TEST_SETTINGS, _empty_g, csrf_token, login

TODAY = date(2026, 11, 21)

# Blank, negative, enormous, non-numeric and otherwise hostile values, fed to every field of every form.
BAD_VALUES = [
    "",
    "   ",
    "-1",
    "-0.01",
    "0",
    "1e309",
    "NaN",
    "-Infinity",
    "abc",
    "12,50",
    "１２",  # full-width digits
    "٣",  # Arabic-Indic digit
    "9" * 5000,
    "x" * 100_000,
    "<script>alert(1)</script>",
    "' OR 1=1 --",
    "😀" * 60,
    "\u202e\u200b",
    "2026-02-30",
    "9999-12-31",
]

FORMS: dict[str, tuple[str, dict[str, str]]] = {
    "register": (
        "/auth/register",
        {"email": "new@example.com", "password": "long enough pw", "confirm": "long enough pw"},
    ),
    "login": ("/auth/login", {"email": "a@example.com", "password": PASSWORD}),
    "expense": ("/expenses/new", {"amount": "12.50", "category": "dining", "spent_on": "2026-11-20", "note": "Lunch"}),
}


@pytest.fixture
def today(fake_today: Callable[[date], None]) -> date:
    fake_today(TODAY)
    return TODAY


def _post(client: FlaskClient, path: str, data: dict[str, str]) -> TestResponse:
    return client.post(path, data={**data, "csrf_token": csrf_token(client, path)})


# --- Every form, bad input: never a 500 ------------------------------------------------------------


@pytest.mark.parametrize("value", BAD_VALUES)
@pytest.mark.parametrize("form", ["register", "login"])
def test_auth_forms_never_fail(client: FlaskClient, user_a: User, form: str, value: str) -> None:
    path, valid = FORMS[form]
    for field in valid:
        assert _post(client, path, {**valid, field: value}).status_code < 500
    assert _post(client, path, {field: value for field in valid}).status_code < 500
    assert _post(client, path, {}).status_code < 500  # every field missing
    # None of it registered anyone or logged anyone in.
    assert _db.session.scalar(select(func.count()).select_from(User)) == 1
    assert client.get("/dashboard/").status_code == 302


@pytest.mark.parametrize("value", BAD_VALUES)
def test_expense_forms_never_fail(client: FlaskClient, user_a: User, today: date, value: str) -> None:
    login(client, "a@example.com")
    expense = expenses_repo.add(user_a.id, Decimal("5.00"), "other", TODAY, "")
    expenses_repo.db.session.commit()
    _, valid = FORMS["expense"]
    for path in ("/expenses/new", f"/expenses/{expense.id}/edit"):
        for field in valid:
            assert _post(client, path, {**valid, field: value}).status_code < 500
        assert _post(client, path, {field: value for field in valid}).status_code < 500
    assert client.get("/expenses/", query_string={"category": value}).status_code == 200
    assert client.get("/auth/login", query_string={"next": value}).status_code < 500


def test_bad_amounts_save_nothing(client: FlaskClient, user_a: User, today: date) -> None:
    login(client, "a@example.com")
    path, valid = FORMS["expense"]
    for value in BAD_VALUES:
        _post(client, path, {**valid, "amount": value})
    assert expenses_repo.count_for_user(user_a.id) == 0


@pytest.mark.parametrize("amount", ["１２", "٣", "12.５"])
def test_amount_accepts_ascii_digits_only(client: FlaskClient, user_a: User, today: date, amount: str) -> None:
    # Python's \\d matches any Unicode digit and Decimal reads them, but the browser hints only know 0-9.
    login(client, "a@example.com")
    path, valid = FORMS["expense"]
    response = _post(client, path, {**valid, "amount": amount})
    assert response.status_code == 200
    assert "Enter a number, like 12.50." in response.get_data(as_text=True)


def test_repeated_and_unexpected_fields_are_harmless(client: FlaskClient, user_a: User, today: date) -> None:
    login(client, "a@example.com")
    token = csrf_token(client, "/expenses/new")
    data = MultiDict(
        [
            ("amount", "1.00"),
            ("amount", "-5"),
            ("category", "dining"),
            ("spent_on", "2026-11-20"),
            ("user_id", "999"),
            ("id", "1"),
            ("csrf_token", token),
        ]
    )
    response = client.post("/expenses/new", data=data)
    assert response.status_code == 302
    (expense,) = expenses_repo.list_for_user(user_a.id)
    assert expense.user_id == user_a.id and expense.amount == Decimal("1.00")


@pytest.mark.parametrize("where", ["form", "query"])
def test_nul_character_is_a_400_not_a_500(client: FlaskClient, user_a: User, where: str) -> None:
    token = csrf_token(client, "/auth/login")
    if where == "form":
        response = client.post("/auth/login", data={"email": "a@exam\x00ple.com", "password": "x", "csrf_token": token})
    else:
        response = client.get("/auth/login", query_string={"next": "/da\x00sh"})
    assert response.status_code == 400
    assert "Request not accepted" in response.get_data(as_text=True)


@pytest.mark.parametrize("where", ["form", "query"])
def test_nul_character_in_a_repeated_field_is_a_400(client: FlaskClient, user_a: User, where: str) -> None:
    # Only the second value holds the NUL: every value of a repeated field is checked, not just the first.
    token = csrf_token(client, "/auth/login")
    pairs = [("next", "/dashboard/"), ("next", "/da\x00sh")]
    if where == "form":
        data = MultiDict([("email", "a@example.com"), ("password", "x"), ("csrf_token", token), *pairs])
        response = client.post("/auth/login", data=data)
    else:
        response = client.get("/auth/login", query_string=MultiDict(pairs))
    assert response.status_code == 400


def test_oversized_request_is_a_friendly_413(client: FlaskClient, db: SQLAlchemy) -> None:
    response = client.post("/auth/login", data={"email": "x" * (2 * 1024 * 1024)})
    assert response.status_code == 413
    assert "That was too much" in response.get_data(as_text=True)


# --- Friendly error pages --------------------------------------------------------------------------


def test_missing_csrf_token_page(client: FlaskClient, db: SQLAlchemy, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        response = client.post("/auth/login", data={"email": "a@example.com", "password": "x"})
    assert response.status_code == 400
    html = response.get_data(as_text=True)
    assert "This form has expired" in html
    assert "Nothing was saved" in html
    assert "<main" in html
    assert "missing or expired CSRF token" in caplog.text


@pytest.mark.parametrize("token", ["missing", "forged"])
@pytest.mark.parametrize("form", ["register", "login", "logout", "new", "edit", "delete"])
def test_every_post_needs_a_valid_csrf_token(
    client: FlaskClient, user_a: User, today: date, form: str, token: str
) -> None:
    expense = expenses_repo.add(user_a.id, Decimal("5.00"), "other", TODAY, "before")
    expenses_repo.db.session.commit()
    logged_in = form in ("logout", "new", "edit", "delete")
    if logged_in:
        login(client, "a@example.com")
    path, data = {
        "register": FORMS["register"],
        "login": FORMS["login"],
        "logout": ("/auth/logout", {}),
        "new": FORMS["expense"],
        "edit": (f"/expenses/{expense.id}/edit", {**FORMS["expense"][1], "note": "after"}),
        "delete": (f"/expenses/{expense.id}/delete", {}),
    }[form]
    if token == "forged":
        csrf_token(client, "/expenses/new" if logged_in else "/auth/login")  # the session holds a real token
        data = {**data, "csrf_token": "forged"}

    assert client.post(path, data=data).status_code == 400

    # Nothing happened: no new user, the expense untouched, and the login state as it was.
    _db.session.expire_all()
    assert _db.session.scalar(select(func.count()).select_from(User)) == 1
    assert [(e.amount, e.note) for e in expenses_repo.list_for_user(user_a.id)] == [(Decimal("5.00"), "before")]
    assert (client.get("/dashboard/").status_code == 200) is logged_in


def test_403_page(app: Flask) -> None:
    app.add_url_rule("/forbidden-test", "forbidden_test", lambda: abort(403))
    response = app.test_client().get("/forbidden-test")
    assert response.status_code == 403
    assert "Not allowed" in response.get_data(as_text=True)


def test_405_page(client: FlaskClient, db: SQLAlchemy) -> None:
    response = client.get("/auth/logout")  # logout is POST only
    assert response.status_code == 405
    html = response.get_data(as_text=True)
    assert "That doesn&#39;t work here" in html
    assert "<main" in html
    assert response.headers["Allow"]


def test_security_headers(client: FlaskClient, db: SQLAlchemy) -> None:
    for path in ("/", "/nope", "/static/css/style.css"):
        response = client.get(path)
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "same-origin"
        assert "default-src 'self'" in response.headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
        response.close()


def test_pages_have_no_inline_scripts_for_the_policy_to_block(client: FlaskClient, user_a: User) -> None:
    # The policy runs only script files from this site, so no page may rely on an inline script or handler.
    pages = ["/", "/auth/login", "/auth/register"]
    login(client, "a@example.com")
    expense = expenses_repo.add(user_a.id, Decimal("5.00"), "other", date(2026, 1, 5), "")
    expenses_repo.db.session.commit()
    pages += ["/dashboard/", "/expenses/", "/expenses/new", f"/expenses/{expense.id}/edit"]
    for path in pages:
        html = client.get(path).get_data(as_text=True)
        assert re.findall(r"<script(?![^>]*\ssrc=)", html) == [], path
        assert re.findall(r"\son[a-z]+=", html) == [], path
        assert "javascript:" not in html, path


def test_logged_in_pages_are_not_cached(client: FlaskClient, user_a: User) -> None:
    assert "Cache-Control" not in client.get("/auth/login").headers
    login(client, "a@example.com")
    for path in ("/", "/dashboard/", "/expenses/", "/expenses/new", "/nope"):
        assert client.get(path).headers["Cache-Control"] == "no-store", path
    # Static files stay cacheable, even while logged in.
    response = client.get("/static/css/style.css")
    assert response.headers.get("Cache-Control") != "no-store"
    response.close()


# --- Client address behind a proxy -----------------------------------------------------------------


def _remote_addr_app(config_name: str) -> Flask:
    app = create_app(config_name, TEST_SETTINGS)
    app.add_url_rule("/remote-addr-test", "remote_addr_test", lambda: request.remote_addr or "")
    return app


def test_production_takes_the_client_address_from_the_proxy(no_env: pytest.MonkeyPatch) -> None:
    client = _remote_addr_app("production").test_client()
    response = client.get("/remote-addr-test", headers={"X-Forwarded-For": "203.0.113.7"})
    assert response.get_data(as_text=True) == "203.0.113.7"


def test_production_trusts_only_the_last_proxy_hop(no_env: pytest.MonkeyPatch) -> None:
    # A client can put anything in the header; the proxy appends the real address last.
    client = _remote_addr_app("production").test_client()
    response = client.get("/remote-addr-test", headers={"X-Forwarded-For": "6.6.6.6, 203.0.113.7"})
    assert response.get_data(as_text=True) == "203.0.113.7"


@pytest.mark.parametrize("config_name", ["development", "testing"])
def test_without_a_proxy_the_header_is_ignored(no_env: pytest.MonkeyPatch, config_name: str) -> None:
    client = _remote_addr_app(config_name).test_client()
    response = client.get("/remote-addr-test", headers={"X-Forwarded-For": "203.0.113.7"})
    assert response.get_data(as_text=True) == "127.0.0.1"


# --- Logging ---------------------------------------------------------------------------------------


def test_failed_login_is_logged_without_the_email(
    client: FlaskClient, user_a: User, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        login(client, "a@example.com", password="wrong password")
    assert "Failed login from 127.0.0.1" in caplog.text
    assert "a@example.com" not in caplog.text
    assert "wrong password" not in caplog.text


def test_login_and_registration_are_logged_by_id(
    client: FlaskClient, db: SQLAlchemy, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        data = {"email": "c@example.com", "password": PASSWORD, "confirm": PASSWORD}
        _post(client, "/auth/register", data)
        login(client, "c@example.com")
    assert "User 1 registered" in caplog.text
    assert "User 1 logged in" in caplog.text
    assert "c@example.com" not in caplog.text


def test_log_level_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "warning")
    app = create_app("testing", {k: v for k, v in TEST_SETTINGS.items()})
    assert app.logger.level == logging.WARNING


def test_unknown_log_level_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "chatty")
    with pytest.raises(RuntimeError, match="LOG_LEVEL"):
        create_app("testing", TEST_SETTINGS)


# --- Production config -----------------------------------------------------------------------------


@pytest.fixture
def no_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("APP_ENV", "SECRET_KEY", "APP_TIMEZONE", "DATABASE_URL", "LOG_LEVEL"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_production_debug_stays_off_even_with_flask_debug(no_env: pytest.MonkeyPatch) -> None:
    no_env.setenv("FLASK_DEBUG", "1")
    app = create_app("production", TEST_SETTINGS)
    assert app.debug is False
    assert app.testing is False
    assert app.config["SESSION_COOKIE_SECURE"] is True
    assert app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert app.config["RATELIMIT_ENABLED"] is True


def test_production_refuses_a_short_secret_key(no_env: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="at least 32 characters") as error:
        create_app("production", {**TEST_SETTINGS, "SECRET_KEY": "short-secret"})
    assert "short-secret" not in str(error.value)


def test_development_allows_a_short_secret_key(no_env: pytest.MonkeyPatch) -> None:
    assert create_app("development", {**TEST_SETTINGS, "SECRET_KEY": "dev"}).debug is True


# --- Login rate limit ------------------------------------------------------------------------------


@pytest.fixture
def limited_client(database_url: str, _schema: None) -> Iterator[FlaskClient]:
    """A client whose app has the rate limit on, with fresh counts."""
    yield from _limited_client(database_url)


@pytest.fixture
def proxied_limited_client(database_url: str, _schema: None) -> Iterator[FlaskClient]:
    """The same, with the app behind one proxy, as in production."""
    yield from _limited_client(database_url, PROXY_COUNT=1)


def _limited_client(database_url: str, **overrides: object) -> Iterator[FlaskClient]:
    settings = {**TEST_SETTINGS, "SQLALCHEMY_DATABASE_URI": database_url, "RATELIMIT_ENABLED": True, **overrides}
    app = create_app("testing", settings)
    request_started.connect(_empty_g, app, weak=False)
    with app.app_context():
        limiter.reset()
        yield app.test_client()
        limiter.reset()
        _db.session.remove()
        tables = ", ".join(table.name for table in _db.metadata.sorted_tables)
        with _db.engine.begin() as connection:
            connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        _db.engine.dispose()
    request_started.disconnect(_empty_g, app)


def _bad_login(client: FlaskClient, headers: dict[str, str] | None = None) -> TestResponse:
    token = csrf_token(client, "/auth/login")
    data = {"email": "nobody@example.com", "password": "nope", "csrf_token": token}
    return client.post("/auth/login", data=data, headers=headers)


def test_behind_the_proxy_each_visitor_has_their_own_limit(proxied_limited_client: FlaskClient) -> None:
    # Every request reaches the app from the proxy's address; only X-Forwarded-For tells visitors apart.
    first, second = {"X-Forwarded-For": "203.0.113.1"}, {"X-Forwarded-For": "203.0.113.2"}
    for _ in range(5):
        assert _bad_login(proxied_limited_client, first).status_code == 200
    assert _bad_login(proxied_limited_client, first).status_code == 429
    assert _bad_login(proxied_limited_client, second).status_code == 200


def test_sixth_failed_login_in_a_minute_is_refused(
    limited_client: FlaskClient, caplog: pytest.LogCaptureFixture
) -> None:
    for _ in range(5):
        assert _bad_login(limited_client).status_code == 200
    with caplog.at_level(logging.WARNING):
        response = _bad_login(limited_client)
    assert response.status_code == 429
    html = response.get_data(as_text=True)
    assert "Too many attempts" in html and "<main" in html
    assert "Rate limit hit: POST /auth/login" in caplog.text
    # Viewing the login page is never limited.
    assert limited_client.get("/auth/login").status_code == 200


def _register(client: FlaskClient, email: str) -> TestResponse:
    data = {"email": email, "password": PASSWORD, "confirm": PASSWORD}
    return client.post("/auth/register", data={**data, "csrf_token": csrf_token(client, "/auth/register")})


def test_sixth_registration_in_a_minute_is_refused(
    limited_client: FlaskClient, caplog: pytest.LogCaptureFixture
) -> None:
    # Successful and failed attempts both count: 3 new accounts, then 2 "already exists" answers.
    for number in range(3):
        assert _register(limited_client, f"new{number}@example.com").status_code == 302
    for _ in range(2):
        assert _register(limited_client, "new0@example.com").status_code == 200
    with caplog.at_level(logging.WARNING):
        response = _register(limited_client, "new9@example.com")
    assert response.status_code == 429
    assert "Too many attempts" in response.get_data(as_text=True)
    assert "Rate limit hit: POST /auth/register" in caplog.text
    # Viewing the page is never limited, and the refused attempt created nothing.
    assert limited_client.get("/auth/register").status_code == 200
    from app.services import auth

    assert auth.find_by_email("new9@example.com") is None


def test_registration_and_login_limits_are_counted_separately(limited_client: FlaskClient) -> None:
    for number in range(5):
        assert _register(limited_client, f"sep{number}@example.com").status_code == 302
    assert _bad_login(limited_client).status_code == 200


def test_successful_logins_do_not_count(limited_client: FlaskClient) -> None:
    from app.services import auth

    auth.register("limit@example.com", PASSWORD)
    for _ in range(8):
        assert login(limited_client, "limit@example.com").status_code == 302
        token = csrf_token(limited_client, "/dashboard/")
        limited_client.post("/auth/logout", data={"csrf_token": token})

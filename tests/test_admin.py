"""The admin's user list and password reset (ADMIN_USERNAME), end to end
over the in-memory table: real auth, real storage, real session cookies."""
import json
import logging

import azure.functions as func
import pytest

import auth
import function_app
import storage

_real_is_authenticated = auth.is_authenticated
_real_get_username = auth.get_username


@pytest.fixture(autouse=True)
def real_auth(monkeypatch, fake_client):
    # conftest's bypass_auth stubs these out; this file tests the real gate.
    monkeypatch.setattr(auth, "is_authenticated", _real_is_authenticated)
    monkeypatch.setattr(auth, "get_username", _real_get_username)
    monkeypatch.setenv("SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ADMIN_USERNAME", "TWallace")  # case shouldn't matter
    # Cheap hashing: the real 600k iterations would make each test slow.
    monkeypatch.setattr(auth, "PBKDF2_ITERATIONS", 1)
    monkeypatch.setattr(auth, "_admin_failures", {})


@pytest.fixture
def users():
    """twallace (the admin) and two others, each with a live session."""
    cookies = {}
    for username, password in (("twallace", "admin-password"), ("alice", "alice-password"), ("bob", "bob-password")):
        _, password_hash = auth.create_account(username, password)
        cookies[username] = auth.create_session_cookie(username, password_hash).split(";")[0]
    return cookies


def _request(method, route, cookie=None, body=b""):
    headers = {"Cookie": cookie} if cookie else {}
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    return func.HttpRequest(method=method, url=f"https://example.com/{route}", headers=headers, body=body)


def _list_users(cookie):
    return function_app.admin_users(_request("GET", "admin/users", cookie))


def _reset(cookie, username="alice", admin_password="admin-password"):
    body = {"username": username, "admin_password": admin_password}
    return function_app.admin_reset_password(_request("POST", "admin/reset-password", cookie, body))


def _signed_in(cookie):
    return auth.get_username(_request("GET", "", cookie)) is not None


# -- who is admin -------------------------------------------------------------


def test_is_admin_matches_the_setting_case_insensitively():
    assert auth.is_admin("twallace")
    assert auth.is_admin("TWALLACE")
    assert not auth.is_admin("alice")
    assert not auth.is_admin(None)


@pytest.mark.parametrize("setting", [None, "", "   "])
def test_nobody_is_admin_without_the_setting(monkeypatch, users, setting):
    if setting is None:
        monkeypatch.delenv("ADMIN_USERNAME")
    else:
        monkeypatch.setenv("ADMIN_USERNAME", setting)
    assert not auth.is_admin("twallace")
    assert _list_users(users["twallace"]).status_code == 403
    assert _reset(users["twallace"]).status_code == 403


def test_auth_status_reports_admin(users):
    def status(cookie):
        return json.loads(function_app.auth_status(_request("GET", "auth/status", cookie)).get_body())

    assert status(users["twallace"]) == {"authenticated": True, "username": "twallace", "admin": True}
    assert status(users["alice"])["admin"] is False
    assert status(None) == {"authenticated": False, "username": None, "admin": False}


# -- the gate -----------------------------------------------------------------


def test_signed_out_requests_get_401(users):
    assert _list_users(None).status_code == 401
    assert _reset(None).status_code == 401


def test_non_admins_get_403_and_change_nothing(users):
    assert _list_users(users["alice"]).status_code == 403
    response = _reset(users["alice"], username="bob", admin_password="alice-password")
    assert response.status_code == 403
    assert _signed_in(users["bob"])
    assert auth.check_login("bob", "bob-password") is not None


# -- listing ------------------------------------------------------------------


def test_list_shows_everyone_but_the_admin_and_no_hashes(users):
    response = _list_users(users["twallace"])
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert json.loads(response.get_body()) == {"users": ["alice", "bob"]}


def test_storage_list_accounts_returns_usernames_only(users):
    assert storage.list_accounts() == ["alice", "bob", "twallace"]


# -- resetting ----------------------------------------------------------------


def test_reset_sets_a_new_password_and_signs_the_user_out_everywhere(users):
    response = _reset(users["twallace"])

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    data = json.loads(response.get_body())
    assert data["username"] == "alice"
    temporary = data["temporary_password"]
    assert len(temporary) >= auth.MIN_PASSWORD_LENGTH

    assert auth.check_login("alice", "alice-password") is None
    assert auth.check_login("alice", temporary) is not None
    assert not _signed_in(users["alice"])
    # Nobody else is affected, the admin included.
    assert _signed_in(users["twallace"])
    assert _signed_in(users["bob"])


def test_each_reset_gives_a_different_password(users):
    first = json.loads(_reset(users["twallace"]).get_body())["temporary_password"]
    second = json.loads(_reset(users["twallace"]).get_body())["temporary_password"]
    assert first != second


def test_the_temporary_password_is_not_stored_or_logged(users, fake_client, caplog):
    with caplog.at_level(logging.DEBUG):
        temporary = json.loads(_reset(users["twallace"]).get_body())["temporary_password"]
    assert temporary not in caplog.text
    assert all(temporary not in str(row) for row in fake_client.rows.values())


def test_a_wrong_admin_password_changes_nothing(users):
    response = _reset(users["twallace"], admin_password="wrong-password")
    assert response.status_code == 403
    assert auth.check_login("alice", "alice-password") is not None
    assert _signed_in(users["alice"])


def test_an_oversized_admin_password_is_refused_without_hashing(users, monkeypatch):
    monkeypatch.setattr(auth, "check_login", lambda *a: pytest.fail("hashed"))
    assert _reset(users["twallace"], admin_password="x" * 100_000).status_code == 403


def test_wrong_admin_passwords_are_rate_limited(users):
    for _ in range(auth.ADMIN_MAX_FAILURES):
        assert _reset(users["twallace"], admin_password="wrong-password").status_code == 403
    # Locked now -- even the right password waits.
    assert _reset(users["twallace"]).status_code == 429
    assert auth.check_login("alice", "alice-password") is not None


def test_the_rate_limit_lifts_after_the_window(users, monkeypatch):
    for _ in range(auth.ADMIN_MAX_FAILURES):
        _reset(users["twallace"], admin_password="wrong-password")
    later = auth._now() + auth.ADMIN_FAILURE_WINDOW_SECONDS + 1
    monkeypatch.setattr(auth, "_now", lambda: later)
    assert _reset(users["twallace"]).status_code == 200


def test_a_right_password_clears_earlier_failures(users):
    for _ in range(auth.ADMIN_MAX_FAILURES - 1):
        _reset(users["twallace"], admin_password="wrong-password")
    assert _reset(users["twallace"]).status_code == 200
    for _ in range(auth.ADMIN_MAX_FAILURES - 1):
        assert _reset(users["twallace"], admin_password="wrong-password").status_code == 403


def test_the_admin_cannot_reset_themselves_here(users):
    response = _reset(users["twallace"], username="TWallace")
    assert response.status_code == 400
    assert auth.check_login("twallace", "admin-password") is not None


def test_resetting_an_unknown_user_is_a_404(users):
    assert _reset(users["twallace"], username="nobody").status_code == 404


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[]", b"{}", {"username": "alice"}, {"admin_password": "x"}, {"username": "a b", "admin_password": "x"}],
)
def test_malformed_reset_requests_are_400(users, body):
    request = _request("POST", "admin/reset-password", users["twallace"], body)
    assert function_app.admin_reset_password(request).status_code == 400


def test_a_concurrent_password_change_is_reported_not_overwritten(users, monkeypatch):
    real_change = auth.change_password

    def changed_meanwhile(username, new_password, etag):
        # The user changes their own password between the read and the write.
        real_change(username, "alices-own-new-password", storage.get_account(username)["etag"])
        return real_change(username, new_password, etag)

    monkeypatch.setattr(auth, "change_password", changed_meanwhile)
    assert _reset(users["twallace"]).status_code == 409
    assert auth.check_login("alice", "alices-own-new-password") is not None

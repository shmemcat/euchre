import http.client
import io
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

import pytest
from sqlalchemy import event

from euchre_server import create_app
from euchre_server.account_contracts import AccountsUnavailable
from euchre_server.account_remote import RemoteAccounts
from euchre_server.extensions import db
from tests.account_fixtures import sign_in, post
from tests.conftest import ORIGIN, CSRF, CALLBACK_KEY


def cleanup(client, uid=42, key=CALLBACK_KEY, request_id=None):
    return client.post(
        "/_internal/games/v1/euchre/delete-user",
        json={"user_id": uid, "request_id": request_id or uuid4().hex},
        headers={"X-Cards-Service": "accounts", "Authorization": "Bearer " + key},
    )


def test_only_euchre_routes_sockets_and_models_are_registered(app):
    assert set(app.blueprints) == {"euchre_stats", "private_game_accounts"}
    assert set(app.extensions["socketio"].server.handlers) == {"/euchre"}
    assert set(db.metadata.tables) == {
        "euchre_tables",
        "euchre_game_results",
        "euchre_achievement_state",
        "euchre_saved_games",
    }
    client = app.test_client()
    for path in [
        "/login",
        "/account/login",
        "/account/session",
        "/games/start",
        "/lobbies/create",
        "/preferences",
    ]:
        assert client.get(path).status_code == 404
    assert client.get("/health").json["component"] == "euchre-game"
    assert client.get("/ready").status_code == 200


def test_server_imports_and_runs_without_hearts_or_account_implementation():
    code = """
import importlib.abc, sys
class NoOtherServices(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'hearts', 'cards_accounts', 'argon2', 'jwt', 'eventlet', 'greenlet'}:
            raise AssertionError('Unexpected service dependency: ' + fullname)
sys.meta_path.insert(0, NoOtherServices())
from euchre_server import create_app
app = create_app({'SQLALCHEMY_DATABASE_URI': 'sqlite://',
    'CARDS_PUBLIC_URL': 'http://localhost:3000',
    'CARDS_ACCOUNTS_URL': 'http://accounts.invalid',
    'CARDS_SERVICE_TOKEN': 'r' * 40,
    'GAME_ACCOUNT_TOKENS': {'euchre': 'c' * 40}})
assert set(app.extensions['socketio'].server.handlers) == {'/euchre'}
assert app.test_client().get('/health').status_code == 200
assert app.test_client().get('/ready').status_code == 503
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).parents[1],
        env={**os.environ, "PYTHONPATH": ""},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_no_database_fallback_and_no_local_account_owner(app, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="DATABASE_URL"):
        create_app()
    with pytest.raises(ValueError, match="shared accounts"):
        create_app(
            {"SQLALCHEMY_DATABASE_URI": "sqlite://", "CARDS_PUBLIC_URL": ORIGIN},
            accounts=object(),
        )


def test_runtime_never_queries_account_or_hearts_tables(app, accounts, existing_user):
    sign_in(accounts)
    statements = []

    def forbid(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)
        assert not re.search(
            r'\b(?:FROM|JOIN|UPDATE|INTO)\s+["`]?\b(users|account_sessions|password_reset_tokens|user_stats|active_games)\b',
            statement,
            re.I,
        )

    with app.app_context():
        engine = db.engine
    event.listen(engine, "before_cursor_execute", forbid)
    try:
        assert accounts.get("/account/euchre/multiplayer-results").status_code == 200
        assert accounts.get("/account/euchre/leaderboard").status_code == 200
        socket = app.extensions["socketio"].test_client(
            app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": CSRF}
        )
        assert socket.is_connected("/euchre")
        assert socket.emit(
            "command", {"type": "create"}, namespace="/euchre", callback=True
        )["ok"]
        assert cleanup(accounts).json["deleted"] is True
        assert statements
    finally:
        event.remove(engine, "before_cursor_execute", forbid)


def test_private_cleanup_is_scoped_and_fences_stale_writes(
    app, accounts, existing_user
):
    sign_in(accounts)
    assert cleanup(accounts, key="forged").status_code == 401
    assert cleanup(accounts, key="test-read-key-" + "x" * 40).status_code == 401
    request_id = uuid4().hex
    assert cleanup(accounts, request_id=request_id).json["deleted"]
    assert cleanup(accounts, request_id=request_id).json["deleted"]
    # The fake peer still returns the old identity. The persistent receipt wins.
    assert post(accounts, "euchre/results", {"results": []}).status_code == 401
    assert accounts.post("/_internal/games/v1/hearts/delete-user").status_code == 404


def test_guest_continuity_and_signed_revocation_during_outage(
    app, accounts, existing_user
):
    sockets = app.extensions["socketio"]
    guest = sockets.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": CSRF}
    )
    sign_in(accounts)
    signed = sockets.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": CSRF}
    )
    peer = app.extensions["accounts"]
    peer.unavailable = True
    reply = signed.emit(
        "command", {"type": "create"}, namespace="/euchre", callback=True
    )
    assert reply["code"] == "ACCOUNTS_UNAVAILABLE"
    assert guest.emit(
        "command",
        {"type": "create", "name": "Guest"},
        namespace="/euchre",
        callback=True,
    )["ok"]
    assert accounts.get("/account/euchre/multiplayer-results").status_code == 503
    peer.unavailable = False
    post(accounts, "logout")
    assert not signed.emit(
        "command", {"type": "create"}, namespace="/euchre", callback=True
    )["ok"]
    guest.disconnect(namespace="/euchre")
    signed.disconnect(namespace="/euchre")


@pytest.mark.parametrize(
    "payload",
    [b"invalid", b'{"version":2}', b'{"version":true}', b"x" * 262145],
    ids=["json", "future", "boolean", "oversized"],
)
def test_remote_protocol_remains_bounded(app, monkeypatch, payload):
    class Opener:
        def open(self, request, timeout):
            assert timeout == 2
            return io.BytesIO(payload)

    def build(*handlers):
        assert handlers[0].proxies == {}
        assert (
            handlers[1].redirect_request(
                None, None, 302, None, None, "http://foreign.invalid"
            )
            is None
        )
        return Opener()

    monkeypatch.setattr(
        "euchre_server.account_remote.urllib.request.build_opener", build
    )
    peer = RemoteAccounts("http://accounts.invalid", "euchre-game", "r" * 40)
    with app.test_request_context(), pytest.raises(AccountsUnavailable):
        peer.legacy_user("legacy-client-credential")


@pytest.mark.parametrize(
    "exc",
    [
        http.client.IncompleteRead(b"partial"),
        http.client.BadStatusLine("HTTP/1.1"),
        http.client.RemoteDisconnected("closed"),
        http.client.HTTPException("malformed"),
    ],
    ids=["incomplete_read", "bad_status_line", "remote_disconnected", "http_exception"],
)
def test_remote_http_exceptions_surface_as_accounts_unavailable(
    app, monkeypatch, exc
):
    class FailingOpener:
        def open(self, request, timeout):
            raise exc

    monkeypatch.setattr(
        "euchre_server.account_remote.urllib.request.build_opener",
        lambda *handlers: FailingOpener(),
    )
    monkeypatch.setattr("euchre_server.account_remote.time.sleep", lambda _: None)
    peer = RemoteAccounts("http://accounts.invalid", "euchre-game", "r" * 40)
    with app.test_request_context(), pytest.raises(AccountsUnavailable):
        peer.legacy_user("legacy-client-credential")


def test_remote_http_exception_returns_503_on_http_and_socket_error(
    app, accounts, existing_user, monkeypatch
):
    sign_in(accounts)
    sockets = app.extensions["socketio"]
    signed = sockets.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": CSRF}
    )
    assert signed.is_connected("/euchre")

    class FailingOpener:
        def open(self, request, timeout):
            raise http.client.BadStatusLine("truncated")

    monkeypatch.setattr(
        "euchre_server.account_remote.urllib.request.build_opener",
        lambda *handlers: FailingOpener(),
    )
    real_peer = RemoteAccounts("http://accounts.invalid", "euchre-game", "r" * 40)
    original_peer = app.extensions["accounts"]
    app.extensions["accounts"] = real_peer
    try:
        resp = accounts.get("/account/euchre/multiplayer-results")
        assert resp.status_code == 503
        assert resp.json["code"] == "ACCOUNTS_UNAVAILABLE"

        reply = signed.emit(
            "command", {"type": "create"}, namespace="/euchre", callback=True
        )
        assert reply["ok"] is False
        assert reply["code"] == "ACCOUNTS_UNAVAILABLE"
    finally:
        app.extensions["accounts"] = original_peer
        signed.disconnect(namespace="/euchre")


def test_remote_read_only_lookups_retry_interrupted_responses(app, monkeypatch):
    attempts = []
    valid_payload = (
        b'{"version":1,"user":{"id":42,"username":"existing_hearts",'
        b'"profile_icon":"user","email_verified":true}}'
    )

    class FlakyOpener:
        def open(self, request, timeout):
            attempts.append(request.full_url)
            if len(attempts) == 1:
                raise http.client.IncompleteRead(b"partial")
            return io.BytesIO(valid_payload)

    monkeypatch.setattr(
        "euchre_server.account_remote.urllib.request.build_opener",
        lambda *handlers: FlakyOpener(),
    )
    monkeypatch.setattr("euchre_server.account_remote.time.sleep", lambda _: None)
    peer = RemoteAccounts("http://accounts.invalid", "euchre-game", "r" * 40)
    with app.test_request_context():
        identity = peer.legacy_user("legacy-client-credential")
    assert identity.id == 42
    assert len(attempts) == 2

    # Non-interrupted HTTP protocol errors must not retry.
    bad_attempts = []

    class BadStatusOpener:
        def open(self, request, timeout):
            bad_attempts.append(request.full_url)
            raise http.client.BadStatusLine("HTTP/1.1")

    monkeypatch.setattr(
        "euchre_server.account_remote.urllib.request.build_opener",
        lambda *handlers: BadStatusOpener(),
    )
    with app.test_request_context(), pytest.raises(AccountsUnavailable):
        peer.legacy_user("another-credential")
    assert len(bad_attempts) == 1


def test_socketio_buffer_limit_localhost_origins_and_saved_game_rate_limits(app):
    assert app.extensions["socketio"].async_mode == "threading"
    assert app.extensions["socketio"].server.eio.max_http_buffer_size == 32 * 1024
    peer = RemoteAccounts("http://accounts.invalid", "euchre-game", "r" * 40)
    for port in range(3000, 3020):
        with app.test_request_context(headers={"Origin": f"http://localhost:{port}"}):
            assert peer.valid_origin() is True
    with app.test_request_context(headers={"Origin": "http://localhost:3020"}):
        assert peer.valid_origin() is False

    bound = app.extensions["cards_limiter"]
    for endpoint in (
        "euchre_stats.saved_game",
        "euchre_stats.saved_game_list",
        "euchre_stats.save_game",
        "euchre_stats.saved_guest_lobbies",
    ):
        assert bound.limit_manager.resolve_limits(app, endpoint)


def test_remote_accounts_accepts_secure_and_host_session_cookies(monkeypatch):
    from flask import Flask

    calls = []
    peer = RemoteAccounts("http://accounts.invalid", "euchre-game", "r" * 40)

    def fake_call(path, data, browser=False):
        calls.append(path)
        return {
            "version": 1,
            "user": {
                "id": 7,
                "username": "Alice",
                "profile_icon": "crown",
                "email_verified": True,
            },
            "session": {"csrf_token": "tok"},
            "valid_origin": True,
            "valid_csrf": True,
        }

    monkeypatch.setattr(peer, "_call", fake_call)

    probe = Flask(__name__)
    probe.config["CARDS_COOKIE_SECURE"] = True

    with probe.test_request_context(headers={"Cookie": "__Secure-cards_session=s1"}):
        assert peer.cookie_user().username == "Alice"
    with probe.test_request_context(headers={"Cookie": "__Host-cards_session=s2"}):
        assert peer.cookie_user().username == "Alice"
    with probe.test_request_context(headers={"Cookie": "cards_session=s3"}):
        assert peer.cookie_user() is None
    assert len(calls) == 2

    probe.config["CARDS_COOKIE_NAME"] = "cards_session_3000"
    with probe.test_request_context(headers={"Cookie": "__Secure-cards_session=s1"}):
        assert peer.cookie_user() is None
    with probe.test_request_context(headers={"Cookie": "cards_session_3000=s4"}):
        assert peer.cookie_user().username == "Alice"
    assert len(calls) == 3


def test_gunicorn_conf_uses_gthread_with_configurable_thread_pool(monkeypatch):
    import importlib.util

    conf_path = Path(__file__).parents[1] / "gunicorn_conf.py"

    def load_conf():
        spec = importlib.util.spec_from_file_location("euchre_gunicorn_conf", conf_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    monkeypatch.delenv("GUNICORN_THREADS", raising=False)
    default_conf = load_conf()
    assert default_conf.worker_class == "gthread"
    assert default_conf.workers == 1
    assert default_conf.threads == 128

    monkeypatch.setenv("GUNICORN_THREADS", "160")
    override_conf = load_conf()
    assert override_conf.threads == 160


def test_socket_connection_cap_enforces_limit_and_releases_slots(
    app, accounts, existing_user
):
    app.config["MAX_SOCKET_CONNECTIONS"] = 2
    sockets = app.extensions["socketio"]
    active = app.extensions["game_active_sockets"]

    first = sockets.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": CSRF}
    )
    second = sockets.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": CSRF}
    )
    assert first.is_connected("/euchre")
    assert second.is_connected("/euchre")
    assert len(active) == 2

    third = sockets.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": CSRF}
    )
    assert not third.is_connected("/euchre")
    assert len(active) == 2

    first.disconnect(namespace="/euchre")
    assert len(active) == 1

    # A rejected handshake (bad CSRF for signed-in user) must not leak a slot.
    sign_in(accounts)
    rejected = sockets.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": "wrong"}
    )
    assert not rejected.is_connected("/euchre")
    assert len(active) == 1

    fourth = sockets.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": CSRF}
    )
    assert fourth.is_connected("/euchre")
    assert len(active) == 2

    second.disconnect(namespace="/euchre")
    fourth.disconnect(namespace="/euchre")
    assert len(active) == 0


def test_concurrent_socket_events_on_shared_environ_keep_thread_local_identity(
    app, accounts, existing_user, monkeypatch
):
    import threading
    from flask import request
    from euchre_server.account_access import accounts as get_accounts, session_user
    from euchre_server.game_accounts import _prime_identity, game_lock

    sign_in(accounts)
    session_cookie = accounts.get_cookie("cards_session").value
    shared_environ = app.test_request_context(
        headers={"Cookie": f"cards_session={session_cookie}"}
    ).request.environ

    peer = app.extensions["accounts"]
    call_count = 0
    original_call = peer._call

    def counting_call(path, data, browser=False):
        nonlocal call_count
        call_count += 1
        return original_call(path, data, browser=browser)

    monkeypatch.setattr(peer, "_call", counting_call)

    primed = threading.Event()
    other_finished = threading.Event()
    errors = []
    users = []

    def worker_a():
        try:
            with app.request_context(shared_environ):
                user = _prime_identity()
                primed.set()
                assert other_finished.wait(timeout=5)
                with game_lock():
                    get_accounts().refresh()
                    users.append(("a", session_user()))
                assert user is not None
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def worker_b():
        try:
            assert primed.wait(timeout=5)
            with app.request_context(shared_environ):
                try:
                    _prime_identity()
                    with game_lock():
                        get_accounts().refresh()
                        users.append(("b", session_user()))
                finally:
                    from flask import g

                    g.pop("cards_account_event_primed", None)
                    g.pop("cards_remote_accounts", None)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            other_finished.set()

    t1 = threading.Thread(target=worker_a)
    t2 = threading.Thread(target=worker_b)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not errors, f"Unexpected thread errors: {errors}"
    assert len(users) == 2
    assert all(u is not None and u.id == 42 for _, u in users)
    assert call_count == 2
    assert "cards.account_event_primed" not in shared_environ
    assert "cards.remote_accounts" not in shared_environ


def test_install_socket_dispatch_calls_zero_arg_connect_handler_once(
    app, accounts, existing_user
):
    sockets = app.extensions["socketio"]
    connect_calls = []
    disconnect_calls = []

    @sockets.on("connect", namespace="/probe-zero-arg")
    def on_connect():
        connect_calls.append(1)

    @sockets.on("disconnect", namespace="/probe-zero-arg")
    def on_disconnect():
        disconnect_calls.append(1)

    client = sockets.test_client(
        app,
        namespace="/probe-zero-arg",
        flask_test_client=accounts,
        auth={"csrf": CSRF},
    )
    assert client.is_connected("/probe-zero-arg")
    assert len(connect_calls) == 1
    client.disconnect(namespace="/probe-zero-arg")
    assert len(disconnect_calls) == 1


def test_rate_limit_429_returns_json_error(app):
    from flask import abort

    @app.get("/_test/trigger-429")
    def trigger_429():
        abort(429)

    response = app.test_client().get("/_test/trigger-429")
    assert response.status_code == 429
    assert response.is_json
    assert response.json["code"] == "RATE_LIMITED"
    assert response.json["error"]


def _open_eio_polling_session(http_client, headers=None):
    import json

    resp = http_client.get(
        "/socket.io/?EIO=4&transport=polling",
        headers=headers or {},
    )
    if resp.status_code != 200:
        return resp, None
    payload = resp.get_data(as_text=True)
    assert payload.startswith("0"), payload
    return resp, json.loads(payload[1:])["sid"]


def _send_eio_packet(http_client, sid, data, headers=None):
    return http_client.post(
        f"/socket.io/?EIO=4&transport=polling&sid={sid}",
        data=data,
        headers=headers or {},
    )


def test_socket_dispatch_guest_identity_lookup_is_atomic(app, accounts):
    class RacingIdentities(dict):
        def __contains__(self, key):
            found = super().__contains__(key)
            if found:
                # Simulate concurrent disconnect/delete-user popping the key
                # between a non-atomic `key in d` check and `d[key]`.
                self.pop(key, None)
            return found

    racing = RacingIdentities()
    app.extensions["game_socket_identities"] = racing
    sockets = app.extensions["socketio"]
    guest = sockets.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": CSRF}
    )
    assert guest.is_connected("/euchre")
    assert len(racing) == 1

    reply = guest.emit(
        "command",
        {"type": "create", "name": "Guest"},
        namespace="/euchre",
        callback=True,
    )
    assert reply["ok"] is True
    assert len(racing) == 1

    # Also verify a key popped before the event does not raise KeyError.
    racing.clear()
    reply_after_pop = guest.emit(
        "command",
        {"type": "unwatch"},
        namespace="/euchre",
        callback=True,
    )
    assert reply_after_pop["ok"] is True
    guest.disconnect(namespace="/euchre")


def test_default_and_unknown_namespaces_are_rejected_and_close_eio_session(
    app, accounts
):
    sockets = app.extensions["socketio"]
    eio = sockets.server.eio
    active = app.extensions["game_active_sockets"]

    assert sockets.server.namespaces == ["/euchre"]
    root_test_client = sockets.test_client(
        app, namespace="/", flask_test_client=accounts, auth={"csrf": CSRF}
    )
    assert not root_test_client.is_connected("/")
    assert len(active) == 0

    http_client = app.test_client()
    for packet_body in ("40", "40/unknown,"):
        resp, eio_sid = _open_eio_polling_session(http_client)
        assert resp.status_code == 200
        assert eio_sid in eio.sockets

        post_resp = _send_eio_packet(http_client, eio_sid, packet_body)
        assert post_resp.status_code == 200
        assert eio_sid not in eio.sockets
        assert len(eio.sockets) == 0
        assert len(active) == 0

    # A rejected `/` probe on an eio_sid already connected to `/euchre` must not
    # tear down the valid `/euchre` Engine.IO session.
    resp, valid_sid = _open_eio_polling_session(http_client)
    assert resp.status_code == 200
    assert _send_eio_packet(http_client, valid_sid, "40/euchre,").status_code == 200
    assert valid_sid in eio.sockets
    assert sockets.server.manager.sid_from_eio_sid(valid_sid, "/euchre") is not None

    assert _send_eio_packet(http_client, valid_sid, "40").status_code == 200
    assert sockets.server.manager.sid_from_eio_sid(valid_sid, "/") is None
    assert sockets.server.manager.sid_from_eio_sid(valid_sid, "/euchre") is not None
    assert valid_sid in eio.sockets

    assert _send_eio_packet(http_client, valid_sid, "1").status_code == 200
    assert valid_sid not in eio.sockets
    assert len(active) == 0

    # Batched polling POST: rejected `/` followed by `/euchre` must not raise
    # KeyError or leak a zombie sid in `server.manager.rooms['/euchre']`.
    logged_errors = []
    original_logger_exception = eio.logger.exception
    eio.logger.exception = lambda *args, **kwargs: logged_errors.append(args)
    try:
        resp, batched_sid = _open_eio_polling_session(http_client)
        assert resp.status_code == 200
        assert batched_sid in eio.sockets
        batched_resp = _send_eio_packet(http_client, batched_sid, "40\x1e40/euchre,")
        assert batched_resp.status_code == 200
    finally:
        eio.logger.exception = original_logger_exception
    assert not logged_errors
    assert batched_sid not in eio.sockets
    assert batched_sid not in sockets.server.environ
    assert sockets.server.manager.sid_from_eio_sid(batched_sid, "/euchre") is None
    assert len(eio.sockets) == 0
    assert len(active) == 0


def test_rejected_euchre_connect_closes_underlying_eio_session(
    app, accounts, existing_user
):
    sockets = app.extensions["socketio"]
    eio = sockets.server.eio
    active = app.extensions["game_active_sockets"]

    # 1. Signed-in user with invalid CSRF on /euchre.
    sign_in(accounts)
    resp, sid_bad_csrf = _open_eio_polling_session(accounts)
    assert resp.status_code == 200
    assert sid_bad_csrf in eio.sockets
    assert (
        _send_eio_packet(
            accounts, sid_bad_csrf, '40/euchre,{"csrf":"wrong"}'
        ).status_code
        == 200
    )
    assert sid_bad_csrf not in eio.sockets
    assert len(eio.sockets) == 0
    assert len(active) == 0

    # 2. Untrusted Origin header on /euchre (allowed by Engine.IO wildcard/bypass
    # or tested directly via rejected origin check).
    guest_client = app.test_client()
    resp, sid_bad_origin = _open_eio_polling_session(
        guest_client, headers={"Origin": "http://localhost:3002"}
    )
    assert resp.status_code == 200
    assert sid_bad_origin in eio.sockets
    # Force an untrusted Origin into the handshake environ for the /euchre guard.
    sockets.server.environ[sid_bad_origin]["HTTP_ORIGIN"] = "https://evil.example"
    assert (
        _send_eio_packet(guest_client, sid_bad_origin, "40/euchre,").status_code == 200
    )
    assert sid_bad_origin not in eio.sockets
    assert len(eio.sockets) == 0
    assert len(active) == 0

    # 3. Capacity rejection inside /euchre connect closes the Engine.IO session.
    app.config["MAX_SOCKET_CONNECTIONS"] = 1
    resp, sid_cap = _open_eio_polling_session(guest_client)
    assert resp.status_code == 200
    assert sid_cap in eio.sockets
    app.config["MAX_SOCKET_CONNECTIONS"] = 0
    assert _send_eio_packet(guest_client, sid_cap, "40/euchre,").status_code == 200
    assert sid_cap not in eio.sockets
    assert len(eio.sockets) == 0
    assert len(active) == 0


def test_engineio_handshakes_are_capped_at_max_socket_connections(app):
    import threading

    app.config["MAX_SOCKET_CONNECTIONS"] = 2
    sockets = app.extensions["socketio"]
    eio = sockets.server.eio
    http_client = app.test_client()

    resp1, sid1 = _open_eio_polling_session(http_client)
    resp2, sid2 = _open_eio_polling_session(http_client)
    assert resp1.status_code == 200
    assert resp2.status_code == 200
    assert len(eio.sockets) == 2

    # Excess polling handshake gets HTTP 503 without allocating a session.
    resp3, sid3 = _open_eio_polling_session(http_client)
    assert resp3.status_code == 503
    assert sid3 is None
    assert resp3.is_json
    assert resp3.json["code"] == "SERVER_BUSY"
    assert len(eio.sockets) == 2

    # Excess direct WebSocket upgrade also gets HTTP 503 before upgrading.
    ws_resp = http_client.get(
        "/socket.io/?EIO=4&transport=websocket",
        headers={"Upgrade": "websocket", "Connection": "Upgrade"},
    )
    assert ws_resp.status_code == 503
    assert ws_resp.is_json
    assert ws_resp.json["code"] == "SERVER_BUSY"
    assert len(eio.sockets) == 2

    # Closing one Engine.IO session immediately frees a slot.
    assert _send_eio_packet(http_client, sid1, "1").status_code == 200
    assert len(eio.sockets) == 1
    resp4, sid4 = _open_eio_polling_session(http_client)
    assert resp4.status_code == 200
    assert len(eio.sockets) == 2

    assert _send_eio_packet(http_client, sid2, "1").status_code == 200
    assert _send_eio_packet(http_client, sid4, "1").status_code == 200
    assert len(eio.sockets) == 0

    # Concurrent burst behind a barrier must accept exactly MAX_SOCKET_CONNECTIONS.
    barrier = threading.Barrier(8)
    statuses = []
    sids = []
    errors = []
    results_lock = threading.Lock()

    def worker():
        client = app.test_client()
        try:
            barrier.wait(timeout=5)
            resp, sid = _open_eio_polling_session(client)
            with results_lock:
                statuses.append(resp.status_code)
                if sid:
                    sids.append(sid)
        except BaseException as exc:  # pragma: no cover
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors
    assert statuses.count(200) == 2
    assert statuses.count(503) == 6
    assert len(eio.sockets) == 2

    for sid in sids:
        assert _send_eio_packet(http_client, sid, "1").status_code == 200
    assert len(eio.sockets) == 0


def test_live_websocket_default_namespace_rejection_and_503_cap(app):
    import threading
    import time
    import simple_websocket
    from werkzeug.serving import make_server

    app.config["MAX_SOCKET_CONNECTIONS"] = 1
    eio = app.extensions["socketio"].server.eio
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Connecting to default `/` over live WebSocket receives CONNECT_ERROR + CLOSE
        # and closes the underlying Engine.IO session.
        ws_root = simple_websocket.Client.connect(
            f"ws://127.0.0.1:{port}/socket.io/?EIO=4&transport=websocket"
        )
        assert ws_root.receive(timeout=3).startswith("0")
        ws_root.send("40")
        frames = []
        for _ in range(5):
            try:
                frame = ws_root.receive(timeout=2)
                if frame is None:
                    break
                frames.append(frame)
            except simple_websocket.ConnectionClosed:
                break
        assert any(frame.startswith("44") for frame in frames), frames
        for _ in range(30):
            if len(eio.sockets) == 0:
                break
            time.sleep(0.02)
        assert len(eio.sockets) == 0

        # Valid `/euchre` WebSocket occupies the single slot; a 2nd WS upgrade gets HTTP 503.
        ws_euchre = simple_websocket.Client.connect(
            f"ws://127.0.0.1:{port}/socket.io/?EIO=4&transport=websocket"
        )
        try:
            assert ws_euchre.receive(timeout=3).startswith("0")
            ws_euchre.send("40/euchre,")
            assert ws_euchre.receive(timeout=3).startswith("40/euchre,")
            assert len(eio.sockets) == 1

            with pytest.raises(simple_websocket.ConnectionError) as exc_info:
                simple_websocket.Client.connect(
                    f"ws://127.0.0.1:{port}/socket.io/?EIO=4&transport=websocket"
                )
            assert exc_info.value.status_code == 503
            assert len(eio.sockets) == 1
        finally:
            ws_euchre.close()

        for _ in range(30):
            if len(eio.sockets) == 0:
                break
            time.sleep(0.02)
        assert len(eio.sockets) == 0
    finally:
        server.shutdown()
        thread.join(timeout=3)


def _raw_http_get(port, path, headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body
    finally:
        conn.close()


def test_malformed_websocket_upgrade_returns_400_and_never_leaks_eio_sessions(app):
    import json
    import threading
    import time
    import simple_websocket
    from werkzeug.serving import make_server

    app.config["MAX_SOCKET_CONNECTIONS"] = 2
    sio = app.extensions["socketio"].server
    eio = sio.eio
    active = app.extensions["game_active_sockets"]
    ws_path = "/socket.io/?EIO=4&transport=websocket"
    polling_path = "/socket.io/?EIO=4&transport=polling"

    # 1. WSGI check: Upgrade: websocket without Connection: Upgrade returns 400 without leaking.
    wsgi_resp = app.test_client().get(ws_path, headers={"Upgrade": "websocket"})
    assert wsgi_resp.status_code == 400
    assert len(eio.sockets) == 0
    assert len(sio.environ) == 0
    assert len(active) == 0

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ws_url = f"ws://127.0.0.1:{port}{ws_path}"
    try:
        # 2. Live server: repeated malformed WebSocket GETs missing Connection: Upgrade return 400.
        for headers in (
            {"Upgrade": "websocket"},
            {"Upgrade": "websocket", "Connection": "keep-alive"},
        ):
            status, _body = _raw_http_get(port, ws_path, headers)
            assert status == 400
            assert len(eio.sockets) == 0
            assert len(sio.environ) == 0
            assert len(active) == 0

        # 3. Live server: repeated Upgrade: websocket + Connection: Upgrade without valid
        #    Sec-WebSocket-* headers return 400 (not 500) and close any newly created EIO session.
        for headers in (
            {"Upgrade": "websocket", "Connection": "Upgrade"},
            {
                "Upgrade": "websocket",
                "Connection": "keep-alive, Upgrade",
                "Sec-WebSocket-Version": "13",
            },
            {
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            },
            {
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Version": "99",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            },
        ):
            status, _body = _raw_http_get(port, ws_path, headers)
            assert status == 400
            assert len(eio.sockets) == 0
            assert len(sio.environ) == 0
            assert len(active) == 0

        # 4. Under MAX_SOCKET_CONNECTIONS=2, subsequent legitimate polling + WebSocket connects succeed.
        poll_status, poll_body = _raw_http_get(port, polling_path, {})
        assert poll_status == 200
        assert poll_body.startswith(b"0")
        poll_sid = json.loads(poll_body[1:].decode("utf-8"))["sid"]
        assert len(eio.sockets) == 1
        assert len(sio.environ) == 1

        ws_client = simple_websocket.Client.connect(ws_url)
        try:
            assert ws_client.receive(timeout=3).startswith("0")
            ws_client.send("40/euchre,")
            assert ws_client.receive(timeout=3).startswith("40/euchre,")
            assert len(eio.sockets) == 2
            assert len(sio.environ) == 2
        finally:
            ws_client.close()

        for _ in range(30):
            if len(eio.sockets) == 1 and len(sio.environ) == 1:
                break
            time.sleep(0.02)
        assert len(eio.sockets) == 1
        assert len(sio.environ) == 1

        assert _send_eio_packet(app.test_client(), poll_sid, "1").status_code == 200
        assert len(eio.sockets) == 0
        assert len(sio.environ) == 0
        assert len(active) == 0
    finally:
        for sid, sock in list(eio.sockets.items()):
            eio.sockets.pop(sid, None)
            sock.close(wait=False, abort=True, reason=eio.reason.SERVER_DISCONNECT)
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_malformed_polling_to_websocket_upgrade_on_existing_sid_returns_400(app):
    import json
    import threading
    import time
    import simple_websocket
    from werkzeug.serving import make_server

    sio = app.extensions["socketio"].server
    eio = sio.eio
    polling_path = "/socket.io/?EIO=4&transport=polling"

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        poll_status, poll_body = _raw_http_get(port, polling_path, {})
        assert poll_status == 200
        assert poll_body.startswith(b"0")
        poll_sid = json.loads(poll_body[1:].decode("utf-8"))["sid"]
        assert len(eio.sockets) == 1

        upgrade_path = f"/socket.io/?EIO=4&transport=websocket&sid={poll_sid}"

        # Missing Connection: Upgrade must return 400 immediately instead of blocking in socket.poll().
        for headers in (
            {"Upgrade": "websocket"},
            {"Upgrade": "websocket", "Connection": "keep-alive"},
        ):
            status, body = _raw_http_get(port, upgrade_path, headers)
            assert status == 400
            assert b"Invalid websocket upgrade" in body
            assert len(eio.sockets) == 1

        # Missing or invalid Sec-WebSocket-* headers on an existing sid upgrade must return 400, not 500.
        for headers in (
            {"Upgrade": "websocket", "Connection": "Upgrade"},
            {
                "Upgrade": "websocket",
                "Connection": "keep-alive, Upgrade",
                "Sec-WebSocket-Version": "13",
            },
            {
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            },
            {
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Version": "99",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            },
        ):
            status, body = _raw_http_get(port, upgrade_path, headers)
            assert status == 400
            assert b"Invalid websocket upgrade" in body
            assert len(eio.sockets) == 1

        # Even a transport=polling GET with Upgrade+Connection: Upgrade and bad Sec-WebSocket-* returns 400.
        status, body = _raw_http_get(
            port,
            f"/socket.io/?EIO=4&transport=polling&sid={poll_sid}",
            {"Upgrade": "websocket", "Connection": "Upgrade"},
        )
        assert status == 400
        assert b"Invalid websocket upgrade" in body
        assert len(eio.sockets) == 1

        # The existing polling session remains healthy and can still perform a valid WS upgrade.
        ws_upgrade = simple_websocket.Client.connect(
            f"ws://127.0.0.1:{port}{upgrade_path}"
        )
        try:
            ws_upgrade.send("2probe")
            assert ws_upgrade.receive(timeout=3) == "3probe"
            ws_upgrade.send("5")

            # A duplicate WS upgrade attempt on the already-upgraded sid returns 400 (not 500).
            dup_status, dup_body = _raw_http_get(
                port,
                upgrade_path,
                {
                    "Upgrade": "websocket",
                    "Connection": "Upgrade",
                    "Sec-WebSocket-Version": "13",
                    "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                },
            )
            assert dup_status == 400
            assert b"Invalid websocket upgrade" in dup_body
        finally:
            ws_upgrade.close()

        for _ in range(30):
            if len(eio.sockets) == 0:
                break
            time.sleep(0.02)
        assert len(eio.sockets) == 0
    finally:
        for sid, sock in list(eio.sockets.items()):
            eio.sockets.pop(sid, None)
            sock.close(wait=False, abort=True, reason=eio.reason.SERVER_DISCONNECT)
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

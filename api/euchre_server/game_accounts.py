"""Euchre-owned write exclusion and idempotent account cleanup."""

from contextlib import nullcontext
import copy
from datetime import datetime
from functools import wraps
import inspect
import json
import secrets
import sys
import threading
from urllib.parse import parse_qs
from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, select
from sqlalchemy.exc import SQLAlchemyError
from wsproto.utilities import ProtocolError as WebSocketProtocolError
from euchre_server.extensions import db
from euchre_server.account_contracts import AccountsUnavailable
from euchre_server.time_utils import utcnow

metadata = MetaData()
_MISSING = object()
receipts = {
    "euchre": Table(
        "euchre_account_deletions",
        metadata,
        Column("user_id", Integer, primary_key=True),
        Column("request_id", String(32), nullable=False),
        Column("deleted_at", DateTime, nullable=False),
    )
}
versions = {
    "euchre": Table(
        "euchre_account_schema_version",
        metadata,
        Column("version", String(32), primary_key=True),
    )
}


def is_deleted(user_id, game=None):
    return bool(
        user_id
        and db.session.execute(
            select(receipts["euchre"].c.user_id).where(
                receipts["euchre"].c.user_id == user_id
            )
        ).first()
    )


class GameGate:
    """Thread-aware reentrant gate; never held during identity validation."""

    def __init__(self):
        self.lock = threading.RLock()
        self._owner = None
        self.depth = 0

    @property
    def owner(self):
        ident = threading.get_ident()
        return ident if self._owner == ident else None

    def _is_owned(self):
        return self._owner == threading.get_ident()

    def __enter__(self):
        self.lock.acquire()
        self._owner = threading.get_ident()
        self.depth += 1
        return self

    def __exit__(self, *args):
        self.depth -= 1
        if not self.depth:
            self._owner = None
        self.lock.release()


def game_lock():
    return current_app.extensions.get("game_account_gate", nullcontext())


def euchre_lock():
    native = threading.RLock()

    # __enter__ can be called by concurrent threads: do not store their
    # contexts on the shared lock object.
    class Composite:
        def __enter__(self):
            self_gate = game_lock()
            self_gate.__enter__()
            try:
                native.acquire()
            except BaseException:
                self_gate.__exit__(*sys.exc_info())
                raise
            return self

        def __exit__(self, *args):
            try:
                native.release()
            finally:
                game_lock().__exit__(*args)

    return Composite()


def accounts_available(user_id):
    if not user_id or not current_app.extensions.get("remote_accounts_enabled"):
        return True
    from euchre_server.account_access import accounts

    try:
        accounts().public_profiles([user_id])
        return True
    except AccountsUnavailable:
        return False


def _receipt(game, user_id, request_id):
    if not db.session.execute(
        select(receipts[game].c.user_id).where(receipts[game].c.user_id == user_id)
    ).first():
        db.session.execute(
            receipts[game]
            .insert()
            .values(
                user_id=user_id, request_id=request_id, deleted_at=utcnow()
            )
        )


def _scrub_euchre(snapshot, user_id):
    tokens = set()
    seated_human_removed = False
    for index, member in enumerate(snapshot["seats"]):
        if member and member.get("userId") == user_id:
            if not member.get("bot"):
                seated_human_removed = True
            if member.get("token"):
                tokens.add(member["token"])
            snapshot["seats"][index] = (
                dict(name=f"Bot {index + 1}", icon="robot", bot=True)
                if snapshot.get("game")
                else None
            )
    for token, member in list(snapshot.get("unseated", {}).items()):
        if member.get("userId") == user_id:
            tokens.add(token)
            snapshot["unseated"].pop(token)
    remaining = []
    for member in snapshot.get("participants", []):
        if member.get("userId") == user_id:
            tokens.add(member.get("token"))
        else:
            remaining.append(member)
    snapshot["participants"] = remaining
    tokens.discard(None)
    for index, team in enumerate(snapshot.get("teams", [])):
        if team.get("captain") in tokens:
            team.update(captain=None, name=f"Team {index + 1}", named=False)
    if snapshot.get("host") in tokens:
        snapshot["host"] = None
    if tokens and snapshot.get("game"):
        snapshot["game"]["message"] = "The table was updated."
    return tokens, seated_human_removed


def _finalize_euchre_cleanup(effects):
    from euchre_server import euchre_multiplayer as mp

    user_id, cleaned_tables, all_tokens = effects
    socketio = current_app.extensions.get("socketio")
    identities = current_app.extensions.get("game_socket_identities", {})
    active_sockets = current_app.extensions.get("game_active_sockets")
    socket_cap_lock = current_app.extensions.get("game_socket_cap_lock")
    spectated_codes = set()
    for sid, client in list(mp._clients.items()):
        if client.get("userId") == user_id or (
            client.get("token") and client.get("token") in all_tokens
        ):
            if client.get("code") and not client.get("token"):
                spectated_codes.add(client["code"])
            mp._clients.pop(sid, None)
            identities.pop((mp.NS, sid), None)
            if active_sockets is not None and socket_cap_lock is not None:
                with socket_cap_lock:
                    active_sockets.discard((mp.NS, sid))
            if socketio:
                socketio.server.disconnect(sid, namespace=mp.NS)
    publish = current_app.extensions.get("euchre_publish_table")
    cleaned_codes = set()
    for code, snapshot, tokens in cleaned_tables:
        cleaned_codes.add(code)
        for token in tokens:
            mp._disconnections.pop(token, None)
            mp.cancel_idle(token)
            mp.cancel_lobby_departure(code, token)
        if snapshot["status"] == "closed":
            mp.clear_lobby_disconnects(code)
            mp.cancel_table_job(code)
        if code in mp._tables or snapshot["status"] == "playing":
            mp._tables[code] = snapshot
        if publish:
            publish(snapshot)
    if publish:
        for code in spectated_codes - cleaned_codes:
            table = mp._tables.get(code)
            if table and table.get("status") in ("playing", "finished"):
                publish(table)


def _cleanup_euchre(user_id, *, defer_effects=False):
    from euchre_server.models import (
        EuchreGameResult,
        EuchreTable,
        EuchreAchievementState,
        EuchreSavedGame,
    )
    from euchre_server import euchre_multiplayer as mp

    codes = set(mp._tables)
    rows = {row.code: row for row in EuchreTable.query}
    codes.update(rows)
    cleaned_tables = []
    all_tokens = set()
    for code in codes:
        snapshot = (
            copy.deepcopy(mp._tables[code])
            if code in mp._tables
            else json.loads(rows[code].snapshot)
        )
        tokens, seated_human_removed = _scrub_euchre(snapshot, user_id)
        if not tokens:
            continue
        all_tokens.update(tokens)
        mp.captains(snapshot)
        mp.migrate_host(snapshot)
        mp.apply_table_transitions(
            snapshot, departed_seated_human=seated_human_removed
        )
        if code in rows:
            rows[code].snapshot = json.dumps(snapshot)
            rows[code].updated_at = utcnow()
        cleaned_tables.append((code, snapshot, tokens))
    EuchreGameResult.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    EuchreSavedGame.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    EuchreAchievementState.query.filter_by(user_id=user_id).delete(
        synchronize_session=False
    )
    effects = (user_id, cleaned_tables, all_tokens)
    if not defer_effects:
        _finalize_euchre_cleanup(effects)
    return effects


def _prime_identity():
    from euchre_server.account_access import accounts

    port = accounts()
    g.pop("cards_account_event_primed", None)
    port.refresh()
    user = port.cookie_user()
    token = request.headers.get("Authorization", "")
    if not user and token.startswith("Bearer "):
        user = port.legacy_user(token[7:].strip())
    if not user and request.args.get("auth_token"):
        user = port.legacy_user(request.args["auth_token"])
    g.cards_account_event_primed = True
    if user:
        g.current_user = user
    return user


def register_private_game_api(app):
    blueprint = Blueprint(
        "private_game_accounts", __name__, url_prefix="/_internal/games/v1"
    )

    @blueprint.post("/euchre/delete-user")
    def delete_user():
        expected = app.config["GAME_ACCOUNT_TOKENS"]["euchre"]
        token = request.headers.get("Authorization", "")
        if (
            request.headers.get("X-Cards-Service") != "accounts"
            or len(token) > 1024
            or not token.startswith("Bearer ")
            or not secrets.compare_digest(
                token[7:].encode("utf-8"), expected.encode("utf-8")
            )
        ):
            return jsonify(error="Unauthorized"), 401
        from euchre_server.account_http import body
        from euchre_server.schema import schema_ready

        if not schema_ready():
            return jsonify(error="Game schema is not ready"), 503
        data = body()
        user_id, request_id = data.get("user_id"), data.get("request_id")
        if type(user_id) is not int or not 0 < user_id < 2**63:
            return jsonify(error="Invalid user ID"), 400
        if (
            not isinstance(request_id, str)
            or len(request_id) != 32
            or any(c not in "0123456789abcdef" for c in request_id)
        ):
            return jsonify(error="Invalid request ID"), 400
        with game_lock():
            if not is_deleted(user_id):
                try:
                    effects = _cleanup_euchre(user_id, defer_effects=True)
                    _receipt("euchre", user_id, request_id)
                    db.session.commit()
                except (SQLAlchemyError, ValueError, KeyError, TypeError):
                    db.session.rollback()
                    return jsonify(error="Cleanup will retry"), 503
                _finalize_euchre_cleanup(effects)
            return jsonify(version=1, deleted=True, request_id=request_id)

    @blueprint.after_request
    def no_store(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    app.register_blueprint(blueprint)


def install_runtime(app):
    app.extensions["game_account_gate"] = GameGate()
    app.extensions["remote_accounts_enabled"] = True
    app.extensions["game_socket_identities"] = {}
    app.extensions["game_active_sockets"] = set()
    app.extensions["game_socket_cap_lock"] = threading.Lock()
    register_private_game_api(app)

    @app.before_request
    def prepare():
        if request.path.startswith("/_internal/") or request.endpoint in {
            None,
            "health",
            "ready",
        }:
            return None
        from euchre_server.schema import schema_ready

        if not schema_ready():
            return jsonify(error="Game schema is not ready"), 503
        db.session.rollback()
        user = _prime_identity()
        if request.endpoint in {
            "euchre_stats.save_results",
            "euchre_stats.achievement_state",
            "euchre_stats.save_game",
            "euchre_stats.saved_game",
            "euchre_stats.saved_game_list",
            "euchre_stats.saved_guest_lobbies",
        }:
            gate = app.extensions["game_account_gate"]
            gate.__enter__()
            g.cards_game_gate = gate
            if user and is_deleted(user.id):
                return jsonify(error="Your account is no longer available."), 401

    @app.teardown_request
    def finish(error):
        gate = g.pop("cards_game_gate", None)
        if gate:
            gate.__exit__(None, None, None)
        g.pop("cards_account_event_primed", None)
        g.pop("cards_remote_accounts", None)


def install_socket_dispatch(socketio):
    original = socketio.on

    def on(event, namespace=None, **options):
        decorate = original(event, namespace=namespace, **options)

        def register(handler):
            accepts_positional = True
            if event in ("connect", "disconnect"):
                try:
                    sig = inspect.signature(handler)
                    accepts_positional = any(
                        p.kind
                        in (
                            inspect.Parameter.POSITIONAL_ONLY,
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                            inspect.Parameter.VAR_POSITIONAL,
                        )
                        for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_positional = True

            @wraps(handler)
            def wrapped(*args, **kwargs):
                identities = current_app.extensions["game_socket_identities"]
                active_sockets = current_app.extensions["game_active_sockets"]
                socket_cap_lock = current_app.extensions["game_socket_cap_lock"]
                key = (namespace, request.sid)
                call_args = args if accepts_positional else ()
                if event == "disconnect":
                    with socket_cap_lock:
                        active_sockets.discard(key)
                    with game_lock():
                        identities.pop(key, None)
                        return handler(*call_args, **kwargs)
                reserved = False
                accepted = False
                if event == "connect":
                    max_connections = int(
                        current_app.config.get("MAX_SOCKET_CONNECTIONS", 96)
                    )
                    with socket_cap_lock:
                        if (
                            key not in active_sockets
                            and len(active_sockets) >= max_connections
                        ):
                            from socketio.exceptions import ConnectionRefusedError

                            raise ConnectionRefusedError(
                                "The multiplayer service is busy. Please try again in a moment.",
                                {"code": "SERVER_BUSY"},
                            )
                        active_sockets.add(key)
                        reserved = True
                try:
                    from euchre_server.schema import schema_ready

                    if not schema_ready():
                        return (
                            False
                            if event == "connect"
                            else {"ok": False, "error": "Game service is not ready."}
                        )
                    db.session.rollback()
                    known_guest = (
                        event != "connect"
                        and identities.get(key, _MISSING) is None
                    )
                    if known_guest:
                        g.cards_remote_accounts = {
                            "session": {
                                "user": None,
                                "session": None,
                                "valid_origin": False,
                                "valid_csrf": False,
                            }
                        }
                        g.cards_account_event_primed = True
                    user = None if known_guest else _prime_identity()
                    db.session.rollback()
                    with game_lock():
                        if user and is_deleted(user.id):
                            return (
                                False
                                if event == "connect"
                                else {
                                    "ok": False,
                                    "error": "Your account is no longer available.",
                                }
                            )
                        expected = identities.get(key)
                        if (
                            event != "connect"
                            and expected
                            and (not user or user.id != expected)
                        ):
                            return {
                                "ok": False,
                                "error": "Your account changed. Sign in again to rejoin this table.",
                            }
                        result = handler(*call_args, **kwargs)
                        if event == "connect" and result is not False:
                            identities[key] = user.id if user else None
                            accepted = True
                        return result
                finally:
                    if reserved and not accepted:
                        with socket_cap_lock:
                            active_sockets.discard(key)
                    g.pop("cards_account_event_primed", None)
                    g.pop("cards_remote_accounts", None)

            return decorate(wrapped)

        return register

    socketio.on = on


def _has_connected_namespace(server, eio_sid):
    for namespace in list(server.manager.get_namespaces()):
        if server.manager.sid_from_eio_sid(eio_sid, namespace):
            return True
    return False


def _close_eio_session(eio, eio_sid, socket_cap_lock, server=None):
    with socket_cap_lock:
        eio_socket = eio.sockets.pop(eio_sid, None)
    if eio_socket is not None:
        eio_socket.close(
            wait=False,
            abort=False,
            reason=eio.reason.SERVER_DISCONNECT,
        )
    if server is not None:
        server.environ.pop(eio_sid, None)


def _has_websocket_upgrade_headers(environ):
    upgrade = (environ.get("HTTP_UPGRADE") or "").lower()
    connections = [
        part.strip().lower()
        for part in (environ.get("HTTP_CONNECTION") or "").split(",")
    ]
    return upgrade == "websocket" and "upgrade" in connections


def install_engineio_guard(socketio, app):
    server = socketio.server
    eio = server.eio
    active_sockets = app.extensions["game_active_sockets"]
    socket_cap_lock = app.extensions["game_socket_cap_lock"]
    connect_lock_tls = threading.local()

    def bad_websocket_request(message="Invalid websocket upgrade"):
        bad = eio._bad_request(message)
        bad["headers"] = [
            *bad["headers"],
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ]
        return bad

    def send_bad_websocket_request(
        environ, start_response, message="Invalid websocket upgrade"
    ):
        bad = bad_websocket_request(message)
        cors_headers = []
        if eio.cors_allowed_origins != []:
            origin = environ.get("HTTP_ORIGIN")
            allowed_origins = (
                eio._cors_allowed_origins(environ) if origin else None
            )
            if not origin or allowed_origins is None or origin in allowed_origins:
                cors_headers = eio._cors_headers(environ)
        start_response(bad["status"], bad["headers"] + cors_headers)
        return [bad["response"]]

    original_eio_handle_request = eio.handle_request

    def guarded_eio_handle_request(environ, start_response):
        if environ.get("REQUEST_METHOD") == "GET":
            query = parse_qs(environ.get("QUERY_STRING", ""))
            sid = query["sid"][0] if "sid" in query else None
            transport = query.get("transport", ["polling"])[0]
            if sid is not None:
                if transport == "websocket" and not _has_websocket_upgrade_headers(
                    environ
                ):
                    return send_bad_websocket_request(environ, start_response)
                upgrade_header = (environ.get("HTTP_UPGRADE") or "").lower()
                if (
                    _has_websocket_upgrade_headers(environ)
                    or upgrade_header == "websocket"
                ):
                    with socket_cap_lock:
                        sock = eio.sockets.get(sid)
                    if sock is not None and (
                        getattr(sock, "upgraded", False)
                        or getattr(sock, "upgrading", False)
                    ):
                        return send_bad_websocket_request(
                            environ, start_response
                        )
        response_started = False

        def tracking_start_response(*args, **kwargs):
            nonlocal response_started
            response_started = True
            return start_response(*args, **kwargs)

        try:
            return original_eio_handle_request(environ, tracking_start_response)
        except WebSocketProtocolError:
            if response_started:
                raise
            return send_bad_websocket_request(environ, start_response)

    eio.handle_request = guarded_eio_handle_request

    original_eio_handle_connect = eio._handle_connect

    def guarded_eio_handle_connect(
        environ, start_response, transport, jsonp_index=None
    ):
        if transport == "websocket" and not _has_websocket_upgrade_headers(environ):
            return bad_websocket_request()
        max_connections = int(app.config.get("MAX_SOCKET_CONNECTIONS", 96))
        socket_cap_lock.acquire()
        connect_lock_tls.held = True
        connect_lock_tls.eio_sid = None
        failed = False
        try:
            for stale_sid, stale_sock in list(eio.sockets.items()):
                if stale_sock.closed:
                    eio.sockets.pop(stale_sid, None)
            active_eio = sum(
                1
                for sock in list(eio.sockets.values())
                if not sock.closed and not sock.closing
            )
            test_only_sessions = set()
            for ns, sid in active_sockets:
                eio_sid = server.manager.eio_sid_from_sid(sid, ns)
                if eio_sid is None or eio_sid not in eio.sockets:
                    test_only_sessions.add(eio_sid or (ns, sid))
            if active_eio + len(test_only_sessions) >= max_connections:
                connect_lock_tls.held = False
                socket_cap_lock.release()
                return {
                    "status": "503 SERVICE UNAVAILABLE",
                    "headers": [("Content-Type", "application/json")],
                    "response": json.dumps(
                        {
                            "error": "The multiplayer service is busy. Please try again in a moment.",
                            "code": "SERVER_BUSY",
                        }
                    ).encode("utf-8"),
                }
            return original_eio_handle_connect(
                environ, start_response, transport, jsonp_index
            )
        except WebSocketProtocolError:
            failed = True
            if transport == "websocket":
                return bad_websocket_request()
            raise
        except BaseException:
            failed = True
            raise
        finally:
            if getattr(connect_lock_tls, "held", False):
                connect_lock_tls.held = False
                socket_cap_lock.release()
            eio_sid = getattr(connect_lock_tls, "eio_sid", None)
            connect_lock_tls.eio_sid = None
            if eio_sid is not None and (transport == "websocket" or failed):
                with socket_cap_lock:
                    still_present = (
                        eio_sid in eio.sockets or eio_sid in server.environ
                    )
                if still_present:
                    _close_eio_session(
                        eio, eio_sid, socket_cap_lock, server=server
                    )

    eio._handle_connect = guarded_eio_handle_connect

    original_eio_connect_handler = eio.handlers.get("connect")

    def guarded_eio_connect_handler(sid, environ):
        if getattr(connect_lock_tls, "held", False):
            connect_lock_tls.eio_sid = sid
            connect_lock_tls.held = False
            socket_cap_lock.release()
        if original_eio_connect_handler is not None:
            return original_eio_connect_handler(sid, environ)
        return None

    eio.on("connect", guarded_eio_connect_handler)

    original_eio_disconnect_handler = eio.handlers.get("disconnect")

    def guarded_eio_disconnect_handler(sid, reason=None):
        with socket_cap_lock:
            eio.sockets.pop(sid, None)
        if original_eio_disconnect_handler is not None:
            return original_eio_disconnect_handler(sid, reason)
        return None

    eio.on("disconnect", guarded_eio_disconnect_handler)

    original_sio_handle_connect = server._handle_connect

    def guarded_sio_handle_connect(eio_sid, namespace, data):
        if eio_sid not in server.environ:
            return
        normalized_ns = namespace or "/"
        original_sio_handle_connect(eio_sid, namespace, data)
        if not server.manager.sid_from_eio_sid(
            eio_sid, normalized_ns
        ) and not _has_connected_namespace(server, eio_sid):
            _close_eio_session(eio, eio_sid, socket_cap_lock, server=server)

    server._handle_connect = guarded_sio_handle_connect

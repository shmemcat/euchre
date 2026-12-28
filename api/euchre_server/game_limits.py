"""Per-player creation and unfinished-game limits for this single worker."""

import time
from urllib.parse import parse_qs
import uuid
from flask import current_app, jsonify, request
from werkzeug.http import dump_cookie, parse_cookie


class GameLimit(ValueError):
    def __init__(self, message, code="GAME_LIMIT", status=409):
        super().__init__(message)
        self.code, self.status = code, status


def _valid_guest_key(key):
    return (
        isinstance(key, str)
        and len(key) == 32
        and all(c in "0123456789abcdef" for c in key)
    )


def principal(user_id=None):
    if user_id:
        return f"account:{user_id}"
    cookie = current_app.name + "_game_guest"
    key = request.cookies.get(cookie)
    if _valid_guest_key(key):
        return "guest:" + key
    # Socket clients share their handshake environ until they reconnect.
    key = request.environ.setdefault("games.limit_guest", uuid.uuid4().hex)
    return "guest:" + key


def ensure_capacity(count, *, player=None):
    limit = current_app.config.get("MAX_IN_PROGRESS_GAMES", 20)
    if count >= limit:
        subject = f"{player} has" if player else "You have"
        raise GameLimit(
            f"{subject} {limit} games in progress. Finish or concede one to make room."
        )


def check_creation(key, count=0):
    ensure_capacity(count)
    now = time.monotonic()
    recent = current_app.extensions.setdefault("game_creation_times", {})
    for owner in list(recent):
        recent[owner] = [t for t in recent[owner] if t > now - 60]
        if not recent[owner]:
            del recent[owner]
    times = recent.setdefault(key, [])
    limit = current_app.config.get("GAME_CREATIONS_PER_MINUTE", 5)
    if len(times) >= limit:
        raise GameLimit(
            f"Please wait a minute before creating another game or lobby. You can create up to {limit} per minute.",
            "CREATION_RATE_LIMIT",
            429,
        )
    times.append(now)


def register_limits(app):
    @app.errorhandler(GameLimit)
    def rejected(error):
        response = jsonify(error=str(error), code=error.code)
        if error.status == 429:
            response.headers["Retry-After"] = "60"
        return response, error.status

    @app.after_request
    def guest_cookie(response):
        key = request.environ.get("games.limit_guest")
        if key:
            response.set_cookie(
                app.name + "_game_guest",
                key,
                httponly=True,
                secure=app.config.get("CARDS_PUBLIC_URL", "").startswith("https:"),
                samesite="Lax",
                max_age=365 * 86400,
            )
        return response

    cookie_name = app.name + "_game_guest"
    inner_wsgi = app.wsgi_app

    def guest_cookie_wsgi(environ, start_response):
        path = environ.get("PATH_INFO") or ""
        guest_key = None
        if (
            (path == "/socket.io" or path.startswith("/socket.io/"))
            and environ.get("REQUEST_METHOD") == "GET"
        ):
            qs = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
            if qs.get("transport") == ["polling"] and "sid" not in qs:
                existing = parse_cookie(environ).get(cookie_name)
                if not _valid_guest_key(existing):
                    guest_key = environ.setdefault(
                        "games.limit_guest", uuid.uuid4().hex
                    )
        if not guest_key:
            return inner_wsgi(environ, start_response)

        def wrapped_start_response(status, headers, exc_info=None):
            if status.startswith("200"):
                cookie_header = dump_cookie(
                    cookie_name,
                    guest_key,
                    max_age=365 * 86400,
                    path="/",
                    httponly=True,
                    secure=app.config.get("CARDS_PUBLIC_URL", "").startswith(
                        "https:"
                    ),
                    samesite="Lax",
                )
                headers = [*headers, ("Set-Cookie", cookie_header)]
            return start_response(status, headers, exc_info)

        return inner_wsgi(environ, wrapped_start_response)

    app.wsgi_app = guest_cookie_wsgi


def open_games(key):
    import json
    from .models import EuchreSavedGame, EuchreTable
    from .storage_cleanup import table_status_expr

    count = 0
    if key.startswith("account:"):
        count = EuchreSavedGame.query.filter(
            EuchreSavedGame.user_id == int(key.split(":")[1]),
            EuchreSavedGame.game["phase"].as_string() != "game_over",
        ).count()
    for row in EuchreTable.query.filter(table_status_expr() == "playing"):
        table = json.loads(row.snapshot)
        if (
            table.get("status") != "playing"
            or not table.get("game")
            or table["game"]["phase"] == "game_over"
        ):
            continue
        count += any(
            not s.get("bot")
            and (f"account:{s['userId']}" if s.get("userId") else s.get("guestKey"))
            == key
            for s in table.get("seats", [])
            if s
        )
    return count

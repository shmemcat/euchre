"""Private Euchre tables on the dedicated service; a single worker owns timers.

Only the server deals, validates moves and records multiplayer results. Public
snapshots never contain seat credentials, account IDs, kitty or opponents' cards.
"""

from euchre_server.runtime import runtime_state

import copy
import hashlib
import json
import secrets
import threading
import time
from datetime import datetime, timezone

from euchre_server.game_accounts import euchre_lock, is_deleted
from flask import request
from euchre_server.account_access import (
    accounts,
    current_session,
    session_user,
    valid_origin,
)
from euchre_server.account_contracts import AccountsUnavailable
from euchre_server.extensions import db
from euchre_server.models import EuchreTable, EuchreGameResult
from euchre_server.euchre_engine import new_game, apply_action, bot_action
from euchre_server.achievements import multiplayer_evidence
from euchre_server.time_utils import utcnow

NS = "/euchre"
TTL_SECONDS = 20 * 60
LOBBY_RECONNECT_SECONDS = 120
_tables = runtime_state("euchre.tables")
_clients = runtime_state("euchre.clients")
_jobs = runtime_state("euchre.jobs")
_disconnections = runtime_state("euchre.disconnections")
# Legacy handles are cancelled on table access; no new expiry jobs are created.
_idle = runtime_state("euchre.idle")
_empty_lobbies = runtime_state("euchre.empty_lobbies")
_lobby_departures = runtime_state("euchre.lobby_departures")
_lock = runtime_state("euchre.lock", euchre_lock)


class CancelableTimer:
    """Thread-safe one-shot timer; callbacks re-check cancellation under _lock."""

    def __init__(self, delay, callback):
        self.delay = max(0.0, float(delay))
        self._callback = callback
        self._state_lock = threading.Lock()
        self._cancelled = False
        self._timer = None

    @property
    def cancelled(self):
        with self._state_lock:
            return self._cancelled

    def cancel(self):
        with self._state_lock:
            self._cancelled = True
            timer = self._timer
        if timer is not None:
            timer.cancel()

    def __call__(self):
        if self.cancelled:
            return
        self._callback(self)

    def start(self):
        with self._state_lock:
            if self._cancelled:
                return self
            timer = threading.Timer(self.delay, self)
            timer.daemon = True
            self._timer = timer
            timer.start()
        return self


def _start_timer(job):
    return job.start()


def _cancel_job(job):
    cancel = getattr(job, "cancel", None)
    if callable(cancel):
        cancel()


def cancel_idle(token):
    timer = _idle.pop(token, None)
    for job in (timer or {}).get("jobs", []):
        _cancel_job(job)


def cancel_lobby_departure(code, token):
    job = _lobby_departures.pop((code, token), None)
    if job is not None:
        if _empty_lobbies.get(code) is job:
            _empty_lobbies.pop(code, None)
        _cancel_job(job)


def cancel_empty_lobby(code):
    job = _empty_lobbies.pop(code, None)
    if job is not None and job not in _lobby_departures.values():
        _cancel_job(job)


def clear_lobby_disconnects(code):
    for membership in [key for key in _lobby_departures if key[0] == code]:
        job = _lobby_departures.pop(membership, None)
        if job is not None:
            _cancel_job(job)
    job = _empty_lobbies.pop(code, None)
    if job is not None:
        _cancel_job(job)


def cancel_table_job(code):
    job = _jobs.pop(code, None)
    if job is not None:
        _cancel_job(job)


def cancel_all_timers():
    for store in (_jobs, _empty_lobbies, _lobby_departures):
        for key in list(store):
            job = store.pop(key, None)
            if job is not None:
                _cancel_job(job)
    for token in list(_idle):
        cancel_idle(token)


def save(table):
    table["touched"] = time.time()
    if table["status"] == "closed":
        table.setdefault("_closed_at", table["touched"])
    row = db.session.get(EuchreTable, table["code"])
    if row is None:
        row = EuchreTable(code=table["code"])
        db.session.add(row)
    row.snapshot = json.dumps(table)
    row.updated_at = utcnow()
    db.session.commit()


def get_table(code):
    if not isinstance(code, str):
        raise ValueError("Enter a lobby code.")
    code = code.strip().upper()
    table = _tables.get(code)
    if not table:
        row = db.session.get(EuchreTable, code)
        if row:
            table = json.loads(row.snapshot)
            _tables[code] = table
    if not table or table.get("_storage_pruned") or (
        table["status"] == "closed" and time.time() - table["touched"] > TTL_SECONDS
    ):
        raise ValueError("Lobby not found or expired.")
    table.setdefault("unseated", {})
    table.setdefault(
        "defaultDifficulty",
        (
            table.get("difficulty")
            if table.get("difficulty") in ("hard", "harder", "hardest")
            else "hard"
        ),
    )
    return table


def text(value, label, maximum):
    if not isinstance(value, str):
        raise ValueError(f"Enter {label}.")
    value = " ".join(value.split())
    if not 1 <= len(value) <= maximum or any(ord(c) < 32 for c in value):
        raise ValueError(f"Use 1–{maximum} characters for {label}.")
    return value


def connected(token):
    return isinstance(token, str) and any(
        c.get("token") == token for c in _clients.values()
    )


def seat_for(table, token):
    if not isinstance(token, str) or not token:
        return None
    return next(
        (
            i
            for i, s in enumerate(table["seats"])
            if s and s.get("token") == token
        ),
        None,
    )


def member_for(table, token):
    if not isinstance(token, str) or not token:
        return None
    index = seat_for(table, token)
    return (
        table["seats"][index]
        if index is not None
        else table.get("unseated", {}).get(token)
    )


def members(table):
    return [s for s in table["seats"] if s and s.get("token")] + list(
        table.get("unseated", {}).values()
    )


def reserved_members(table):
    return [s for s in table["seats"] if s and s.get("token")] + [
        s for s in table.get("unseated", {}).values() if s.get("reserved", True)
    ]


def captains(table):
    # Earliest human on each partnership has naming rights. Transfer on departure.
    for side in range(2):
        humans = [
            s
            for i, s in enumerate(table["seats"])
            if i % 2 == side and s and s.get("token") and not s.get("bot")
        ]
        table["teams"][side]["captain"] = (
            min(humans, key=lambda s: s["joined"])["token"] if humans else None
        )


def migrate_host(table):
    humans = [s for s in members(table) if not s.get("bot")]
    seated = [s for s in table["seats"] if s and s.get("token") and not s.get("bot")]
    if table["status"] in ("playing", "finished"):
        humans = seated
    if not any(s["token"] == table["host"] for s in humans):
        candidates = [s for s in humans if connected(s["token"])] or humans
        table["host"] = (
            min(candidates, key=lambda s: s.get("lobbyJoined", s["joined"]))["token"]
            if candidates
            else None
        )


def action_token(table, token):
    """Presence and lobby updates do not change a player's game decision."""
    index = seat_for(table, token)
    g = table["game"]
    if index is None or not g:
        return None
    context = [
        table["code"],
        token,
        table["status"],
        bool(table["seats"][index].get("bot")),
        g["id"],
        g["handNumber"],
        g["phase"],
        g["turn"],
        g["passes"],
        len(g["completedTricks"]),
        g["trick"],
        g["hands"][index],
        g["trump"],
        g["maker"],
        g["alone"],
    ]
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()


def action_is_current(table, token, data):
    revision = data.get("revision")
    if type(revision) is not int or not 0 <= revision <= table["revision"]:
        return False
    if "actionToken" in data:
        return isinstance(data["actionToken"], str) and data[
            "actionToken"
        ] == action_token(table, token)
    return revision == table["revision"]


def spectators_for(table, viewer_user_id=None):
    if table.get("status") not in ("playing", "finished"):
        return dict(users=[], guestCount=0)
    seated_user_ids = {
        s["userId"]
        for s in table["seats"]
        if s and s.get("token") and not s.get("bot") and s.get("userId") is not None
    }
    by_user = {}
    guest_principals = set()
    guest_anonymous = 0
    for client in _clients.values():
        if client.get("code") != table["code"]:
            continue
        if seat_for(table, client.get("token")) is not None:
            continue
        uid = client.get("userId")
        if uid is not None:
            if uid in seated_user_ids:
                continue
            by_user[uid] = dict(
                name=client.get("name") or "Player",
                icon=client.get("icon") or "user",
                you=viewer_user_id is not None and uid == viewer_user_id,
            )
        else:
            principal = client.get("principal")
            if principal:
                guest_principals.add(principal)
            else:
                guest_anonymous += 1
    users = sorted(
        by_user.values(),
        key=lambda u: (not u["you"], u["name"].casefold(), u["name"]),
    )
    return dict(users=users, guestCount=len(guest_principals) + guest_anonymous)


def public(table, token, viewer_user_id=None):
    mine = seat_for(table, token)
    seats = []
    for i, s in enumerate(table["seats"]):
        seats.append(
            dict(
                index=i,
                status="empty" if s is None else "ai" if s.get("bot") else "human",
                name=s["name"] if s else "Waiting…",
                icon=s.get("icon", "user") if s else "user",
                mine=mine == i,
                host=bool(s and s.get("token") and s["token"] == table["host"]),
                connected=bool(s and s.get("token") and connected(s["token"])),
            )
        )
    return dict(
        code=table["code"],
        status=table["status"],
        seats=seats,
        seat=mine,
        isMember=member_for(table, token) is not None,
        memberName=(member_for(table, token) or {}).get("name", ""),
        needsName=not (member_for(table, token) or {}).get("named", True),
        unseated=[
            dict(
                name=s["name"],
                mine=s["token"] == token,
                host=s["token"] == table["host"],
                connected=connected(s["token"]),
                reserved=s.get("reserved", True),
            )
            for s in table.get("unseated", {}).values()
        ],
        isHost=bool(token and table["host"] == token),
        revision=table["revision"],
        actionToken=action_token(table, token),
        teams=[
            dict(
                name=t["name"],
                canName=bool(token and t["captain"] == token),
                named=t["named"],
            )
            for t in table["teams"]
        ],
        gameId=table["game"]["id"] if table["game"] else None,
        difficulty=table["difficulty"],
        defaultDifficulty=table["defaultDifficulty"],
        idleWarning=False,
        closedReason=table.get("closedReason"),
        removedReason=next(
            (
                p.get("removedReason")
                for p in table["participants"]
                if p["token"] == token
            ),
            None,
        ),
        spectators=spectators_for(table, viewer_user_id),
    )


def game_view(table, token):
    seat = seat_for(table, token)
    if not table["game"]:
        return None
    spectating = seat is None
    seat = 0 if spectating else seat
    g = copy.deepcopy(table["game"])
    rotate = lambda s: (s - seat) % 4 if s is not None else None
    side = seat % 2
    # Null placeholders reveal counts, never identities. Own hand is always index 0.
    g["hands"] = [
        (
            list(g["hands"][(i + seat) % 4])
            if i == 0 and not spectating
            else [None] * len(g["hands"][(i + seat) % 4])
        )
        for i in range(4)
    ]
    g["kitty"] = []
    for key in ("turn", "dealer", "maker", "sittingOut"):
        g[key] = rotate(g[key])
    for p in g["trick"]:
        p["seat"] = rotate(p["seat"])
    for trick in g["completedTricks"]:
        trick["winner"] = rotate(trick["winner"])
        for p in trick["plays"]:
            p["seat"] = rotate(p["seat"])
    for r in g["results"]:
        r["maker"] = rotate(r["maker"])
        for trick in r.get("completedTricks", []):
            trick["winner"] = rotate(trick["winner"])
            for play in trick["plays"]:
                play["seat"] = rotate(play["seat"])
        for key in ("tricks", "points", "scores"):
            r[key] = [r[key][side], r[key][1 - side]]
    for key in ("scores", "tricks"):
        g[key] = [g[key][side], g[key][1 - side]]
    seats = [
        table["seats"][(i + seat) % 4] or dict(name="Departed player", bot=True)
        for i in range(4)
    ]
    g["seatNames"] = [s["name"] for s in seats]
    g["seatIcons"] = [s.get("icon", "user") for s in seats]
    g["humanSeats"] = [not s.get("bot") for s in seats]
    if g["phase"] == "round_complete":
        ready = g.get("nextHandReady", [False] * 4)
        g["nextHandReady"] = [
            ready[(i + seat) % 4] or bool(seats[i].get("bot")) for i in range(4)
        ]
    g["teamNames"] = [table["teams"][i]["name"] for i in (side, 1 - side)]
    g["playerName"] = seats[0]["name"]
    g["spectating"] = spectating
    participant = next((p for p in table["participants"] if p["token"] == token), None)
    if g["phase"] == "game_over" and participant and participant["conceded"]:
        g["conceded"] = True
        g["message"] = (
            "Your seat was replaced by a bot. Only finished games count toward your statistics."
        )
    if g["message"].startswith("Seat "):
        for i, s in enumerate(table["seats"]):
            g["message"] = g["message"].replace(f"Seat {i + 1} ", s["name"] + " ")
    return g


def record_results(table):
    g = table["game"]
    if g.get("cancelled"):
        return
    if g["phase"] != "game_over":
        return
    for p in table["participants"]:
        user_id = p.get("userId")
        if not user_id:
            continue
        if is_deleted(user_id):
            continue
        if EuchreGameResult.query.filter_by(user_id=user_id, game_id=g["id"]).first():
            continue
        side = p["seat"] % 2
        db.session.add(
            EuchreGameResult(
                user_id=user_id,
                game_id=g["id"],
                difficulty="multiplayer",
                won=not p["conceded"] and g["scores"][side] >= 10,
                conceded=p["conceded"],
                score=g["scores"][side],
                opponent_score=g["scores"][1 - side],
                marches=(
                    0
                    if p["conceded"]
                    else sum(
                        r["maker"] % 2 == side and not r["alone"] and r["tricks"][side] == 5
                        for r in g["results"]
                    )
                ),
                loners=(
                    0
                    if p["conceded"]
                    else sum(
                        r["maker"] == p["seat"] and r["alone"] and r["tricks"][side] == 5
                        for r in g["results"]
                    )
                ),
                euchres=(
                    0
                    if p["conceded"]
                    else sum(
                        r["maker"] % 2 != side and r["tricks"][1 - side] < 3
                        for r in g["results"]
                    )
                ),
                completed_at=datetime.fromisoformat(g["finishedAt"]).replace(
                    tzinfo=None
                ),
                achievement_data=multiplayer_evidence(table, p),
            )
        )
    if table["status"] != "closed":
        table["status"] = "finished"


def start_match(table, difficulty):
    from .game_limits import check_creation, ensure_capacity, open_games
    for member in table["seats"]:
        if member and member.get("token") and not member.get("bot"):
            key = f"account:{member['userId']}" if member.get("userId") else member.get("guestKey")
            if key:
                ensure_capacity(open_games(key), player=member["name"])
    if table.get("_has_started"):
        host = member_for(table, table["host"])
        check_creation(f"account:{host['userId']}" if host.get("userId") else host.get("guestKey", table["host"]))
    if any(s.get("reserved", True) for s in table.get("unseated", {}).values()):
        raise ValueError("Everyone in the group must choose a seat before starting.")
    if seat_for(table, table["host"]) is None:
        raise ValueError("Choose a seat before starting the game.")
    if difficulty not in ("easy", "medium", "hard", "harder", "hardest"):
        raise ValueError("Choose a bot difficulty.")
    table["difficulty"] = difficulty
    bot_number = 1
    for i, s in enumerate(table["seats"]):
        if s is None or not s.get("token"):
            table["seats"][i] = dict(name=f"Bot {bot_number}", icon="robot", bot=True)
            bot_number += 1
    table["participants"] = [
        dict(
            token=s["token"],
            userId=s.get("userId"),
            seat=i,
            conceded=False,
            utcOffsetMinutes=s.get("utcOffsetMinutes"),
        )
        for i, s in enumerate(table["seats"])
        if s.get("token")
    ]
    table.update(game=new_game(difficulty), status="playing", _has_started=True)


def apply_table_transitions(table, *, departed_seated_human=False):
    humans = [
        s for s in table["seats"] if s and s.get("token") and not s.get("bot")
    ]
    if (
        table["status"] == "playing"
        and table.get("game")
        and table["game"]["phase"] != "game_over"
        and len(humans) <= 1
        and (
            departed_seated_human
            or not humans
            or any(p.get("conceded") for p in table["participants"])
        )
    ):
        table["game"].update(
            phase="game_over",
            conceded=True,
            cancelled=True,
            finishedAt=datetime.now(timezone.utc).isoformat(),
            message="The game closed because everyone else conceded.",
        )
        table.update(
            status="closed",
            closedReason="one_player" if humans else "empty",
        )
    g = table.get("game")
    if g and g["phase"] == "round_complete":
        ready = g.setdefault("nextHandReady", [False] * 4)
        human_seats = [
            i
            for i, s in enumerate(table["seats"])
            if s and s.get("token") and not s.get("bot")
        ]
        if human_seats and all(ready[i] for i in human_seats):
            table["game"] = apply_action(g, dict(type="advance"))
            table["game"].pop("nextHandReady", None)
    elif g:
        g.pop("nextHandReady", None)
    table["revision"] += 1
    if table.get("game"):
        record_results(table)
    # Preserve the final result before closing the last human's lobby.
    if not any(not s.get("bot") for s in members(table)) or (
        table["status"] == "finished" and not humans
    ):
        table["status"] = "closed"
        table["host"] = None
    table["touched"] = time.time()
    if table["status"] == "closed":
        table.setdefault("_closed_at", table["touched"])


def job_state(table):
    g = table.get("game")
    if table.get("status") != "playing" or not g:
        return None
    phase = g["phase"]
    if phase in ("game_over", "round_complete"):
        return None
    turn = g["turn"]
    automatic = phase == "trick_complete" or bool(table["seats"][turn].get("bot"))
    if not automatic:
        return None
    return (
        g["id"],
        g["handNumber"],
        phase,
        turn,
        g["passes"],
        len(g["completedTricks"]),
        len(g["trick"]),
        g["trump"],
        g["maker"],
        g["alone"],
    )


def register_euchre_socket(socketio, app):

    def schedule_lobby_disconnect(
        code,
        token=None,
        *,
        delay=LOBBY_RECONNECT_SECONDS,
        track_empty=True,
        table=None,
    ):
        if (
            not code
            or not token
            or any(
                c.get("code") == code and c.get("token") == token
                for c in _clients.values()
            )
        ):
            return
        if table is None:
            try:
                table = get_table(code)
            except ValueError:
                return
        if table["status"] == "closed" or (
            table.get("game") and table["game"]["phase"] != "game_over"
        ):
            return
        membership = (code, token)
        cancel_lobby_departure(code, token)

        def close_empty(job):
            with app.app_context():
                try:
                    with _lock:
                        if job.cancelled or _lobby_departures.get(membership) is not job:
                            return
                        _lobby_departures.pop(membership, None)
                        last_departure = _empty_lobbies.get(code) is job
                        if last_departure:
                            _empty_lobbies.pop(code, None)
                        try:
                            current = get_table(code)
                        except ValueError:
                            return
                        if current["status"] == "closed" or (
                            current.get("game") and current["game"]["phase"] != "game_over"
                        ):
                            return
                        if any(
                            c.get("code") == code and c.get("token") == token
                            for c in _clients.values()
                        ):
                            return
                        if last_departure and not any(
                            c.get("code") == code and c.get("token")
                            for c in _clients.values()
                        ):
                            current["status"] = "closed"
                            changed(current)
                            return
                        index = seat_for(current, token)
                        if index is not None:
                            current["seats"][index] = None
                        else:
                            current["unseated"].pop(token, None)
                        captains(current)
                        migrate_host(current)
                        if not any(
                            m.get("token") and not m.get("bot") for m in members(current)
                        ):
                            current["status"] = "closed"
                        changed(current)
                except Exception:
                    db.session.rollback()
                    app.logger.exception("Euchre lobby disconnect timer failed")
                finally:
                    db.session.remove()

        job = CancelableTimer(delay, close_empty)
        _lobby_departures[membership] = job
        if track_empty and not any(
            c.get("code") == code and c.get("token") for c in _clients.values()
        ):
            previous_empty = _empty_lobbies.get(code)
            if (
                previous_empty is not None
                and previous_empty not in _lobby_departures.values()
            ):
                _cancel_job(previous_empty)
            _empty_lobbies[code] = job
        try:
            _start_timer(job)
        except Exception:
            if _lobby_departures.get(membership) is job:
                _lobby_departures.pop(membership, None)
            if _empty_lobbies.get(code) is job:
                _empty_lobbies.pop(code, None)
            raise

    def release_presence(code, token):
        if not code:
            return
        if not token:
            previous = _tables.get(code)
            if previous and previous.get("status") in ("playing", "finished"):
                broadcast(previous)
            return
        schedule_lobby_disconnect(code, token)
        if not connected(token):
            try:
                previous = get_table(code)
            except ValueError:
                return
            if member_for(previous, token) is not None:
                broadcast(previous)

    def broadcast(table):
        for sid, client in list(_clients.items()):
            if client.get("code") == table["code"]:
                socketio.emit(
                    "state",
                    dict(
                        lobby=public(table, client.get("token"), client.get("userId")),
                        game=game_view(table, client.get("token")),
                    ),
                    to=sid,
                    namespace=NS,
                )

    def schedule_finished_disconnects(table):
        if table["status"] != "finished":
            return
        code = table["code"]
        for member in members(table):
            member_token = member.get("token")
            if (
                member_token
                and not member.get("bot")
                and not connected(member_token)
                and (code, member_token) not in _lobby_departures
            ):
                schedule_lobby_disconnect(
                    code,
                    member_token,
                    track_empty=True,
                    table=table,
                )

    def changed(table):
        apply_table_transitions(table)
        save(table)
        clear_legacy_idle_timers(table)
        if table["status"] in ("playing", "closed"):
            clear_lobby_disconnects(table["code"])
        if table["status"] == "closed":
            cancel_table_job(table["code"])
        broadcast(table)
        schedule(table)
        schedule_finished_disconnects(table)

    def clear_legacy_idle_timers(table):
        # Restored or re-registered tables must not retain old kick jobs.
        for token, timer in list(_idle.items()):
            if timer["code"] == table["code"]:
                cancel_idle(token)

    def schedule(table):
        code = table["code"]
        if code in _jobs:
            return
        expected = job_state(table)
        if expected is None:
            return
        phase = table["game"]["phase"]
        passes = table["game"]["passes"]
        delay = (
            1.8
            if phase == "trick_complete"
            # 0.75s shuffle + 3.6s deal, then the usual bidding pause.
            else 5.45 if phase == "bidding1" and passes == 0 else 1.1
        )

        def run(job):
            with app.app_context():
                try:
                    with _lock:
                        if job.cancelled or _jobs.get(code) is not job:
                            return
                        try:
                            current = get_table(code)
                        except ValueError:
                            return
                        if job_state(current) != expected:
                            _jobs.pop(code, None)
                            schedule(current)
                            return
                        observation = copy.deepcopy(current["game"])
                    # Run bot simulations outside the table lock so other tables and
                    # socket handlers proceed concurrently on other threads.
                    action = bot_action(observation)
                    with _lock:
                        if job.cancelled or _jobs.get(code) is not job:
                            return
                        try:
                            current = get_table(code)
                        except ValueError:
                            return
                        if job_state(current) == expected:
                            current["game"] = apply_action(current["game"], action)
                            _jobs.pop(code, None)
                            changed(current)
                        else:
                            _jobs.pop(code, None)
                            schedule(current)
                except Exception:
                    db.session.rollback()
                    app.logger.exception("Euchre bot job failed")
                    raise
                finally:
                    try:
                        with _lock:
                            if _jobs.get(code) is job:
                                _jobs.pop(code, None)
                    finally:
                        db.session.remove()

        job = CancelableTimer(delay, run)
        _jobs[code] = job
        try:
            _start_timer(job)
        except Exception:
            if _jobs.get(code) is job:
                _jobs.pop(code, None)
            raise

    def publish_table(table):
        clear_legacy_idle_timers(table)
        broadcast(table)
        schedule(table)

    app.extensions["euchre_publish_table"] = publish_table

    def recover_disconnections(table):
        # Started seats remain owned indefinitely, including after a restart.
        clear_legacy_idle_timers(table)

    @socketio.on("connect", namespace=NS)
    def connect(auth=None):
        auth = auth if isinstance(auth, dict) else {}
        if app.config.get("CARDS_ACCOUNT_ENABLED"):
            # Same-origin polling GETs omit Origin. Cookie sessions still require
            # the CSRF secret; any supplied Origin must match the Cards origins.
            if request.headers.get("Origin") and not valid_origin():
                return False
            session = current_session()
            if session and (
                not isinstance(auth.get("csrf"), str)
                or not secrets.compare_digest(
                    session.csrf_token.encode("utf-8"),
                    auth["csrf"].encode("utf-8"),
                )
            ):
                return False
        user = session_user()
        from .game_limits import principal
        _clients[request.sid] = dict(
            principal=principal(user.id if user else None),
            userId=user.id if user else None,
            name=user.username if user else None,
            icon=user.profile_icon if user else "user",
            events=[],
        )

    @socketio.on("disconnect", namespace=NS)
    def disconnect(reason=None):
        client = _clients.pop(request.sid, None)
        if not client or not client.get("code"):
            return
        with _lock:
            if client.get("token"):
                try:
                    table = get_table(client["code"])
                    schedule_lobby_disconnect(table["code"], client.get("token"))
                    clear_legacy_idle_timers(table)
                    broadcast(table)
                except ValueError:
                    pass
            else:
                table = _tables.get(client["code"])
                if table and table.get("status") in ("playing", "finished"):
                    broadcast(table)

    @socketio.on("command", namespace=NS)
    def command(data):
        with _lock:
            try:
                client = _clients.get(request.sid)
                if client is None or not isinstance(data, dict):
                    raise ValueError("Please reconnect to the lobby.")
                if client["userId"]:
                    # Socket events share their handshake request. Discard its
                    # cached session so sign-out/password reset revokes access.
                    accounts().refresh()
                    user = session_user()
                    if not user or user.id != client["userId"]:
                        raise ValueError(
                            "Your account changed. Sign in again to rejoin this table."
                        )
                    client["name"] = user.username
                    client["icon"] = user.profile_icon or "user"
                now = time.time()
                client["events"] = [t for t in client["events"] if now - t < 10]
                if len(client["events"]) >= 50:
                    raise ValueError("Please slow down and try again.")
                client["events"].append(now)
                kind = data.get("type")
                if kind == "unwatch":
                    raw_code = data.get("code", client.get("code"))
                    code = (
                        raw_code.strip().upper()
                        if isinstance(raw_code, str)
                        else raw_code
                    )
                    if client.get("code") == code:
                        token = client.get("token")
                        client.update(code=None, token=None)
                        release_presence(code, token)
                    return dict(ok=True)
                offset = data.get("utcOffsetMinutes")
                if offset is not None and (
                    type(offset) is not int or abs(offset) > 840
                ):
                    raise ValueError("Invalid local time offset.")
                if kind == "create":
                    from .game_limits import check_creation, open_games
                    check_creation(client["principal"], open_games(client["principal"]))
                    previous_code = client.get("code")
                    previous_token = client.get("token")
                    client.update(code=None, token=None)
                    release_presence(previous_code, previous_token)
                    name = client["name"] or text(
                        data.get("name", "Host"), "your name", 20
                    )
                    default_difficulty = (
                        data.get("difficulty", "hard") if client["userId"] else "hard"
                    )
                    if default_difficulty not in ("hard", "harder", "hardest"):
                        raise ValueError("Choose a Hard strength from Options.")
                    from .storage_cleanup import open_table_count
                    if open_table_count() >= 1000:
                        raise ValueError("All tables are busy. Please try again soon.")
                    code = "".join(
                        secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789")
                        for _ in range(6)
                    )
                    while db.session.get(EuchreTable, code):
                        code = "".join(
                            secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789")
                            for _ in range(6)
                        )
                    token = secrets.token_urlsafe(32)
                    table = dict(
                        code=code,
                        host=token,
                        status="waiting",
                        game=None,
                        participants=[],
                        unseated={},
                        seats=[
                            dict(
                                name=name,
                                icon=client["icon"],
                                token=token,
                                userId=client["userId"],
                                guestKey=client["principal"] if not client["userId"] else None,
                                utcOffsetMinutes=offset,
                                joined=0,
                                lobbyJoined=0,
                                bot=False,
                            ),
                            None,
                            None,
                            None,
                        ],
                        teams=[
                            dict(
                                name=f"Team {i+1}",
                                named=False,
                                captain=token if i == 0 else None,
                            )
                            for i in range(2)
                        ],
                        revision=0,
                        touched=now,
                        difficulty=default_difficulty,
                        defaultDifficulty=default_difficulty,
                    )
                    _tables[code] = table
                    client.update(code=code, token=token)
                    changed(table)
                    return dict(ok=True, code=code, token=token)

                table = get_table(data.get("code", client.get("code")))
                if kind != "watch" and client.get("code") != table["code"]:
                    raise ValueError("Open this lobby before choosing a seat.")
                token = (
                    client.get("token") if client.get("code") == table["code"] else None
                )
                if kind == "watch":
                    candidate = data.get("token")
                    if not isinstance(candidate, str):
                        candidate = None
                    s = member_for(table, candidate)
                    if s is None and client["userId"]:
                        own = next(
                            (
                                m
                                for m in members(table)
                                if m.get("userId") == client["userId"]
                                and not m.get("bot")
                            ),
                            None,
                        )
                        if own is not None:
                            candidate = own["token"]
                            s = own
                    mutated = False
                    was_connected = False
                    if s is not None:
                        if s.get("userId") and s["userId"] != client["userId"]:
                            raise ValueError(
                                "Sign in to the account that joined this table."
                            )
                        token = candidate
                        was_connected = connected(token)
                        _disconnections.pop(token, None)
                        removed = any(
                            p["token"] == token and p.get("removedReason")
                            for p in table["participants"]
                        )
                        if not removed and s.get("bot"):
                            s["bot"] = False
                            mutated = True
                        for p in table["participants"]:
                            if (
                                table["status"] == "playing"
                                and p["token"] == token
                                and not p.get("left")
                                and not p.get("removedReason")
                                and p.get("conceded")
                            ):
                                p["conceded"] = False
                                mutated = True
                    if (
                        s is None
                        and not member_for(table, token)
                        and table["status"] == "waiting"
                    ):
                        if len(table["unseated"]) >= 32:
                            raise ValueError("The lobby waiting room is full.")
                        token = secrets.token_urlsafe(32)
                        s = dict(
                            name=client["name"] or "Guest",
                            icon=client["icon"],
                            token=token,
                            userId=client["userId"],
                            bot=False,
                            joined=max((m["joined"] for m in members(table)), default=0)
                            + 1,
                            lobbyJoined=max(
                                (
                                    m.get("lobbyJoined", m["joined"])
                                    for m in members(table)
                                ),
                                default=0,
                            )
                            + 1,
                            reserved=False,
                            named=bool(client["name"]),
                        )
                        table["unseated"][token] = s
                        mutated = True
                    previous_code = client.get("code")
                    previous_token = client.get("token")
                    client.update(code=table["code"], token=token)
                    if token is not None:
                        cancel_empty_lobby(table["code"])
                        cancel_lobby_departure(table["code"], token)
                    previous_disconnected = False
                    if previous_code != table["code"]:
                        release_presence(previous_code, previous_token)
                    elif previous_token and previous_token != token:
                        schedule_lobby_disconnect(previous_code, previous_token)
                        previous_disconnected = not connected(previous_token)
                    old_host = table["host"]
                    old_captains = [t["captain"] for t in table["teams"]]
                    captains(table)
                    migrate_host(table)
                    if (
                        table["host"] != old_host
                        or [t["captain"] for t in table["teams"]] != old_captains
                    ):
                        mutated = True
                    if (
                        s is not None
                        and offset is not None
                        and s.get("utcOffsetMinutes") != offset
                    ):
                        s["utcOffsetMinutes"] = offset
                        mutated = True
                    if mutated:
                        changed(table)
                    else:
                        if (
                            (s is not None and not was_connected)
                            or previous_disconnected
                            or (s is None and table["status"] in ("playing", "finished"))
                        ):
                            broadcast(table)
                        else:
                            socketio.emit(
                                "state",
                                dict(
                                    lobby=public(table, token, client.get("userId")),
                                    game=game_view(table, token),
                                ),
                                to=request.sid,
                                namespace=NS,
                            )
                        if s is not None:
                            schedule(table)
                    recover_disconnections(table)
                    return dict(ok=True, code=table["code"], token=token)
                index = seat_for(table, token)
                member = member_for(table, token)
                if kind == "join":
                    if table["status"] != "waiting":
                        raise ValueError("This game has already started.")
                    target = data.get("seat")
                    if type(target) is not int or target not in range(4):
                        raise ValueError("Choose an open seat.")
                    if table["seats"][target] and table["seats"][target].get("token"):
                        raise ValueError("That seat has already been taken.")
                    if (
                        index is None
                        and not (member or {}).get("reserved", False)
                        and len(reserved_members(table)) >= 4
                    ):
                        raise ValueError(
                            "This group is full. A player is choosing a seat."
                        )
                    if client["userId"] and any(
                        s.get("userId") == client["userId"] and s["token"] != token
                        for s in members(table)
                    ):
                        raise ValueError("You already have a seat at this table.")
                    old = member
                    if index is None:
                        from .game_limits import ensure_capacity, open_games
                        ensure_capacity(open_games(client["principal"]))
                    name = client["name"] or (
                        text(data.get("name"), "your name", 20)
                        if data.get("name")
                        else (
                            old["name"]
                            if old and old.get("named", True)
                            else text("", "your name", 20)
                        )
                    )
                    if index is not None:
                        table["seats"][index] = None
                    token = token or secrets.token_urlsafe(32)
                    table["seats"][target] = dict(
                        name=name,
                        icon=client["icon"],
                        token=token,
                        userId=client["userId"],
                        guestKey=client["principal"] if not client["userId"] else None,
                        utcOffsetMinutes=(
                            offset
                            if offset is not None
                            else old.get("utcOffsetMinutes")
                            if old
                            else None
                        ),
                        joined=(
                            old["joined"]
                            if old and index is not None and index % 2 == target % 2
                            else max(
                                (s.get("joined", 0) for s in members(table)),
                                default=0,
                            )
                            + 1
                        ),
                        # Team naming order may change when switching partnerships;
                        # host succession keeps the original lobby arrival order.
                        lobbyJoined=(
                            old.get("lobbyJoined", old["joined"])
                            if old
                            else max(
                                (
                                    s.get("lobbyJoined", s["joined"])
                                    for s in members(table)
                                ),
                                default=0,
                            )
                            + 1
                        ),
                        bot=False,
                    )
                    table["unseated"].pop(token, None)
                    client.update(code=table["code"], token=token)
                    captains(table)
                    migrate_host(table)
                    changed(table)
                    return dict(ok=True, code=table["code"], token=token)
                if member is None:
                    raise ValueError("Choose a seat in this lobby first.")
                is_host = table["host"] == token
                if (
                    kind in ("rematch", "play_again")
                    and "actionToken" in data
                    and not action_is_current(table, token, data)
                ):
                    raise ValueError("The table changed. Please try again.")
                if kind == "unseat":
                    if table["status"] != "waiting" or index is None:
                        raise ValueError(
                            "You can leave your seat while waiting in the lobby."
                        )
                    table["unseated"][token] = table["seats"][index]
                    table["unseated"][token]["reserved"] = True
                    table["seats"][index] = None
                    captains(table)
                    migrate_host(table)
                elif kind == "rename":
                    if index is not None or client["name"]:
                        raise ValueError("Your name is already set at this table.")
                    member.update(
                        name=text(data.get("name"), "your name", 20), named=True
                    )
                elif kind == "name":
                    if index is None:
                        raise ValueError("Choose a team before naming it.")
                    side = index % 2
                    if (
                        table["status"] != "waiting"
                        or table["teams"][side]["captain"] != token
                    ):
                        raise ValueError(
                            "Only the first person on this team can name it in the lobby."
                        )
                    table["teams"][side].update(
                        name=text(data.get("name"), "a team name", 24), named=True
                    )
                elif kind == "start":
                    if not is_host or table["status"] != "waiting":
                        raise ValueError("Only the host can start the game.")
                    start_match(
                        table, data.get("difficulty", table["defaultDifficulty"])
                    )
                elif kind == "action":
                    g = table["game"]
                    if table["status"] != "playing":
                        raise ValueError("The table changed. Please try again.")
                    action = data.get("action")
                    if g["phase"] == "round_complete":
                        hand_bound = (
                            data.get("gameId") == g["id"]
                            and data.get("handNumber") == g["handNumber"]
                            if ("gameId" in data or "handNumber" in data)
                            else action_is_current(table, token, data)
                        )
                        if (
                            index is None
                            or table["seats"][index].get("bot")
                            or action != dict(type="advance")
                            or not hand_bound
                        ):
                            raise ValueError("This hand has changed. Please try again.")
                        # Ready clicks can arrive together using the same revision.
                        # Bind them to the hand, and make retries idempotent.
                        ready = g.setdefault("nextHandReady", [False] * 4)
                        if ready[index]:
                            return dict(ok=True)
                        ready[index] = True
                        changed(table)
                        return dict(ok=True)
                    elif not action_is_current(table, token, data):
                        raise ValueError("The table changed. Please try again.")
                    elif (
                        g["turn"] != index
                        or g["phase"] == "trick_complete"
                        or table["seats"][index].get("bot")
                    ):
                        raise ValueError("Wait for your turn.")
                    table["game"] = apply_action(g, action)
                elif kind == "rematch":
                    if not is_host or table["status"] != "finished":
                        raise ValueError(
                            "Waiting for the host to return the group to the lobby."
                        )
                    # Keep the same seats, invitations and team names across games.
                    table.update(status="waiting", game=None, participants=[])
                    for i, s in enumerate(table["seats"]):
                        if s and (
                            s.get("bot")
                            or (s.get("token") and not connected(s["token"]))
                        ):
                            if s.get("token"):
                                cancel_lobby_departure(table["code"], s["token"])
                            table["seats"][i] = None
                    for disconnected_token in [
                        tok
                        for tok in table.get("unseated", {})
                        if not connected(tok)
                    ]:
                        table["unseated"].pop(disconnected_token, None)
                        cancel_lobby_departure(table["code"], disconnected_token)
                    captains(table)
                    migrate_host(table)
                elif kind == "play_again":
                    if not is_host or table["status"] != "finished":
                        raise ValueError(
                            "Only the host can start the next game after this one finishes."
                        )
                    start_match(table, table["difficulty"])
                elif kind == "leave":
                    was_waiting = table["status"] == "waiting"
                    if table["status"] == "playing" and index is not None:
                        s = table["seats"][index]
                        s.pop("token", None)
                        s.pop("userId", None)
                        s["bot"] = True
                        for p in table["participants"]:
                            if p["token"] == token:
                                p.update(conceded=True, left=True)
                    elif index is not None:
                        table["seats"][index] = None
                    else:
                        table["unseated"].pop(token, None)
                    departed_clients = []
                    for sid, c in list(_clients.items()):
                        if c.get("token") == token:
                            departed_clients.append((sid, c.get("userId")))
                            c.update(code=None, token=None)
                    captains(table)
                    migrate_host(table)
                    changed(table)
                    if was_waiting:
                        for sid, viewer_user_id in departed_clients:
                            socketio.emit(
                                "state",
                                dict(
                                    lobby=public(table, None, viewer_user_id),
                                    game=game_view(table, None),
                                ),
                                to=sid,
                                namespace=NS,
                            )
                    return dict(ok=True)
                elif kind == "close":
                    if not is_host or table["status"] == "playing":
                        raise ValueError("Only the host can close a waiting lobby.")
                    table["status"] = "closed"
                    for c in _clients.values():
                        if c.get("code") == table["code"]:
                            c["token"] = None
                else:
                    raise ValueError("Unknown lobby action.")
                changed(table)
                return dict(ok=True)
            except ValueError as error:
                return dict(ok=False, error=str(error))
            except AccountsUnavailable:
                raise
            except Exception:
                db.session.rollback()
                app.logger.exception("Euchre multiplayer command failed")
                return dict(
                    ok=False,
                    error="The table could not save that change. Please reconnect and try again.",
                )

    def schedule_startup_lobby_expiry(code, delay):
        def close_if_abandoned(job):
            with app.app_context():
                try:
                    with _lock:
                        if job.cancelled or _empty_lobbies.get(code) is not job:
                            return
                        _empty_lobbies.pop(code, None)
                        if any(
                            c.get("code") == code and c.get("token")
                            for c in _clients.values()
                        ):
                            return
                        try:
                            current = get_table(code)
                        except ValueError:
                            return
                        if current["status"] == "closed" or (
                            current.get("game")
                            and current["game"]["phase"] != "game_over"
                        ):
                            return
                        current["status"] = "closed"
                        changed(current)
                except Exception:
                    db.session.rollback()
                    app.logger.exception("Euchre startup lobby expiry failed")
                finally:
                    db.session.remove()

        job = CancelableTimer(delay, close_if_abandoned)
        previous = _empty_lobbies.get(code)
        if previous is not None and previous not in _lobby_departures.values():
            _cancel_job(previous)
        _empty_lobbies[code] = job
        try:
            _start_timer(job)
        except Exception:
            if _empty_lobbies.get(code) is job:
                _empty_lobbies.pop(code, None)
            raise

    # Preserve recently active waiting rooms across brief restarts for the
    # normal reconnect grace window; close older abandoned lobbies immediately.
    with app.app_context():
        from euchre_server.schema import schema_ready
        from euchre_server.storage_cleanup import table_status_expr

        if schema_ready():
            with _lock:
                now = time.time()
                dirty = False
                for row in EuchreTable.query.filter(
                    table_status_expr() != "closed"
                ).all():
                    snapshot = json.loads(row.snapshot)
                    if snapshot.get("status") != "closed" and (
                        not snapshot.get("game")
                        or snapshot["game"]["phase"] == "game_over"
                    ):
                        age = now - snapshot.get("touched", 0)
                        if age >= LOBBY_RECONNECT_SECONDS:
                            snapshot["status"] = "closed"
                            snapshot.setdefault("_closed_at", now)
                            row.updated_at = utcnow()
                            row.snapshot = json.dumps(snapshot)
                            dirty = True
                        else:
                            delay = max(0, LOBBY_RECONNECT_SECONDS - age)
                            schedule_startup_lobby_expiry(row.code, delay)
                            for member in members(snapshot):
                                if member.get("token") and not member.get("bot"):
                                    schedule_lobby_disconnect(
                                        row.code,
                                        member["token"],
                                        delay=delay,
                                        track_empty=False,
                                        table=snapshot,
                                    )
                if dirty:
                    db.session.commit()

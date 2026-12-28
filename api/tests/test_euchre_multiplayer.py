"""Real socket clients exercise private views, ownership, recovery and results."""

import copy
import json
import random
from datetime import datetime, timezone

import pytest
from tests.account_fixtures import accounts, existing_user, sign_in, post
from euchre_server.euchre_engine import (
    new_game,
    legal_actions,
    apply_action,
    bot_action,
    effective,
    legal_cards,
    winner,
)


@pytest.fixture
def tables(accounts, monkeypatch):
    from euchre_server import app, socketio
    from euchre_server import euchre_multiplayer as mp

    mp.cancel_all_timers()
    mp._tables.clear()
    mp._clients.clear()
    mp._disconnections.clear()
    tasks = []
    monkeypatch.setattr(mp, "_start_timer", lambda job: tasks.append(job) or job)
    clients = []

    def connect(http=None):
        http = http or app.test_client()
        from tests.conftest import CSRF

        csrf = CSRF
        client = socketio.test_client(
            app, namespace=mp.NS, flask_test_client=http, auth={"csrf": csrf}
        )
        assert client.is_connected(mp.NS)
        clients.append(client)
        return client

    yield connect, tasks, mp
    for client in clients:
        if client.is_connected(mp.NS):
            client.disconnect(namespace=mp.NS)
    mp.cancel_all_timers()
    mp._tables.clear()
    mp._clients.clear()
    mp._disconnections.clear()


def cmd(client, kind, **data):
    return client.emit(
        "command", dict(type=kind, **data), namespace="/euchre", callback=True
    )


def test_started_invite_spectates_live_without_membership_or_private_cards(tables):
    connect, _, mp = tables
    host, friend, spectator = connect(), connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    join(friend, code, 2)
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    before = copy.deepcopy(table)
    assert cmd(spectator, "watch", code=code)["ok"]
    view = state(spectator)
    assert view["lobby"]["seat"] is None
    assert not view["lobby"]["isMember"] and not view["lobby"]["isHost"]
    assert view["game"]["spectating"]
    assert all(card is None for hand in view["game"]["hands"] for card in hand)
    assert not view["game"]["kitty"]
    assert table == before
    assert not cmd(spectator, "action", action={"type": "pass"}, revision=table["revision"])["ok"]
    assert not cmd(spectator, "start")["ok"]
    assert table == before
    table["game"].update(turn=0, phase="bidding1", passes=0)
    assert cmd(host, "action", action={"type": "pass"}, revision=table["revision"])["ok"]
    assert state(spectator)["game"]["passes"] == table["game"]["passes"]
    assert cmd(spectator, "unwatch", code=code)["ok"]


def test_account_outage_never_concedes_a_disconnected_started_seat(tables, accounts, existing_user):
    from euchre_server import app
    connect, tasks, mp = tables
    sign_in(accounts)
    host = connect(accounts)
    created = cmd(host, "create")
    assert cmd(host, "start", difficulty="easy")["ok"]
    table = mp.get_table(created["code"])
    table["game"].update(phase="bidding1", turn=0, passes=0)
    assert cmd(host, "watch", code=created["code"], token=created["token"])["ok"]
    tasks.clear()
    app.extensions["accounts"].unavailable = True
    host.disconnect(namespace=mp.NS)
    assert not tasks and not mp._idle
    assert not table["seats"][0].get("bot") and not table["participants"][0]["conceded"]


def state(client):
    events = [
        e["args"][0] for e in client.get_received("/euchre") if e["name"] == "state"
    ]
    assert events
    return events[-1]





@pytest.mark.parametrize("phase", ["bidding1", "bidding2", "discard", "playing", "round_complete"])
def test_pending_human_decisions_wait_indefinitely_without_scheduling_expiry(tables, phase, monkeypatch):
    connect, tasks, mp = tables
    host, guest = connect(), connect()
    created = cmd(host, "create", name="Host")
    join(guest, created["code"], 1)
    assert cmd(host, "start")["ok"]
    table = mp.get_table(created["code"])
    table["game"].update(phase=phase, turn=0)
    if phase == "round_complete":
        table["game"]["nextHandReady"] = [False] * 4
    before = copy.deepcopy(table["game"])
    tasks.clear()
    future = mp.time.time() + 365 * 86400
    monkeypatch.setattr(mp.time, "time", lambda: future)
    assert cmd(host, "watch", code=created["code"], token=created["token"])["ok"]
    assert table["game"] == before and table["status"] == "playing"
    assert not state(host)["lobby"]["idleWarning"]
    assert not mp._idle and not tasks





def join(client, code, seat, name="Guest"):
    assert cmd(client, "watch", code=code)["ok"]
    result = cmd(client, "join", seat=seat, name=name)
    assert result["ok"], result
    return result["token"]


def ready(client, game, revision=0):
    return cmd(
        client,
        "action",
        action=dict(type="advance"),
        revision=revision,
        gameId=game["id"],
        handNumber=game["handNumber"],
    )


def passed_out(table):
    for _ in range(8):
        table["game"] = apply_action(table["game"], dict(type="pass"))
    return copy.deepcopy(table["game"])


def test_ready_clicks_are_idempotent_bound_to_the_hand_and_skip_bots(tables):
    connect, tasks, mp = tables
    host, guest = connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    join(guest, code, 2)
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    summary = passed_out(table)
    assert not ready(guest, {**summary, "id": "another-game"})["ok"]
    assert not ready(guest, {**summary, "handNumber": 999})["ok"]
    assert ready(guest, summary)["ok"]
    revision = table["revision"]
    assert ready(guest, summary)["ok"]
    assert table["revision"] == revision
    assert table["game"]["phase"] == "round_complete"
    assert state(guest)["game"]["nextHandReady"] == [True, True, False, True]
    assert ready(host, summary)["ok"]
    assert table["game"]["phase"] == "bidding1"
    assert table["game"]["handNumber"] == summary["handNumber"] + 1
    assert "nextHandReady" not in table["game"]
    assert not ready(guest, summary)["ok"]
    next_summary = passed_out(table)
    assert not ready(guest, summary)["ok"]
    assert ready(host, next_summary)["ok"]
    assert table["game"]["phase"] == "round_complete"


@pytest.mark.parametrize("departure", ["leave", "disconnect"])
def test_ready_waits_for_disconnected_players_and_skips_players_who_concede(tables, departure):
    connect, tasks, mp = tables
    host, guest, other = connect(), connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    token = join(guest, code, 1)
    join(other, code, 2)
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    summary = passed_out(table)
    assert ready(host, summary)["ok"]
    assert ready(other, summary)["ok"]
    tasks.clear()
    if departure == "leave":
        assert cmd(guest, "leave")["ok"]
        assert table["seats"][1]["bot"]
    else:
        guest.disconnect(namespace=mp.NS)
        assert table["game"]["phase"] == "round_complete" and not tasks
        assert not table["seats"][1].get("bot")
        restored = connect()
        assert cmd(restored, "watch", code=code, token=token)["ok"]
        assert ready(restored, summary)["ok"]
    assert table["game"]["phase"] == "bidding1"
    assert table["game"]["handNumber"] == summary["handNumber"] + 1


def test_guest_lobbies_default_to_hard_for_fill_in_and_replacement_bots(tables):
    connect, tasks, mp = tables
    host = connect()
    created = cmd(host, "create", name="Guest host", difficulty="hardest")
    table = mp.get_table(created["code"])
    assert state(host)["lobby"]["defaultDifficulty"] == "hard"
    assert table["difficulty"] == "hard"
    assert cmd(host, "start")["ok"]
    assert table["game"]["difficulty"] == "hard"
    assert all(s["bot"] for s in table["seats"][1:])


@pytest.mark.parametrize("human_seats", [(0,), (0, 2), (1, 3), (2, 3)])
def test_fill_in_bots_are_numbered_consecutively_in_every_players_view(
    tables, human_seats
):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    if human_seats[0] != 0:
        assert cmd(host, "join", seat=human_seats[0], name="Host")["ok"]
    players = [host]
    for seat in human_seats[1:]:
        guest = connect()
        join(guest, code, seat, f"Guest {seat}")
        players.append(guest)
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    expected = [f"Bot {i + 1}" for i in range(4 - len(human_seats))]
    assert [s["name"] for s in table["seats"] if s["bot"]] == expected
    for player, seat in zip(players, human_seats):
        view = state(player)
        assert view["game"]["seatNames"] == [
            table["seats"][(i + seat) % 4]["name"] for i in range(4)
        ]
        assert [
            s["name"] for s in view["lobby"]["seats"] if s["status"] == "ai"
        ] == expected


def test_rematch_renumbers_existing_bots_after_a_human_changes_seats(tables):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(
        phase="game_over",
        scores=[10, 4],
        finishedAt=datetime.now(timezone.utc).isoformat(),
    )
    mp.record_results(table)
    mp.save(table)
    assert cmd(host, "rematch")["ok"]
    assert cmd(host, "join", seat=2, name="Host")["ok"]
    assert cmd(host, "start")["ok"]
    assert [s["name"] for s in table["seats"]] == ["Bot 1", "Bot 2", "Host", "Bot 3"]


@pytest.mark.parametrize("hard_level", ["hard", "harder", "hardest"])
def test_creator_hard_preference_survives_host_changes_and_snapshot_reload(
    tables, accounts, existing_user, hard_level
):
    connect, tasks, mp = tables
    sign_in(accounts)
    host, successor = connect(accounts), connect()
    created = cmd(host, "create", difficulty=hard_level)
    code = created["code"]
    assert state(host)["lobby"]["defaultDifficulty"] == hard_level
    join(successor, code, 1, "New host")
    assert cmd(host, "leave")["ok"]
    assert state(successor)["lobby"]["isHost"]
    mp._tables.clear()
    assert cmd(successor, "start")["ok"]
    table = mp.get_table(code)
    assert table["defaultDifficulty"] == hard_level
    assert table["game"]["difficulty"] == hard_level


def test_returning_to_lobby_restores_creator_default_after_an_explicit_override(
    tables, accounts, existing_user
):
    connect, tasks, mp = tables
    sign_in(accounts)
    host = connect(accounts)
    code = cmd(host, "create", difficulty="harder")["code"]
    assert cmd(host, "start", difficulty="medium")["ok"]
    table = mp.get_table(code)
    assert table["game"]["difficulty"] == "medium"
    table["game"].update(
        phase="game_over",
        scores=[10, 4],
        finishedAt=datetime.now(timezone.utc).isoformat(),
    )
    mp.record_results(table)
    mp.save(table)
    assert cmd(host, "rematch")["ok"]
    assert cmd(host, "start")["ok"]
    assert table["game"]["difficulty"] == "harder"
    assert table["defaultDifficulty"] == "harder"


@pytest.mark.parametrize("lobby_status", ["waiting", "playing", "finished"])
@pytest.mark.parametrize("departure", ["leave", "disconnect"])
@pytest.mark.parametrize(
    "host_seat, joining_seats, successor_seat",
    [(0, [3, 1, 2], 3), (1, [0, 3], 0), (2, [1, 0], 1), (3, [2, 1], 2)],
)
def test_host_departure_transfers_in_join_order_skipping_bots_and_empty_seats(
    tables, lobby_status, departure, host_seat, joining_seats, successor_seat
):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    if host_seat:
        assert cmd(host, "join", seat=host_seat, name="Host")["ok"]
    players = {}
    for seat in joining_seats:
        players[seat] = connect()
        join(players[seat], code, seat, f"Player {seat}")
    if lobby_status != "waiting":
        assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    if lobby_status == "finished":
        table["game"].update(
            phase="game_over",
            scores=[10, 4],
            finishedAt=datetime.now(timezone.utc).isoformat(),
        )
        mp.record_results(table)
        mp.save(table)
    successor = table["seats"][successor_seat]["token"]
    if departure == "leave":
        assert cmd(host, "leave")["ok"]
    else:
        token = table["host"]
        host.disconnect(namespace=mp.NS)
        assert table["host"] == token
        host = connect()
        assert cmd(host, "watch", code=code, token=token)["ok"]
        assert cmd(host, "leave")["ok"]
    assert table["host"] == successor
    assert table["status"] == lobby_status
    for seat, player in players.items():
        assert state(player)["lobby"]["isHost"] == (seat == successor_seat)
    mp._tables.clear()
    assert mp.get_table(code)["host"] == successor
    if lobby_status == "finished":
        assert cmd(players[successor_seat], "rematch")["ok"]
    elif lobby_status == "waiting":
        assert cmd(players[successor_seat], "start")["ok"]


@pytest.mark.parametrize("lobby_status", ["waiting", "finished"])
@pytest.mark.parametrize("departure", ["leave", "disconnect"])
def test_last_human_leaving_closes_lobby_without_changing_finished_result(
    tables, accounts, existing_user, lobby_status, departure
):
    from euchre_server.models import EuchreGameResult

    connect, tasks, mp = tables
    sign_in(accounts)
    host = connect(accounts)
    code = cmd(host, "create")["code"]
    if lobby_status == "finished":
        assert cmd(host, "start")["ok"]
        table = mp.get_table(code)
        table["game"].update(
            phase="game_over",
            scores=[10, 4],
            finishedAt=datetime.now(timezone.utc).isoformat(),
        )
        mp.record_results(table)
        mp.save(table)
    if departure == "leave":
        assert cmd(host, "leave")["ok"]
    else:
        host.disconnect(namespace=mp.NS)
        assert mp.get_table(code)["status"] == lobby_status
        token = mp.get_table(code)["host"]
        host = connect(accounts)
        assert cmd(host, "watch", code=code, token=token)["ok"]
        assert cmd(host, "leave")["ok"]
    mp._tables.clear()
    table = mp.get_table(code)
    assert table["status"] == "closed" and table["host"] is None
    visitor = connect()
    assert cmd(visitor, "watch", code=code)["ok"]
    assert state(visitor)["lobby"]["status"] == "closed"
    assert not cmd(visitor, "join", seat=0, name="Host")["ok"]
    if lobby_status == "finished":
        result = EuchreGameResult.query.one()
        assert result.won and not result.conceded
    else:
        assert EuchreGameResult.query.count() == 0


def test_closing_a_finished_game_keeps_the_lobby_closed(tables):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(
        phase="game_over",
        scores=[10, 4],
        finishedAt=datetime.now(timezone.utc).isoformat(),
    )
    mp.record_results(table)
    mp.save(table)
    assert cmd(host, "close")["ok"]
    assert table["status"] == "closed"
    assert state(host)["lobby"]["status"] == "closed"
    assert cmd(host, "watch", code=code)["ok"]
    assert state(host)["lobby"]["status"] == "closed"


@pytest.mark.parametrize(
    "old_difficulty, expected", [("easy", "hard"), ("hardest", "hardest")]
)
def test_older_lobby_snapshots_get_a_hard_default(tables, old_difficulty, expected):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    table = mp.get_table(code)
    table.pop("defaultDifficulty")
    table["difficulty"] = old_difficulty
    mp.save(table)
    mp._tables.clear()
    assert cmd(host, "start")["ok"]
    assert mp.get_table(code)["game"]["difficulty"] == expected


def test_team_names_visible_and_first_teammate_only(tables):
    connect, tasks, mp = tables
    host, guest, partner = connect(), connect(), connect()
    created = cmd(host, "create", name="Host")
    code = created["code"]
    join(guest, code, 3, "West")
    join(partner, code, 2, "Partner")
    assert cmd(host, "name", name="Moon Cats")["ok"]
    assert cmd(guest, "name", name="Star Foxes")["ok"]
    assert not cmd(partner, "name", name="Stolen name")["ok"]
    view = state(partner)["lobby"]
    assert [t["name"] for t in view["teams"]] == ["Moon Cats", "Star Foxes"]
    assert all(not t["canName"] for t in view["teams"])
    assert "token" not in json.dumps(view)
    assert not cmd(host, "name", name="x" * 25)["ok"]
    assert not cmd(guest, "start")["ok"]


def test_moving_seats_transfers_naming_rights_and_cannot_take_occupied_seat(tables):
    connect, tasks, mp = tables
    host, partner = connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    join(partner, code, 2)
    assert not cmd(partner, "join", seat=0, name="Guest")["ok"]
    assert cmd(host, "join", seat=1, name="")["ok"]
    assert cmd(partner, "name", name="Partner's team")["ok"]
    assert cmd(host, "name", name="Host's team")["ok"]
    assert state(host)["lobby"]["isHost"]


def test_private_rotated_game_views_and_action_validation(tables):
    connect, tasks, mp = tables
    clients = [connect() for _ in range(4)]
    code = cmd(clients[0], "create", name="Host")["code"]
    for i in range(1, 4):
        join(clients[i], code, i, f"Player {i}")
    assert cmd(clients[0], "start", difficulty="medium")["ok"]
    table = mp.get_table(code)
    for i, client in enumerate(clients):
        view = state(client)
        assert view["game"]["hands"][0] == table["game"]["hands"][i]
        assert all(c is None for h in view["game"]["hands"][1:] for c in h)
        assert view["game"]["kitty"] == []
        assert view["game"]["dealer"] == (table["game"]["dealer"] - i) % 4
        assert view["game"]["seatNames"][0] == table["seats"][i]["name"]
        assert "userId" not in json.dumps(view)
    turn = table["game"]["turn"]
    action = dict(type="pass")
    rev = table["revision"]
    assert not cmd(clients[(turn + 1) % 4], "action", action=action, revision=rev)["ok"]
    assert cmd(clients[turn], "action", action=action, revision=rev)["ok"]
    assert not cmd(clients[turn], "action", action=action, revision=rev)["ok"]


def test_game_actions_survive_unrelated_watch_updates_but_not_duplicate_moves(tables):
    connect, tasks, mp = tables
    clients = [connect() for _ in range(4)]
    code = cmd(clients[0], "create", name="Host")["code"]
    for i in range(1, 4):
        join(clients[i], code, i, f"Player {i}")
    assert cmd(clients[0], "start")["ok"]
    table = mp.get_table(code)
    turn = table["game"]["turn"]
    displayed = state(clients[turn])["lobby"]
    payload = dict(
        action=dict(type="pass"),
        revision=displayed["revision"],
        actionToken=displayed["actionToken"],
    )
    other = (turn + 1) % 4
    assert cmd(
        clients[other], "watch", code=code, token=table["seats"][other]["token"]
    )["ok"]
    spectator = connect()
    assert cmd(spectator, "watch", code=code)["ok"]
    # Benign focus/presence watches do not bump revision.
    assert table["revision"] == displayed["revision"]
    # An actual seat metadata change bumps revision without invalidating actionToken.
    assert cmd(
        clients[other],
        "watch",
        code=code,
        token=table["seats"][other]["token"],
        utcOffsetMinutes=-420,
    )["ok"]
    assert table["revision"] > displayed["revision"]
    # Legacy clients remain protected by their exact revision.
    assert not cmd(
        clients[turn], "action", action=payload["action"], revision=payload["revision"]
    )["ok"]
    assert cmd(clients[turn], "action", **payload)["ok"]
    after = copy.deepcopy(table)
    assert not cmd(clients[turn], "action", **payload)["ok"]
    assert table == after


def test_action_tokens_survive_reload_and_reject_an_earlier_bidding_round(tables):
    connect, tasks, mp = tables
    clients = [connect() for _ in range(4)]
    code = cmd(clients[0], "create", name="Host")["code"]
    for i in range(1, 4):
        join(clients[i], code, i)
    assert cmd(clients[0], "start")["ok"]
    table = mp.get_table(code)
    turn = table["game"]["turn"]
    displayed = state(clients[turn])["lobby"]
    payload = dict(
        action=dict(type="pass"),
        revision=displayed["revision"],
        actionToken=displayed["actionToken"],
    )
    mp._tables.pop(code)
    table = mp.get_table(code)
    assert (
        mp.action_token(table, table["seats"][turn]["token"])
        == displayed["actionToken"]
    )
    assert cmd(clients[turn], "action", **payload)["ok"]
    for _ in range(3):
        seat = table["game"]["turn"]
        assert cmd(
            clients[seat],
            "action",
            revision=table["revision"],
            action=dict(type="pass"),
        )["ok"]
    assert table["game"]["turn"] == turn
    assert table["game"]["phase"] == "bidding2"
    after = copy.deepcopy(table)
    assert not cmd(clients[turn], "action", **payload)["ok"]
    assert table == after
    assert cmd(
        clients[turn],
        "action",
        action=dict(type="pass"),
        revision=table["revision"],
        actionToken=mp.action_token(table, table["seats"][turn]["token"]),
    )["ok"]


@pytest.mark.parametrize("bad_token", [None, "wrong", "♥", 12, []])
def test_invalid_action_tokens_do_not_bypass_move_checks(tables, bad_token):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(phase="bidding1", turn=0, passes=0)
    before = copy.deepcopy(table)
    assert not cmd(
        host,
        "action",
        action=dict(type="pass"),
        revision=table["revision"],
        actionToken=bad_token,
    )["ok"]
    assert table == before


def test_replay_commands_cannot_restart_a_later_game(tables):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(
        phase="game_over", finishedAt=datetime.now(timezone.utc).isoformat()
    )
    table["status"] = "finished"
    token = table["seats"][0]["token"]
    replay = dict(revision=table["revision"], actionToken=mp.action_token(table, token))
    assert cmd(host, "play_again", **replay)["ok"]
    table["game"].update(
        phase="game_over", finishedAt=datetime.now(timezone.utc).isoformat()
    )
    table["status"] = "finished"
    before = copy.deepcopy(table)
    assert not cmd(host, "play_again", **replay)["ok"]
    assert table == before


@pytest.mark.parametrize("dealer", range(4))
def test_pass_out_summaries_redeal_then_rotate_after_snapshot_reload(tables, dealer):
    connect, tasks, mp = tables
    clients = [connect() for _ in range(4)]
    code = cmd(clients[0], "create", name="Host")["code"]
    for i in range(1, 4):
        join(clients[i], code, i, f"Player {i}")
    assert cmd(clients[0], "start", difficulty="medium")["ok"]
    table = mp.get_table(code)
    table["game"].update(dealer=dealer, turn=(dealer + 1) % 4, scores=[3, 5])
    for hand in range(4):
        original = copy.deepcopy(table["game"])
        for _ in range(8):
            turn = table["game"]["turn"]
            reply = cmd(
                clients[turn],
                "action",
                action=dict(type="pass"),
                revision=table["revision"],
            )
            assert reply["ok"], reply
        game = table["game"]
        assert game["phase"] == "round_complete"
        assert game["message"] == (
            "No calls — Pass" if hand % 2 else "No calls — Re-deal"
        )
        assert game["dealer"] == original["dealer"]
        assert game["hands"] == original["hands"]
        assert game["handNumber"] == original["handNumber"]
        assert game["scores"] == [3, 5] and game["results"] == []
        for i, client in enumerate(clients):
            view = state(client)["game"]
            assert view["message"] == game["message"]
            assert view["dealer"] == (game["dealer"] - i) % 4
            assert view["scores"] == ([3, 5] if i % 2 == 0 else [5, 3])
        revision = table["revision"]
        assert cmd(
            clients[1],
            "action",
            action=dict(type="advance"),
            revision=revision,
            gameId=game["id"],
            handNumber=game["handNumber"],
        )["ok"]
        assert table["game"]["phase"] == "round_complete"
        assert table["game"]["nextHandReady"] == [False, True, False, False]
        assert state(clients[1])["game"]["nextHandReady"] == [True, False, False, False]
        # Recover the pending summary and counter from the persisted snapshot.
        mp._tables.clear()
        table = mp.get_table(code)
        assert table["game"] == game
        for seat in (0, 2, 3):
            assert cmd(
                clients[seat],
                "action",
                action=dict(type="advance"),
                revision=revision,
                gameId=game["id"],
                handNumber=game["handNumber"],
            )["ok"]
            if seat != 3:
                assert table["game"]["phase"] == "round_complete"
        game = table["game"]
        assert game["phase"] == "bidding1"
        assert game["dealer"] == (
            (original["dealer"] + 1) % 4 if hand % 2 else original["dealer"]
        )
        assert game["turn"] == (game["dealer"] + 1) % 4
        assert game["consecutivePassOuts"] == (0 if hand % 2 else 1)
        assert game["handNumber"] == original["handNumber"] + 1
        assert game["scores"] == [3, 5] and game["results"] == []
        assert [len(h) for h in game["hands"]] == [5, 5, 5, 5]


def test_disconnect_restart_and_reconnect_restore_the_same_seat_without_a_deadline(tables, monkeypatch):
    connect, tasks, mp = tables
    host, guest = connect(), connect()
    created = cmd(host, "create", name="Host")
    code, token = created["code"], created["token"]
    join(guest, code, 1)
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(phase="bidding1", turn=0, passes=0)
    mp.save(table)
    assert cmd(host, "watch", code=code, token=token)["ok"]
    before = copy.deepcopy(table["game"])
    tasks.clear()
    host.disconnect(namespace=mp.NS)
    guest.disconnect(namespace=mp.NS)
    future = mp.time.time() + 365 * 86400
    monkeypatch.setattr(mp.time, "time", lambda: future)
    mp._tables.clear()
    restored = connect()
    assert cmd(restored, "watch", code=code, token=token)["ok"]
    recovered = mp.get_table(code)
    assert recovered["game"] == before and recovered["status"] == "playing"
    assert recovered["seats"][0]["token"] == token and not recovered["seats"][0].get("bot")
    assert not state(restored)["lobby"]["idleWarning"] and not mp._idle and not tasks


def test_explicit_departure_cannot_reclaim_or_name_team(tables):
    connect, tasks, mp = tables
    host, partner = connect(), connect()
    created = cmd(host, "create", name="Host")
    code = created["code"]
    join(partner, code, 2)
    assert cmd(host, "start")["ok"]
    assert cmd(host, "leave")["ok"]
    assert mp.get_table(code)["seats"][0]["bot"]
    assert cmd(host, "watch", code=code, token=created["token"])["ok"]
    assert state(host)["lobby"]["seat"] is None
    assert not cmd(host, "name", name="Nope")["ok"]


def test_snapshot_recovery_preserves_invite_seats_and_team_names(tables):
    connect, tasks, mp = tables
    host = connect()
    created = cmd(host, "create", name="Host")
    assert cmd(host, "name", name="Saved Stars")["ok"]
    assert cmd(host, "start")["ok"]
    original = copy.deepcopy(mp.get_table(created["code"]))
    mp._tables.clear()
    assert mp.get_table(created["code"]) == original
    assert cmd(host, "watch", code=created["code"], token=created["token"])["ok"]
    assert state(host)["game"]["teamNames"][0] == "Saved Stars"


def test_results_are_server_owned_deduplicated_and_separate_from_hearts(
    tables, accounts, existing_user
):
    from euchre_server.models import EuchreGameResult

    connect, tasks, mp = tables
    sign_in(accounts)
    host, guest = connect(accounts), connect()
    created = cmd(host, "create", name="Ignored")
    code = created["code"]
    join(guest, code, 1)
    assert cmd(host, "name", name="Moon Cats")["ok"]
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(
        phase="game_over",
        scores=[10, 6],
        finishedAt=datetime.now(timezone.utc).isoformat(),
    )
    mp.record_results(table)
    mp.save(table)
    mp.record_results(table)
    mp.save(table)
    assert EuchreGameResult.query.count() == 1
    assert EuchreGameResult.query.one().won
    board = accounts.get("/account/euchre/leaderboard?category=multiplayer").json
    assert board["all_time"][0]["games_won"] == 1
    stats = accounts.get("/account/euchre/multiplayer-results").json
    assert stats["results"][0]["difficulty"] == "multiplayer"
    assert stats["results"][0]["won"]
    assert not cmd(guest, "rematch")["ok"]
    assert cmd(host, "rematch")["ok"]
    assert table["status"] == "waiting"
    assert table["teams"][0]["name"] == "Moon Cats"
    assert table["seats"][1]["name"] == "Guest"
    assert cmd(host, "start")["ok"]
    assert table["game"]["id"] != stats["results"][0]["id"]


def test_account_identity_comes_from_cookie_and_cannot_occupy_two_seats(
    tables, accounts, existing_user
):
    connect, tasks, mp = tables
    sign_in(accounts)
    host, same_user, stranger = connect(accounts), connect(accounts), connect()
    created = cmd(host, "create", name="Spoofed")
    table = mp.get_table(created["code"])
    assert table["seats"][0]["userId"] == 42
    assert table["seats"][0]["name"] == "existing_hearts"
    assert cmd(same_user, "watch", code=created["code"])["ok"]
    assert cmd(same_user, "join", seat=2, name="Spoofed")["ok"]
    assert sum(bool(s and s.get("userId") == 42) for s in table["seats"]) == 1
    assert table["seats"][2]["userId"] == 42
    assert not cmd(stranger, "watch", code=created["code"], token=created["token"])[
        "ok"
    ]


def test_left_bower_follow_suit_and_lone_scoring():
    assert effective("Jd", "h") == "h"
    assert legal_cards(["Jd", "9d"], [dict(seat=0, card="Ah")], "h") == ["Jd"]
    assert winner([dict(seat=0, card="Ah"), dict(seat=1, card="Jd")], "h") == 1
    g = new_game(rng=random.Random(1))
    g.update(
        phase="trick_complete",
        maker=1,
        alone=True,
        trump="h",
        tricks=[0, 5],
        completedTricks=[{}] * 5,
        scores=[0, 6],
    )
    result = apply_action(g, dict(type="advance"))
    assert result["scores"] == [0, 10]
    assert result["phase"] == "game_over"


def test_sign_out_revokes_existing_socket(tables, accounts, existing_user):
    connect, tasks, mp = tables
    sign_in(accounts)
    host = connect(accounts)
    assert cmd(host, "create", name="Ignored")["ok"]
    assert post(accounts, "logout").status_code == 200
    assert not cmd(host, "start")["ok"]


def test_cookie_connection_requires_csrf(accounts):
    from euchre_server import app, socketio

    rejected = socketio.test_client(
        app, namespace="/euchre", flask_test_client=accounts, auth={"csrf": "wrong"}
    )
    assert not rejected.is_connected("/euchre")


def test_last_player_leaving_cancels_without_counting_as_a_completed_game(tables, accounts, existing_user):
    from euchre_server.models import EuchreGameResult

    connect, tasks, mp = tables
    sign_in(accounts)
    host = connect(accounts)
    created = cmd(host, "create", name="Ignored")
    assert cmd(host, "start")["ok"]
    assert cmd(host, "leave")["ok"]
    assert mp.get_table(created["code"])["status"] == "closed"
    assert EuchreGameResult.query.count() == 0


@pytest.mark.parametrize("unseated", [False, True])
def test_waiting_members_survive_sleep_reload_and_only_last_explicit_leave_closes(
    tables, unseated
):
    connect, tasks, mp = tables
    host, guest = connect(), connect()
    created = cmd(host, "create", name="Host")
    code = created["code"]
    token = join(guest, code, 1)
    if unseated:
        assert cmd(guest, "unseat")["ok"]
    host.disconnect(namespace=mp.NS)
    guest.disconnect(namespace=mp.NS)
    table = mp.get_table(code)
    table["touched"] -= 30 * 86400
    mp.save(table)
    # Persist an old touched timestamp as a real restart would encounter it.
    table["touched"] -= 30 * 86400
    from euchre_server.extensions import db
    from euchre_server.models import EuchreTable

    db.session.get(EuchreTable, code).snapshot = json.dumps(table)
    db.session.commit()
    mp._tables.clear()
    other = connect()
    assert cmd(other, "create", name="Another group")["ok"]
    restored_host, restored_guest = connect(), connect()
    assert cmd(restored_host, "watch", code=code, token=created["token"])["ok"]
    assert cmd(restored_guest, "watch", code=code, token=token)["ok"]
    assert state(restored_guest)["lobby"]["isMember"]
    assert cmd(restored_host, "leave")["ok"]
    assert mp.get_table(code)["host"] == token
    assert mp.get_table(code)["status"] == "waiting"
    assert cmd(restored_guest, "leave")["ok"]
    assert mp.get_table(code)["status"] == "closed"





def test_bot_runner_advances_automatically_after_human_action(tables):
    connect, tasks, mp = tables
    host = connect()
    created = cmd(host, "create", name="Host")
    code = created["code"]
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    g = table["game"]
    # A completed trick is advanced exclusively by the service.
    g.update(phase="trick_complete", turn=1, completedTricks=[dict(plays=[], winner=1)])
    mp._jobs.clear()
    assert cmd(host, "watch", code=code, token=created["token"])["ok"]
    tasks[-1]()
    assert table["game"]["phase"] == "playing"


@pytest.mark.parametrize("difficulty", ["easy", "medium"])
def test_seeded_bot_games_finish_with_legal_actions(difficulty):
    for seed in range(5):
        rng = random.Random(seed)
        game = new_game(difficulty, rng)
        for _ in range(2000):
            if game["phase"] == "game_over":
                break
            action = bot_action(game, rng)
            assert action in legal_actions(game)
            game = apply_action(game, action, rng)
        assert game["phase"] == "game_over"


def test_hard_bot_ignores_real_hidden_hands():
    g = new_game("hard", random.Random(2))
    changed = copy.deepcopy(g)
    seat = g["turn"]
    other_seats = [i for i in range(4) if i != seat]
    cards = [c for i in other_seats for c in changed["hands"][i]]
    cards.reverse()
    for i, other in enumerate(other_seats):
        changed["hands"][other] = cards[i * 5 : (i + 1) * 5]
    assert bot_action(g, random.Random(7)) == bot_action(changed, random.Random(7))


def test_both_signed_in_teammates_get_the_win(tables, accounts, existing_user):
    from euchre_server import app
    from euchre_server.extensions import db
    from euchre_server.models import EuchreGameResult
    from tests.conftest import add_profile

    connect, tasks, mp = tables
    add_profile(app, 43, "partner")
    sign_in(accounts)
    partner_http = app.test_client()
    assert sign_in(partner_http, "partner").status_code == 200
    host, partner = connect(accounts), connect(partner_http)
    code = cmd(host, "create", name="Ignored")["code"]
    join(partner, code, 2)
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(
        phase="game_over",
        scores=[10, 7],
        finishedAt=datetime.now(timezone.utc).isoformat(),
    )
    mp.record_results(table)
    mp.save(table)
    assert {(r.user_id, r.won, r.score) for r in EuchreGameResult.query.all()} == {
        (42, True, 10),
        (43, True, 10),
    }
    assert (
        accounts.get("/account/euchre/leaderboard?category=easy").json["all_time"] == []
    )


def test_joining_another_table_requires_leaving_the_current_group(tables):
    connect, tasks, mp = tables
    host, other = connect(), connect()
    first = cmd(host, "create", name="Host")
    second = cmd(other, "create", name="Other")
    assert not cmd(host, "join", code=second["code"], seat=1, name="Ghost")["ok"]
    assert mp.get_table(first["code"])["seats"][0]["token"] == first["token"]


@pytest.mark.parametrize("departure", ["leave", "disconnect"])
@pytest.mark.parametrize("first_action", ["move", "unseat", "reconnect"])
def test_host_succession_keeps_arrival_order_through_seat_changes_and_reload(
    tables, departure, first_action
):
    connect, tasks, mp = tables
    host, first, later = connect(), connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    # Arrival order starts in the waiting room, before choosing a seat.
    first_token = cmd(first, "watch", code=code)["token"]
    join(later, code, 1, "Later")
    assert cmd(first, "join", seat=3, name="First")["ok"]

    if first_action == "move":
        assert cmd(first, "join", seat=2)["ok"]
    elif first_action == "unseat":
        assert cmd(first, "unseat")["ok"]
    else:
        first.disconnect(namespace=mp.NS)
        first = connect()
        assert cmd(first, "watch", code=code, token=first_token)["ok"]
        assert not mp._disconnections

    mp._tables.clear()
    if departure == "leave":
        assert cmd(host, "leave")["ok"]
    else:
        token = mp.get_table(code)["host"]
        host.disconnect(namespace=mp.NS)
        assert mp.get_table(code)["host"] == token
        host = connect()
        assert cmd(host, "watch", code=code, token=token)["ok"]
        assert cmd(host, "leave")["ok"]

    assert mp.get_table(code)["host"] == first_token
    assert state(first)["lobby"]["isHost"]
    assert not state(later)["lobby"]["isHost"]
    assert not cmd(later, "close")["ok"]
    if first_action == "unseat":
        assert cmd(first, "join", seat=0)["ok"]
    assert cmd(first, "start")["ok"]


def test_leaving_and_rejoining_moves_to_end_of_host_succession(tables):
    connect, tasks, mp = tables
    host, returning, next_host = connect(), connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    old_token = join(returning, code, 3, "Returning")
    next_token = join(next_host, code, 2, "Next host")
    assert cmd(returning, "leave")["ok"]
    new_token = join(returning, code, 1, "Returning")
    assert new_token != old_token

    assert cmd(host, "leave")["ok"]
    assert mp.get_table(code)["host"] == next_token
    assert cmd(next_host, "leave")["ok"]
    assert mp.get_table(code)["host"] == new_token
    assert cmd(returning, "close")["ok"]


def test_host_succession_supports_snapshots_without_lobby_arrival_order(tables):
    connect, tasks, mp = tables
    host, first, later = connect(), connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    first_token = join(first, code, 3, "First")
    join(later, code, 1, "Later")
    table = mp.get_table(code)
    for member in mp.members(table):
        member.pop("lobbyJoined", None)
    mp.save(table)
    mp._tables.clear()

    assert cmd(host, "leave")["ok"]
    assert mp.get_table(code)["host"] == first_token


def test_changing_teams_does_not_take_naming_rights_from_the_first_teammate(tables):
    connect, tasks, mp = tables
    host, first = connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    join(first, code, 1, "First opponent")
    assert cmd(host, "join", seat=3)["ok"]
    assert not cmd(host, "name", name="Host steals the name")["ok"]
    assert cmd(first, "name", name="First teammate's choice")["ok"]


def test_returning_after_game_completion_does_not_rewrite_a_forfeit(tables):
    connect, tasks, mp = tables
    host, opponent = connect(), connect()
    created = cmd(host, "create", name="Host")
    join(opponent, created["code"], 1)
    assert cmd(host, "start")["ok"]
    table = mp.get_table(created["code"])
    table["participants"][0]["conceded"] = True
    table["game"].update(
        phase="game_over",
        scores=[10, 4],
        finishedAt=datetime.now(timezone.utc).isoformat(),
    )
    mp.record_results(table)
    mp.save(table)
    assert cmd(host, "watch", code=created["code"], token=created["token"])["ok"]
    assert table["participants"][0]["conceded"]
    assert state(host)["game"]["conceded"]


def test_full_lobby_can_trade_seats_without_leaving_the_group(tables):
    connect, tasks, mp = tables
    players = [connect() for _ in range(4)]
    created = cmd(players[0], "create", name="Host")
    code = created["code"]
    for i in range(1, 4):
        join(players[i], code, i, f"Player {i}")
    assert cmd(players[0], "name", name="Moon Cats")["ok"]
    assert cmd(players[0], "unseat")["ok"]
    view = state(players[0])["lobby"]
    assert view["seat"] is None and view["isMember"] and view["isHost"]
    assert view["unseated"] == [
        dict(name="Host", mine=True, host=True, connected=True, reserved=True)
    ]
    assert "token" not in json.dumps(view)
    assert not cmd(players[0], "start")["ok"]
    assert cmd(players[1], "unseat")["ok"]
    assert cmd(players[0], "join", seat=1)["ok"]
    assert not cmd(players[0], "start")["ok"]
    assert cmd(players[1], "join", seat=0)["ok"]
    table = mp.get_table(code)
    assert [s["name"] for s in table["seats"]] == [
        "Player 1",
        "Host",
        "Player 2",
        "Player 3",
    ]
    assert table["host"] == created["token"]
    assert table["unseated"] == {}
    assert table["teams"][0]["name"] == "Moon Cats"
    assert cmd(players[0], "start")["ok"]
    assert not cmd(players[0], "unseat")["ok"]


def test_unseated_member_reconnects_and_keeps_their_guest_name(tables):
    connect, tasks, mp = tables
    host, guest = connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    token = join(guest, code, 1, "Remember me")
    assert cmd(guest, "unseat")["ok"]
    guest.disconnect(namespace=mp.NS)
    assert not mp._disconnections
    mp._tables.clear()  # Recovery includes the saved unseated membership.
    restored = connect()
    assert cmd(restored, "watch", code=code, token=token)["ok"]
    assert state(restored)["lobby"]["isMember"]
    assert cmd(restored, "join", seat=2)["ok"]
    assert mp.get_table(code)["seats"][2]["name"] == "Remember me"


def test_unseated_player_can_leave_and_disconnected_host_is_replaced(tables):
    connect, tasks, mp = tables
    host, guest = connect(), connect()
    created = cmd(host, "create", name="Host")
    code = created["code"]
    join(guest, code, 1)
    assert cmd(host, "unseat")["ok"]
    assert cmd(host, "create", name="Another table")["ok"]
    host.disconnect(namespace=mp.NS)
    assert mp.get_table(code)["host"] == created["token"]
    host = connect()
    assert cmd(host, "watch", code=code, token=created["token"])["ok"]
    assert cmd(host, "leave")["ok"]
    assert mp.get_table(code)["unseated"] == {}
    assert state(guest)["lobby"]["isHost"]
    assert cmd(guest, "unseat")["ok"]
    assert cmd(guest, "leave")["ok"]
    assert not state(guest)["lobby"]["isMember"]


def test_open_seat_is_reserved_for_members_during_a_full_group_swap(tables):
    connect, tasks, mp = tables
    players = [connect() for _ in range(5)]
    code = cmd(players[0], "create", name="Host")["code"]
    for i in range(1, 4):
        join(players[i], code, i)
    assert cmd(players[0], "unseat")["ok"]
    assert cmd(players[4], "watch", code=code)["ok"]
    assert not cmd(players[4], "join", seat=0, name="Outsider")["ok"]
    assert cmd(players[0], "join", seat=0)["ok"]


def test_play_again_immediately_rematches_same_group_and_preserves_results(
    tables, accounts, existing_user
):
    from euchre_server.models import EuchreGameResult

    connect, tasks, mp = tables
    sign_in(accounts)
    host, guest = connect(accounts), connect()
    code = cmd(host, "create", name="Ignored")["code"]
    join(guest, code, 1)
    assert cmd(host, "name", name="Same partners")["ok"]
    assert cmd(host, "start", difficulty="medium")["ok"]
    table = mp.get_table(code)
    old_id = table["game"]["id"]
    old_seats = copy.deepcopy(table["seats"])
    table["game"].update(
        phase="game_over",
        scores=[10, 4],
        finishedAt=datetime.now(timezone.utc).isoformat(),
    )
    mp.record_results(table)
    mp.save(table)
    assert not cmd(guest, "play_again")["ok"]
    assert cmd(host, "play_again")["ok"]
    assert table["status"] == "playing" and table["game"]["id"] != old_id
    assert table["game"]["difficulty"] == "medium"
    assert table["seats"] == old_seats
    assert table["teams"][0]["name"] == "Same partners"
    assert EuchreGameResult.query.one().game_id == old_id
    assert EuchreGameResult.query.one().won
    assert not cmd(host, "play_again")["ok"]


def test_new_arrivals_appear_in_waiting_room_and_can_name_themselves(tables):
    connect, tasks, mp = tables
    host, arrival = connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    watched = cmd(arrival, "watch", code=code)
    assert watched["ok"] and watched["token"]
    view = state(arrival)["lobby"]
    assert view["isMember"] and view["seat"] is None and view["needsName"]
    assert view["unseated"] == [
        dict(name="Guest", mine=True, host=False, connected=True, reserved=False)
    ]
    assert cmd(arrival, "rename", name="New friend")["ok"]
    assert state(host)["lobby"]["unseated"][0]["name"] == "New friend"
    assert cmd(arrival, "join", seat=2)["ok"]
    assert mp.get_table(code)["seats"][2]["name"] == "New friend"
    assert state(host)["lobby"]["unseated"] == []


def test_waiting_room_allows_extra_players_without_blocking_a_seated_game(tables):
    connect, tasks, mp = tables
    players = [connect() for _ in range(6)]
    code = cmd(players[0], "create", name="Host")["code"]
    for i in range(1, 4):
        join(players[i], code, i)
    for player in players[4:]:
        assert cmd(player, "watch", code=code)["ok"]
    assert len(state(players[0])["lobby"]["unseated"]) == 2
    assert cmd(players[0], "start")["ok"]
    assert state(players[4])["game"]["spectating"]
    assert cmd(players[4], "leave")["ok"]
    assert len(state(players[0])["lobby"]["unseated"]) == 1
    players[5].disconnect(namespace=mp.NS)
    waiting = state(players[0])["lobby"]["unseated"]
    assert len(waiting) == 1 and not waiting[0]["connected"]
    assert not mp._disconnections


def test_signed_in_arrival_uses_account_name_and_waiting_room_survives_reload(
    tables, accounts, existing_user
):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    sign_in(accounts)
    arrival = connect(accounts)
    watched = cmd(arrival, "watch", code=code)
    assert state(host)["lobby"]["unseated"][0]["name"] == "existing_hearts"
    arrival.disconnect(namespace=mp.NS)
    mp._tables.clear()
    restored = connect(accounts)
    assert cmd(restored, "watch", code=code, token=watched["token"])["ok"]
    view = state(restored)["lobby"]
    assert len(view["unseated"]) == 1
    assert view["memberName"] == "existing_hearts"
    assert not view["needsName"]


def test_account_deletion_on_active_turn_schedules_bot_and_broadcasts(
    tables, accounts, existing_user
):
    from euchre_server import app
    from tests.conftest import add_profile

    connect, tasks, mp = tables
    add_profile(app, 43, "player_two")
    add_profile(app, 44, "player_three")
    sign_in(accounts)
    p2_http, p3_http = app.test_client(), app.test_client()
    sign_in(p2_http, "player_two")
    sign_in(p3_http, "player_three")
    p1, p2, p3 = connect(accounts), connect(p2_http), connect(p3_http)
    code = cmd(p1, "create")["code"]
    join(p2, code, 1)
    join(p3, code, 2)
    assert cmd(p1, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(phase="bidding1", turn=0, passes=0)
    mp.save(table)
    mp._jobs.clear()
    tasks.clear()
    p2.get_received(mp.NS)
    p3.get_received(mp.NS)

    assert post(accounts, "delete").status_code == 200
    updated = mp.get_table(code)
    assert updated["status"] == "playing"
    assert updated["seats"][0]["bot"] is True
    assert updated["seats"][0]["name"] == "Bot 1"
    assert "userId" not in updated["seats"][0]
    assert updated["host"] == updated["seats"][1]["token"]
    assert not any(c.get("userId") == 42 for c in mp._clients.values())

    p2_view = state(p2)
    p3_view = state(p3)
    assert p2_view["lobby"]["isHost"] is True
    assert p2_view["lobby"]["seats"][0]["status"] == "ai"
    assert p3_view["lobby"]["seats"][0]["status"] == "ai"
    assert code in mp._jobs and len(tasks) == 1

    before_state = mp.job_state(updated)
    tasks[-1]()
    assert mp.job_state(mp.get_table(code)) != before_state


def test_account_deletion_during_round_complete_advances_when_remaining_ready(
    tables, accounts, existing_user
):
    from euchre_server import app
    from tests.conftest import add_profile

    connect, tasks, mp = tables
    add_profile(app, 43, "player_two")
    add_profile(app, 44, "player_three")
    sign_in(accounts)
    p2_http, p3_http = app.test_client(), app.test_client()
    sign_in(p2_http, "player_two")
    sign_in(p3_http, "player_three")
    p1, p2, p3 = connect(accounts), connect(p2_http), connect(p3_http)
    code = cmd(p1, "create")["code"]
    join(p2, code, 1)
    join(p3, code, 2)
    assert cmd(p1, "start")["ok"]
    table = mp.get_table(code)
    summary = passed_out(table)
    assert ready(p2, summary)["ok"]
    assert ready(p3, summary)["ok"]
    assert table["game"]["phase"] == "round_complete"
    mp._jobs.clear()
    tasks.clear()
    p2.get_received(mp.NS)

    assert post(accounts, "delete").status_code == 200
    updated = mp.get_table(code)
    assert updated["status"] == "playing"
    assert updated["game"]["phase"] == "bidding1"
    assert updated["game"]["handNumber"] == summary["handNumber"] + 1
    assert "nextHandReady" not in updated["game"]
    assert state(p2)["game"]["phase"] == "bidding1"
    if updated["seats"][updated["game"]["turn"]].get("bot"):
        assert code in mp._jobs and len(tasks) == 1

    # Persisted snapshot reflects the advanced hand after reload.
    mp._tables.clear()
    reloaded = mp.get_table(code)
    assert reloaded["game"]["phase"] == "bidding1"
    assert reloaded["game"]["handNumber"] == summary["handNumber"] + 1


def test_account_deletion_cancels_two_player_game_and_broadcasts_closed(
    tables, accounts, existing_user
):
    from euchre_server import app
    from euchre_server.game_limits import open_games
    from euchre_server.models import EuchreGameResult
    from euchre_server.storage_cleanup import open_table_count
    from tests.conftest import add_profile

    connect, tasks, mp = tables
    add_profile(app, 43, "player_two")
    sign_in(accounts)
    p2_http = app.test_client()
    sign_in(p2_http, "player_two")
    p1, p2 = connect(accounts), connect(p2_http)
    code = cmd(p1, "create")["code"]
    join(p2, code, 1)
    assert cmd(p1, "start")["ok"]
    p2.get_received(mp.NS)

    assert post(accounts, "delete").status_code == 200
    updated = mp.get_table(code)
    assert updated["status"] == "closed"
    assert updated["closedReason"] == "one_player"
    assert updated["game"]["phase"] == "game_over"
    assert updated["game"]["cancelled"] is True
    assert updated["game"]["conceded"] is True
    assert "_closed_at" in updated
    assert open_table_count() == 0
    assert open_games("account:43") == 0
    assert EuchreGameResult.query.count() == 0

    p2_view = state(p2)
    assert p2_view["lobby"]["status"] == "closed"
    assert p2_view["lobby"]["closedReason"] == "one_player"


@pytest.mark.parametrize("lobby_status", ["waiting", "playing"])
def test_account_deletion_closes_empty_tables_and_enables_compaction(
    tables, accounts, existing_user, lobby_status
):
    from euchre_server.extensions import db
    from euchre_server.models import EuchreGameResult, EuchreTable
    from euchre_server.storage_cleanup import (
        RETENTION_SECONDS,
        cleanup_closed_games,
        open_table_count,
    )

    connect, tasks, mp = tables
    sign_in(accounts)
    host = connect(accounts)
    code = cmd(host, "create")["code"]
    if lobby_status == "playing":
        assert cmd(host, "start")["ok"]

    assert post(accounts, "delete").status_code == 200
    updated = mp.get_table(code)
    assert updated["status"] == "closed"
    assert updated["host"] is None
    assert "_closed_at" in updated
    if lobby_status == "playing":
        assert updated["closedReason"] == "empty"
        assert updated["game"]["phase"] == "game_over"
        assert updated["game"]["cancelled"] is True
    assert open_table_count() == 0
    assert EuchreGameResult.query.count() == 0

    # Once retention passes, storage cleanup compacts the closed table.
    from euchre_server.time_utils import utcfromtimestamp

    row = db.session.get(EuchreTable, code)
    future = updated["_closed_at"] + RETENTION_SECONDS + 1
    row.updated_at = utcfromtimestamp(updated["_closed_at"])
    db.session.commit()
    assert cleanup_closed_games(future)["tables_compacted"] == 1
    assert json.loads(db.session.get(EuchreTable, code).snapshot)["_storage_pruned"] is True


def test_account_deletion_of_unseated_member_keeps_solo_multiplayer_game_running(
    tables, accounts, existing_user
):
    from euchre_server import app
    from tests.conftest import add_profile

    connect, tasks, mp = tables
    add_profile(app, 43, "spectator_user")
    sign_in(accounts)
    spec_http = app.test_client()
    sign_in(spec_http, "spectator_user")
    host, spec = connect(accounts), connect(spec_http)
    code = cmd(host, "create")["code"]
    assert cmd(spec, "watch", code=code)["ok"]
    assert cmd(host, "start")["ok"]

    assert post(spec_http, "delete").status_code == 200
    updated = mp.get_table(code)
    assert updated["status"] == "playing"
    assert updated["unseated"] == {}
    assert updated["game"]["phase"] != "game_over"


def test_account_deletion_in_waiting_lobby_migrates_host_and_broadcasts(
    tables, accounts, existing_user
):
    from euchre_server import app
    from tests.conftest import add_profile

    connect, tasks, mp = tables
    add_profile(app, 43, "player_two")
    sign_in(accounts)
    p2_http = app.test_client()
    sign_in(p2_http, "player_two")
    host, guest = connect(accounts), connect(p2_http)
    code = cmd(host, "create")["code"]
    join(guest, code, 2)
    guest.get_received(mp.NS)

    assert post(accounts, "delete").status_code == 200
    updated = mp.get_table(code)
    assert updated["status"] == "waiting"
    assert updated["seats"][0] is None
    assert updated["host"] == updated["seats"][2]["token"]
    assert state(guest)["lobby"]["isHost"] is True


def test_watch_on_focus_does_not_bump_revision_save_or_abort_active_bot_job(
    tables, monkeypatch
):
    connect, tasks, mp = tables
    host, guest = connect(), connect()
    created = cmd(host, "create", name="Host", utcOffsetMinutes=420)
    code = created["code"]
    join(guest, code, 2, "Guest")
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(phase="bidding1", turn=1, passes=0)
    mp.save(table)
    mp._jobs.clear()
    tasks.clear()
    assert cmd(host, "watch", code=code, token=created["token"], utcOffsetMinutes=420)[
        "ok"
    ]
    assert code in mp._jobs and len(tasks) == 1
    active_job = tasks[0]

    rev_before = table["revision"]
    save_calls = []
    real_save = mp.save
    monkeypatch.setattr(mp, "save", lambda t: save_calls.append(t["code"]) or real_save(t))
    host.get_received(mp.NS)
    guest.get_received(mp.NS)

    # Repeated focus/tab-switch watches must not bump revision, write DB, or broadcast to peers.
    for _ in range(3):
        assert cmd(
            host, "watch", code=code, token=created["token"], utcOffsetMinutes=420
        )["ok"]
    assert table["revision"] == rev_before
    assert save_calls == []
    assert len(tasks) == 1
    assert state(host)["lobby"]["revision"] == rev_before
    assert guest.get_received(mp.NS) == []

    # Even if another seat updates its timezone offset, the active bot job still finishes cleanly.
    assert cmd(
        guest,
        "watch",
        code=code,
        token=table["seats"][2]["token"],
        utcOffsetMinutes=-420,
    )["ok"]
    assert table["revision"] == rev_before + 1
    assert len(tasks) == 1

    before_state = mp.job_state(table)
    active_job()
    assert mp.job_state(table) != before_state


def test_bot_job_exception_cleans_up_jobs_registry_in_finally(tables, monkeypatch):
    connect, tasks, mp = tables
    host = connect()
    created = cmd(host, "create", name="Host")
    code = created["code"]
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    table["game"].update(phase="bidding1", turn=1, passes=0)
    mp.save(table)
    mp._jobs.clear()
    tasks.clear()
    assert cmd(host, "watch", code=code, token=created["token"])["ok"]
    assert code in mp._jobs and len(tasks) == 1

    real_bot_action = mp.bot_action

    def explode(*args, **kwargs):
        raise RuntimeError("unexpected bot error")

    monkeypatch.setattr(mp, "bot_action", explode)
    with pytest.raises(RuntimeError, match="unexpected bot error"):
        tasks[-1]()
    # _jobs[code] must be cleared by finally so table automation is never permanently frozen.
    assert code not in mp._jobs

    monkeypatch.setattr(mp, "bot_action", real_bot_action)
    assert cmd(host, "watch", code=code, token=created["token"])["ok"]
    assert code in mp._jobs and len(tasks) == 2
    before_state = mp.job_state(table)
    tasks[-1]()
    assert mp.job_state(table) != before_state


def test_join_preserves_utc_offset_minutes_for_non_host_participants(tables):
    connect, tasks, mp = tables
    host, guest = connect(), connect()
    code = cmd(host, "create", name="Host", utcOffsetMinutes=420)["code"]
    assert cmd(guest, "watch", code=code)["ok"]
    assert cmd(guest, "join", seat=1, name="Guest", utcOffsetMinutes=-300)["ok"]
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    assert table["seats"][1]["utcOffsetMinutes"] == -300
    by_seat = {p["seat"]: p for p in table["participants"]}
    assert by_seat[0]["utcOffsetMinutes"] == 420
    assert by_seat[1]["utcOffsetMinutes"] == -300


def test_unwatch_normalizes_lowercase_lobby_code(tables):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    assert any(c.get("code") == code for c in mp._clients.values())
    assert cmd(host, "unwatch", code=code.lower())["ok"]
    assert not any(c.get("code") == code for c in mp._clients.values())


def test_rematch_clears_bot_seats_including_departed_human_names(tables):
    connect, tasks, mp = tables
    host, guest, partner = connect(), connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    join(guest, code, 1, "Departing Dave")
    join(partner, code, 2, "Partner Pat")
    assert cmd(host, "start")["ok"]
    assert cmd(guest, "leave")["ok"]
    table = mp.get_table(code)
    assert table["seats"][1]["bot"] is True
    table["game"].update(
        phase="game_over",
        scores=[10, 4],
        finishedAt=datetime.now(timezone.utc).isoformat(),
    )
    mp.record_results(table)
    mp.save(table)
    assert cmd(host, "rematch")["ok"]
    assert table["status"] == "waiting"
    assert table["seats"][1] is None
    assert table["seats"][3] is None
    assert table["seats"][0]["name"] == "Host"
    assert table["seats"][2]["name"] == "Partner Pat"


def test_restart_preserves_recent_waiting_lobby_and_closes_stale_ones(
    app, existing_user, tmp_path
):
    from euchre_server import create_app
    from euchre_server import euchre_multiplayer as mp
    from euchre_server.extensions import db
    from euchre_server.models import EuchreTable
    from euchre_server.schema import upgrade_schema
    from sqlalchemy import text
    from tests.conftest import CSRF

    config = {
        **app.config,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'restart.sqlite'}",
    }
    peer = app.extensions["accounts"]
    first = create_app(config, accounts=peer)
    with first.app_context():
        db.session.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        db.session.execute(text("INSERT INTO users (id) VALUES (42)"))
        db.session.commit()
        upgrade_schema()
        http = first.test_client()
        sign_in(http)
        sock = first.extensions["socketio"].test_client(
            first, namespace=mp.NS, flask_test_client=http, auth={"csrf": CSRF}
        )
        created = cmd(sock, "create")
        assert created["ok"]
        code, token = created["code"], created["token"]
        assert cmd(sock, "name", name="Saved Stars")["ok"]
        fresh_before = json.loads(db.session.get(EuchreTable, code).snapshot)

        # Insert an abandoned waiting lobby older than LOBBY_RECONNECT_SECONDS.
        stale_snapshot = copy.deepcopy(fresh_before)
        stale_snapshot["code"] = "STALE1"
        stale_snapshot["touched"] = mp.time.time() - mp.LOBBY_RECONNECT_SECONDS - 5
        db.session.add(
            EuchreTable(code="STALE1", snapshot=json.dumps(stale_snapshot))
        )
        db.session.commit()
        sock.disconnect(namespace=mp.NS)

    restarted = create_app(config, accounts=peer)
    with restarted.app_context():
        assert json.loads(db.session.get(EuchreTable, code).snapshot) == fresh_before
        assert json.loads(db.session.get(EuchreTable, "STALE1").snapshot)["status"] == "closed"
        http2 = restarted.test_client()
        sign_in(http2)
        sock2 = restarted.extensions["socketio"].test_client(
            restarted, namespace=mp.NS, flask_test_client=http2, auth={"csrf": CSRF}
        )
        assert cmd(sock2, "watch", code=code, token=token)["ok"]
        assert state(sock2)["lobby"]["teams"][0]["name"] == "Saved Stars"
        assert code not in mp._empty_lobbies
        sock2.disconnect(namespace=mp.NS)


def test_round_complete_accepts_legacy_exact_revision_and_rejects_stale(tables):
    connect, tasks, mp = tables
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    assert cmd(host, "start")["ok"]
    table = mp.get_table(code)
    summary = passed_out(table)
    assert not cmd(
        host, "action", action=dict(type="advance"), revision=table["revision"] - 1
    )["ok"]
    assert cmd(
        host, "action", action=dict(type="advance"), revision=table["revision"]
    )["ok"]
    assert table["game"]["phase"] == "bidding1"
    assert table["game"]["handNumber"] == summary["handNumber"] + 1


def test_restart_schedules_per_member_expiry_and_spectator_does_not_cancel(
    app, existing_user, tmp_path, monkeypatch
):
    from euchre_server import create_app
    from euchre_server import euchre_multiplayer as mp
    from euchre_server.extensions import db
    from euchre_server.schema import upgrade_schema
    from flask_socketio import SocketIO
    from sqlalchemy import text
    from tests.conftest import CSRF

    config = {
        **app.config,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'restart_members.sqlite'}",
    }
    peer = app.extensions["accounts"]
    first = create_app(config, accounts=peer)
    with first.app_context():
        db.session.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        db.session.execute(text("INSERT INTO users (id) VALUES (42)"))
        db.session.commit()
        upgrade_schema()

        def open_socket(http=None):
            http = http or first.test_client()
            return first.extensions["socketio"].test_client(
                first, namespace=mp.NS, flask_test_client=http, auth={"csrf": CSRF}
            )

        # Waiting lobby with host (seat 0), returning guest (seat 1),
        # absent reserved unseated member (was seat 2), and absent seated member (seat 3).
        host, returning, reserved_guest, absent_seated = (
            open_socket(),
            open_socket(),
            open_socket(),
            open_socket(),
        )
        created = cmd(host, "create", name="Host")
        code_wait, host_token = created["code"], created["token"]
        returning_token = join(returning, code_wait, 1, "Returning")
        reserved_token = join(reserved_guest, code_wait, 2, "Swapping")
        assert cmd(reserved_guest, "unseat")["ok"]
        absent_seated_token = join(absent_seated, code_wait, 3, "Ghost Seat")

        # Finished lobby where nobody returns, only a spectator watches after restart.
        fin_host, fin_guest = open_socket(), open_socket()
        fin_created = cmd(fin_host, "create", name="Finished Host")
        code_fin, fin_host_token = fin_created["code"], fin_created["token"]
        fin_guest_token = join(fin_guest, code_fin, 1, "Finished Guest")
        assert cmd(fin_host, "start")["ok"]
        fin_table = mp.get_table(code_fin)
        fin_table["game"].update(
            phase="game_over",
            scores=[10, 4],
            finishedAt=datetime.now(timezone.utc).isoformat(),
        )
        mp.record_results(fin_table)
        mp.save(fin_table)

        for s in (host, returning, reserved_guest, absent_seated, fin_host, fin_guest):
            s.disconnect(namespace=mp.NS)

    mp.cancel_all_timers()
    mp._tables.clear()
    mp._clients.clear()

    startup_tasks = []
    monkeypatch.setattr(
        mp,
        "_start_timer",
        lambda job: startup_tasks.append(job) or job,
    )

    restarted = create_app(config, accounts=peer)
    with restarted.app_context():
        assert code_wait in mp._empty_lobbies
        assert code_fin in mp._empty_lobbies
        for key in (
            (code_wait, host_token),
            (code_wait, returning_token),
            (code_wait, reserved_token),
            (code_wait, absent_seated_token),
            (code_fin, fin_host_token),
            (code_fin, fin_guest_token),
        ):
            assert key in mp._lobby_departures

        def open_restarted():
            return restarted.extensions["socketio"].test_client(
                restarted,
                namespace=mp.NS,
                flask_test_client=restarted.test_client(),
                auth={"csrf": CSRF},
            )

        # Spectator watching a finished lobby must not cancel its empty-lobby expiry.
        spectator = open_restarted()
        assert cmd(spectator, "watch", code=code_fin)["ok"]
        assert code_fin in mp._empty_lobbies
        spectator.get_received(mp.NS)

        # Only the non-host returning player reconnects to the waiting lobby.
        returning2 = open_restarted()
        assert cmd(returning2, "watch", code=code_wait, token=returning_token)["ok"]
        assert code_wait not in mp._empty_lobbies
        assert (code_wait, returning_token) not in mp._lobby_departures
        assert (code_wait, host_token) in mp._lobby_departures
        assert (code_wait, reserved_token) in mp._lobby_departures
        assert (code_wait, absent_seated_token) in mp._lobby_departures
        assert not cmd(returning2, "start")["ok"]

        for task in list(startup_tasks):
            task()

        # Absent host, absent reserved unseated player, and absent seated player are all cleared.
        waited = mp.get_table(code_wait)
        assert waited["status"] == "waiting"
        assert waited["host"] == returning_token
        assert waited["seats"][0] is None
        assert waited["seats"][1]["token"] == returning_token
        assert waited["seats"][3] is None
        assert waited["unseated"] == {}
        assert state(returning2)["lobby"]["isHost"] is True
        assert cmd(returning2, "start")["ok"]

        # Finished lobby with only a spectator closes cleanly once the grace window elapses.
        assert mp.get_table(code_fin)["status"] == "closed"
        assert state(spectator)["lobby"]["status"] == "closed"

        returning2.disconnect(namespace=mp.NS)
        spectator.disconnect(namespace=mp.NS)


def test_signed_in_watch_with_stale_token_reclaims_membership_without_duplicates(
    tables, accounts, existing_user
):
    from euchre_server import app
    from tests.conftest import add_profile

    connect, tasks, mp = tables
    add_profile(app, 43, "other_player")
    sign_in(accounts)
    other_http = app.test_client()
    sign_in(other_http, "other_player")

    host = connect(accounts)
    created = cmd(host, "create")
    code, current_token = created["code"], created["token"]

    # Second device/tab with a stale token in localStorage reclaims existing waiting seat.
    second_device = connect(accounts)
    watched = cmd(second_device, "watch", code=code, token="stale-old-token")
    assert watched["ok"]
    assert watched["token"] == current_token
    view = state(second_device)["lobby"]
    assert view["seat"] == 0
    assert view["unseated"] == []
    assert cmd(second_device, "join", seat=2)["ok"]
    assert mp.get_table(code)["seats"][2]["token"] == current_token

    # Another signed-in user supplying the real token is still rejected.
    hijacker = connect(other_http)
    rejected = cmd(hijacker, "watch", code=code, token=current_token)
    assert not rejected["ok"]
    assert "Sign in to the account" in rejected["error"]

    # During an active game, a stale token still reclaims the player's seat instead of spectating.
    assert cmd(second_device, "start")["ok"]
    reconnected = connect(accounts)
    reclaimed = cmd(reconnected, "watch", code=code, token="stale-old-token")
    assert reclaimed["ok"]
    assert reclaimed["token"] == current_token
    play_view = state(reconnected)
    assert play_view["lobby"]["seat"] == 2
    assert play_view["game"]["spectating"] is False
    assert any(card is not None for card in play_view["game"]["hands"][0])


def test_unwatch_and_table_switch_broadcast_presence_to_remaining_players(tables):
    connect, tasks, mp = tables
    host, guest = connect(), connect()
    code1 = cmd(host, "create", name="Host")["code"]
    guest_token = join(guest, code1, 1, "Guest")
    host.get_received(mp.NS)

    # unwatch immediately shows guest disconnected to remaining lobby members.
    assert cmd(guest, "unwatch", code=code1)["ok"]
    assert state(host)["lobby"]["seats"][1]["connected"] is False

    # Reconnecting brings presence back; switching tables via create broadcasts disconnect.
    assert cmd(guest, "watch", code=code1, token=guest_token)["ok"]
    assert state(host)["lobby"]["seats"][1]["connected"] is True
    host.get_received(mp.NS)
    code2 = cmd(guest, "create", name="Other Table")["code"]
    assert state(host)["lobby"]["seats"][1]["connected"] is False

    # Switching tables via watch also broadcasts disconnect to the previous table.
    assert cmd(guest, "watch", code=code1, token=guest_token)["ok"]
    assert state(host)["lobby"]["seats"][1]["connected"] is True
    host.get_received(mp.NS)
    assert cmd(guest, "watch", code=code2)["ok"]
    assert state(host)["lobby"]["seats"][1]["connected"] is False

    # Multi-tab: unwatching one tab while another tab remains connected stays connected.
    guest_tab2 = connect()
    assert cmd(guest, "watch", code=code1, token=guest_token)["ok"]
    assert cmd(guest_tab2, "watch", code=code1, token=guest_token)["ok"]
    host.get_received(mp.NS)
    assert cmd(guest_tab2, "unwatch", code=code1)["ok"]
    assert host.get_received(mp.NS) == []


def test_non_ascii_csrf_and_service_tokens_reject_without_type_error(
    accounts, existing_user
):
    from euchre_server import app, socketio
    from euchre_server import euchre_multiplayer as mp

    sign_in(accounts)
    client = socketio.test_client(
        app,
        namespace=mp.NS,
        flask_test_client=accounts,
        auth={"csrf": "caf\u00e9"},
    )
    assert not client.is_connected(mp.NS)

    response = accounts.post(
        "/_internal/games/v1/euchre/delete-user",
        headers={
            "X-Cards-Service": "accounts",
            "Authorization": "Bearer caf\u00e9",
        },
        json={"user_id": 42, "request_id": "0" * 32},
    )
    assert response.status_code == 401


def _prime_final_trick_complete(table):
    """Put a playing table into the 5th trick_complete pause that ends the match."""
    trick = [
        dict(seat=0, card=dict(suit="hearts", rank="A")),
        dict(seat=1, card=dict(suit="hearts", rank="K")),
        dict(seat=2, card=dict(suit="hearts", rank="Q")),
        dict(seat=3, card=dict(suit="hearts", rank="10")),
    ]
    table["game"].update(
        phase="trick_complete",
        turn=0,
        trump="hearts",
        maker=0,
        alone=False,
        sittingOut=None,
        scores=[9, 0],
        tricks=[5, 0],
        hands=[[], [], [], []],
        trick=trick,
        completedTricks=[dict(plays=copy.deepcopy(trick), winner=0) for _ in range(5)],
    )


def test_game_finish_schedules_disconnect_expiry_and_migrates_host(tables):
    from euchre_server.storage_cleanup import open_table_count

    connect, tasks, mp = tables
    host, guest = connect(), connect()
    created = cmd(host, "create", name="Host")
    code, host_token = created["code"], created["token"]
    guest_token = join(guest, code, 1, "Guest")
    assert cmd(host, "start")["ok"]

    table = mp.get_table(code)
    _prime_final_trick_complete(table)
    mp.save(table)
    mp._jobs.clear()
    tasks.clear()
    # Arm the automatic trick_complete task, then host disconnects before it completes.
    assert cmd(guest, "watch", code=code, token=guest_token)["ok"]
    assert len(tasks) == 1
    finish_task = tasks.pop(0)
    host.disconnect(namespace=mp.NS)
    assert (code, host_token) not in mp._lobby_departures
    assert not tasks

    guest.get_received(mp.NS)
    finish_task()

    assert table["status"] == "finished"
    assert (code, host_token) in mp._lobby_departures
    assert code not in mp._empty_lobbies
    assert len(tasks) == 1
    # Before host expires, guest is still waiting for host.
    assert state(guest)["lobby"]["isHost"] is False
    assert not cmd(guest, "rematch")["ok"]

    # Once host's disconnect timer fires, host expires and migrates to guest.
    tasks.pop(0)()
    assert table["status"] == "finished"
    assert table["seats"][0] is None
    assert table["host"] == guest_token
    assert state(guest)["lobby"]["isHost"] is True
    assert cmd(guest, "rematch")["ok"]
    assert table["status"] == "waiting"
    assert cmd(guest, "leave")["ok"]
    assert table["status"] == "closed"
    assert open_table_count() == 0


def test_game_finish_with_all_members_disconnected_or_remaining_leaving_closes_table(
    tables,
):
    from euchre_server.storage_cleanup import open_table_count

    connect, tasks, mp = tables

    # Case 1: All players disconnect before the final trick_complete finishes;
    # even a spectator watching must not keep the finished table open.
    host1, guest1, spectator = connect(), connect(), connect()
    created1 = cmd(host1, "create", name="Host 1")
    code1, host1_token = created1["code"], created1["token"]
    guest1_token = join(guest1, code1, 1, "Guest 1")
    assert cmd(host1, "start")["ok"]
    assert cmd(spectator, "watch", code=code1)["ok"]

    table1 = mp.get_table(code1)
    _prime_final_trick_complete(table1)
    mp.save(table1)
    mp._jobs.clear()
    tasks.clear()
    assert cmd(guest1, "watch", code=code1, token=guest1_token)["ok"]
    finish_task1 = tasks.pop(0)
    host1.disconnect(namespace=mp.NS)
    guest1.disconnect(namespace=mp.NS)
    assert not tasks

    spectator.get_received(mp.NS)
    finish_task1()

    assert table1["status"] == "finished"
    assert (code1, host1_token) in mp._lobby_departures
    assert (code1, guest1_token) in mp._lobby_departures
    assert code1 in mp._empty_lobbies
    assert len(tasks) == 2

    for task in list(tasks):
        task()
    assert table1["status"] == "closed"
    assert state(spectator)["lobby"]["status"] == "closed"

    # Case 2: Host disconnected before finish, guest clicks Leave Lobby before host expires;
    # host's scheduled timer still closes the finished table instead of leaking it.
    host2, guest2 = connect(), connect()
    created2 = cmd(host2, "create", name="Host 2")
    code2, host2_token = created2["code"], created2["token"]
    guest2_token = join(guest2, code2, 1, "Guest 2")
    assert cmd(host2, "start")["ok"]

    table2 = mp.get_table(code2)
    _prime_final_trick_complete(table2)
    mp.save(table2)
    mp._jobs.clear()
    tasks.clear()
    assert cmd(guest2, "watch", code=code2, token=guest2_token)["ok"]
    finish_task2 = tasks.pop(0)
    host2.disconnect(namespace=mp.NS)
    finish_task2()
    assert len(tasks) == 1
    host2_expiry = tasks.pop(0)

    assert cmd(guest2, "leave")["ok"]
    assert table2["status"] == "finished"
    # Leaving must not reset host2's already-scheduled timer.
    assert not tasks
    host2_expiry()
    assert table2["status"] == "closed"
    assert open_table_count() == 0


def test_rematch_prunes_disconnected_unseated_members_and_host_migrates_to_connected(
    tables,
):
    from euchre_server.storage_cleanup import open_table_count

    connect, tasks, mp = tables
    host, visitor, connected_visitor, player_c = (
        connect(),
        connect(),
        connect(),
        connect(),
    )
    code = cmd(host, "create", name="Host")["code"]
    # Disconnected visitor arrives before Player C (lower lobbyJoined).
    visitor_token = cmd(visitor, "watch", code=code)["token"]
    connected_visitor_token = cmd(connected_visitor, "watch", code=code)["token"]
    player_c_token = join(player_c, code, 1, "Player C")
    assert cmd(host, "start")["ok"]

    # Visitor disconnects during active play (no timer scheduled yet).
    visitor.disconnect(namespace=mp.NS)
    table = mp.get_table(code)
    _prime_final_trick_complete(table)
    mp.save(table)
    mp._jobs.clear()
    tasks.clear()
    assert cmd(host, "watch", code=code, token=table["host"])["ok"]
    tasks.pop(0)()
    assert table["status"] == "finished"
    assert (code, visitor_token) in mp._lobby_departures

    # Back to Lobby ("rematch") prunes disconnected unseated visitors while keeping connected ones.
    assert cmd(host, "rematch")["ok"]
    assert table["status"] == "waiting"
    assert visitor_token not in table["unseated"]
    assert (code, visitor_token) not in mp._lobby_departures
    assert connected_visitor_token in table["unseated"]

    # When connected_visitor leaves too and host leaves, Player C becomes host and can start or close.
    assert cmd(connected_visitor, "leave")["ok"]
    assert cmd(host, "leave")["ok"]
    assert table["host"] == player_c_token
    assert state(player_c)["lobby"]["isHost"] is True
    assert cmd(player_c, "leave")["ok"]
    assert table["status"] == "closed"
    assert open_table_count() == 0


def test_host_leaving_finished_table_prefers_connected_member_over_disconnected_unseated(
    tables,
):
    connect, tasks, mp = tables
    host, visitor, player_c = connect(), connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    visitor_token = cmd(visitor, "watch", code=code)["token"]
    player_c_token = join(player_c, code, 1, "Player C")
    assert cmd(host, "start")["ok"]

    visitor.disconnect(namespace=mp.NS)
    table = mp.get_table(code)
    _prime_final_trick_complete(table)
    mp.save(table)
    mp._jobs.clear()
    tasks.clear()
    assert cmd(host, "watch", code=code, token=table["host"])["ok"]
    tasks.pop(0)()
    assert table["status"] == "finished"

    # Host leaves before disconnected visitor's timer fires: host migrates to connected Player C.
    assert cmd(host, "leave")["ok"]
    assert table["host"] == player_c_token
    assert state(player_c)["lobby"]["isHost"] is True
    assert visitor_token in table["unseated"]


@pytest.mark.parametrize("bad_token", [[], {}, 123, True])
def test_watch_ignores_non_string_and_unhashable_tokens(
    tables, accounts, existing_user, bad_token
):
    connect, tasks, mp = tables
    sign_in(accounts)
    host = connect(accounts)
    created = cmd(host, "create")
    code, host_token = created["code"], created["token"]

    # Signed-in user sending an unhashable/non-string token still reclaims their own seat cleanly.
    reclaim = connect(accounts)
    res_signed_in = cmd(reclaim, "watch", code=code, token=bad_token)
    assert res_signed_in["ok"]
    assert res_signed_in["token"] == host_token

    # Guest watching a waiting lobby with an unhashable token is admitted cleanly as an unseated visitor.
    guest_wait = connect()
    res_wait = cmd(guest_wait, "watch", code=code, token=bad_token)
    assert res_wait["ok"]
    assert isinstance(res_wait["token"], str) and res_wait["token"]

    # Guest spectating a started game with an unhashable token succeeds without TypeError.
    assert cmd(host, "start")["ok"]
    spectator = connect()
    res_play = cmd(spectator, "watch", code=code, token=bad_token)
    assert res_play["ok"]
    assert res_play["token"] is None
    assert state(spectator)["game"]["spectating"] is True


def test_finished_table_host_migration_prefers_seated_humans_over_unseated_visitors(
    tables,
):
    connect, tasks, mp = tables
    host, visitor, player_b, player_c = connect(), connect(), connect(), connect()
    code = cmd(host, "create", name="Host")["code"]
    # Unseated visitor arrives first (lower lobbyJoined than both seated players).
    visitor_token = cmd(visitor, "watch", code=code)["token"]
    player_b_token = join(player_b, code, 1, "Player B")
    player_c_token = join(player_c, code, 2, "Player C")
    assert cmd(host, "start")["ok"]

    # Finish the game with Player B disconnected and Visitor + Player C connected.
    player_b.disconnect(namespace=mp.NS)
    table = mp.get_table(code)
    _prime_final_trick_complete(table)
    mp.save(table)
    mp._jobs.clear()
    tasks.clear()
    assert cmd(host, "watch", code=code, token=table["host"])["ok"]
    tasks.pop(0)()
    assert table["status"] == "finished"

    # Host leaves: connected seated Player C beats both connected unseated Visitor
    # (despite lower lobbyJoined) and disconnected seated Player B.
    assert cmd(host, "leave")["ok"]
    assert table["status"] == "finished"
    assert table["host"] == player_c_token
    assert state(player_c)["lobby"]["isHost"] is True
    assert state(visitor)["lobby"]["isHost"] is False
    assert visitor_token in table["unseated"]

    # Player C leaves: disconnected seated Player B still beats connected unseated Visitor.
    assert cmd(player_c, "leave")["ok"]
    assert table["status"] == "finished"
    assert table["host"] == player_b_token
    assert state(visitor)["lobby"]["isHost"] is False

    # When Player B reconnects, Player B is host and can play again or return to lobby.
    player_b_reconnected = connect()
    assert cmd(player_b_reconnected, "watch", code=code, token=player_b_token)["ok"]
    assert state(player_b_reconnected)["lobby"]["isHost"] is True
    assert cmd(player_b_reconnected, "play_again")["ok"]
    assert table["status"] == "playing"


def test_finished_table_closes_when_last_seated_human_leaves_or_expires_with_unseated_visitor(
    tables, accounts, existing_user
):
    from euchre_server.models import EuchreGameResult
    from euchre_server.storage_cleanup import open_table_count

    connect, tasks, mp = tables
    sign_in(accounts)

    # Case 1: Last seated human leaves a finished table while a connected unseated visitor remains.
    host1, visitor1 = connect(accounts), connect()
    code1 = cmd(host1, "create")["code"]
    assert cmd(visitor1, "watch", code=code1)["ok"]
    assert cmd(host1, "start")["ok"]
    table1 = mp.get_table(code1)
    trick = [
        dict(seat=0, card="Ah"),
        dict(seat=1, card="Kh"),
        dict(seat=2, card="Qh"),
        dict(seat=3, card="Th"),
    ]
    table1["game"].update(
        phase="trick_complete",
        turn=0,
        trump="h",
        maker=0,
        alone=False,
        sittingOut=None,
        scores=[9, 0],
        tricks=[5, 0],
        hands=[[], [], [], []],
        trick=trick,
        completedTricks=[dict(plays=copy.deepcopy(trick), winner=0) for _ in range(5)],
    )
    mp.save(table1)
    mp._jobs.clear()
    tasks.clear()
    assert cmd(host1, "watch", code=code1, token=table1["host"])["ok"]
    tasks.pop(0)()
    assert table1["status"] == "finished"

    visitor1.get_received(mp.NS)
    assert cmd(host1, "leave")["ok"]
    assert table1["status"] == "closed"
    assert table1["host"] is None
    visitor1_view = state(visitor1)["lobby"]
    assert visitor1_view["status"] == "closed"
    assert visitor1_view["isHost"] is False
    result = EuchreGameResult.query.one()
    assert result.won and not result.conceded

    # Case 2: Disconnected host expires via close_empty on a finished table with a connected
    # unseated visitor (lower lobbyJoined) and another seated human, then last seated human expires.
    host2, visitor2, player_b = connect(), connect(), connect()
    created2 = cmd(host2, "create", name="Host 2")
    code2, host2_token = created2["code"], created2["token"]
    assert cmd(visitor2, "watch", code=code2)["ok"]
    player_b_token = join(player_b, code2, 1, "Player B")
    assert cmd(host2, "start")["ok"]

    table2 = mp.get_table(code2)
    _prime_final_trick_complete(table2)
    mp.save(table2)
    mp._jobs.clear()
    tasks.clear()
    assert cmd(player_b, "watch", code=code2, token=player_b_token)["ok"]
    finish_task2 = tasks.pop(0)
    host2.disconnect(namespace=mp.NS)
    finish_task2()
    assert table2["status"] == "finished"
    assert (code2, host2_token) in mp._lobby_departures
    assert len(tasks) == 1

    # Host expires -> migrates to seated Player B, NOT the earlier connected unseated visitor.
    tasks.pop(0)()
    assert table2["status"] == "finished"
    assert table2["host"] == player_b_token
    assert state(player_b)["lobby"]["isHost"] is True
    assert state(visitor2)["lobby"]["isHost"] is False

    # Player B disconnects and expires -> zero seated humans remain, so finished table closes.
    player_b.disconnect(namespace=mp.NS)
    assert (code2, player_b_token) in mp._lobby_departures
    assert len(tasks) == 1
    visitor2.get_received(mp.NS)
    tasks.pop(0)()
    assert table2["status"] == "closed"
    assert table2["host"] is None
    visitor2_view = state(visitor2)["lobby"]
    assert visitor2_view["status"] == "closed"
    assert visitor2_view["isHost"] is False
    assert open_table_count() == 0


def test_game_gate_reentrancy_and_per_thread_ownership():
    import threading
    from euchre_server.game_accounts import GameGate

    gate = GameGate()
    assert gate.owner is None
    assert not gate._is_owned()

    acquired = threading.Event()
    release = threading.Event()
    other_results = {}

    def holder():
        with gate:
            with gate:
                other_results["inside_owner"] = gate.owner
                other_results["inside_owned"] = gate._is_owned()
                acquired.set()
                release.wait(timeout=5)
        other_results["after_owner"] = gate.owner

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert acquired.wait(timeout=5)
        # Main thread does not hold the gate, so outside_gate assertions remain valid.
        assert gate.owner is None
        assert not gate._is_owned()
    finally:
        release.set()
        thread.join(timeout=5)

    assert other_results["inside_owner"] is not None
    assert other_results["inside_owned"] is True
    assert other_results["after_owner"] is None
    assert gate.owner is None


def test_racing_timer_cancellation_is_a_safe_noop_and_cleans_session(
    app, tables, monkeypatch
):
    import threading
    from euchre_server.extensions import db

    connect, tasks, mp = tables
    host, guest = connect(), connect()
    created = cmd(host, "create", name="Host")
    code = created["code"]
    guest_token = join(guest, code, 1, "Guest")
    tasks.clear()

    guest.disconnect(namespace=mp.NS)
    assert len(tasks) == 1
    disconnect_job = tasks.pop(0)

    removed_in_thread = []
    real_remove = db.session.remove

    def spy_remove():
        removed_in_thread.append(threading.get_ident())
        return real_remove()

    monkeypatch.setattr(db.session, "remove", spy_remove)

    # Simulate a racing timer callback that already entered _callback before
    # cancellation took effect and is waiting to acquire _lock.
    entered = threading.Event()
    finished = threading.Event()

    def racing_timer():
        entered.set()
        disconnect_job._callback(disconnect_job)
        finished.set()

    with mp._lock:
        thread = threading.Thread(target=racing_timer)
        thread.start()
        assert entered.wait(timeout=5)
        # Reconnect cancels the timer while the racing thread is waiting on _lock.
        guest_reconnected = connect()
        assert cmd(guest_reconnected, "watch", code=code, token=guest_token)["ok"]
        assert disconnect_job.cancelled is True

    assert finished.wait(timeout=5)
    thread.join(timeout=5)
    # Guest seat was preserved and the background thread cleaned up db.session.
    assert mp.get_table(code)["seats"][1]["token"] == guest_token
    assert thread.ident in removed_in_thread


def test_real_timer_fires_bot_turn_and_removes_thread_session(app, monkeypatch):
    import threading
    from euchre_server import euchre_multiplayer as mp
    from euchre_server.extensions import db
    from tests.conftest import CSRF

    removed_threads = []
    real_remove = db.session.remove

    def spy_remove():
        removed_threads.append(threading.get_ident())
        return real_remove()

    monkeypatch.setattr(db.session, "remove", spy_remove)
    real_start = mp._start_timer

    def fast_start(job):
        job.delay = 0.01
        return real_start(job)

    monkeypatch.setattr(mp, "_start_timer", fast_start)

    socketio = app.extensions["socketio"]
    host = socketio.test_client(
        app, namespace=mp.NS, flask_test_client=app.test_client(), auth={"csrf": CSRF}
    )
    try:
        created = cmd(host, "create", name="Host")
        code = created["code"]
        assert cmd(host, "start", difficulty="easy")["ok"]
        with app.app_context():
            with mp._lock:
                table = mp.get_table(code)
                table["game"].update(phase="bidding1", turn=1, passes=0)
                mp.save(table)
                mp.cancel_table_job(code)
            before_state = mp.job_state(mp.get_table(code))
        assert cmd(host, "watch", code=code, token=created["token"])["ok"]

        deadline = mp.time.monotonic() + 5.0
        while mp.time.monotonic() < deadline:
            with app.app_context(), mp._lock:
                if mp.job_state(mp.get_table(code)) != before_state:
                    break
            mp.time.sleep(0.01)
        with app.app_context():
            assert mp.job_state(mp.get_table(code)) != before_state
        assert any(tid != threading.get_ident() for tid in removed_threads)
    finally:
        with app.app_context():
            mp.cancel_all_timers()
        if host.is_connected(mp.NS):
            host.disconnect(namespace=mp.NS)


def test_bot_job_reschedules_atomically_and_skips_ghost_timer_when_cancelled(
    tables, monkeypatch
):
    connect, tasks, mp = tables
    host = connect()
    created = cmd(host, "create", name="Host")
    code = created["code"]
    assert cmd(host, "start", difficulty="easy")["ok"]
    table = mp.get_table(code)
    table["game"].update(phase="bidding1", turn=1, passes=0)
    mp.save(table)
    mp.cancel_table_job(code)
    tasks.clear()

    assert cmd(host, "watch", code=code, token=created["token"])["ok"]
    assert len(tasks) == 1
    first_job = tasks.pop(0)

    # Case 1: state changed to another bot turn before first_job ran -> atomic reschedule.
    table["game"].update(turn=2, passes=1)
    mp.save(table)
    first_job()
    assert len(tasks) == 1
    second_job = tasks.pop(0)
    assert mp._jobs.get(code) is second_job

    # Case 2: table closes and cancels second_job while bot_action is running outside _lock ->
    # second_job must not apply a move or schedule any ghost timer.
    real_bot_action = mp.bot_action

    def cancel_mid_thought(observation):
        action = real_bot_action(observation)
        with mp._lock:
            current = mp.get_table(code)
            current["status"] = "closed"
            mp.save(current)
            mp.cancel_table_job(code)
        return action

    monkeypatch.setattr(mp, "bot_action", cancel_mid_thought)
    second_job()
    assert second_job.cancelled is True
    assert code not in mp._jobs
    assert tasks == []
    assert mp.get_table(code)["status"] == "closed"


def test_spectator_presence_broadcasts_profiles_guests_dedupe_and_preserves_invariants(
    app, tables, accounts
):
    from tests.account_fixtures import add_profile

    connect, tasks, mp = tables
    add_profile(app, 101, "HostUser", icon="crown")
    add_profile(app, 102, "bobby", icon="dragon")
    add_profile(app, 103, "Alice", icon="cat")
    add_profile(app, 104, "WatcherTwo", icon="owl")

    sign_in(accounts, "HostUser")
    host = connect(accounts)
    created = cmd(host, "create")
    code = created["code"]
    # Waiting lobby always reports empty spectators.
    assert state(host)["lobby"]["spectators"] == {"users": [], "guestCount": 0}

    assert cmd(host, "start", difficulty="easy")["ok"]
    table = mp.get_table(code)
    assert state(host)["lobby"]["spectators"] == {"users": [], "guestCount": 0}
    before = copy.deepcopy(table)
    rev_before = table["revision"]
    tasks.clear()

    # Signed-in spectator Alice joins -> live broadcast with profile icon & per-viewer `you`, no userId leak.
    alice_http = app.test_client()
    sign_in(alice_http, "Alice")
    alice = connect(alice_http)
    assert cmd(alice, "watch", code=code)["ok"]

    host_view = state(host)
    alice_view = state(alice)
    assert "userId" not in json.dumps(host_view)
    assert "userId" not in json.dumps(alice_view)
    assert host_view["lobby"]["spectators"] == {
        "users": [{"name": "Alice", "icon": "cat", "you": False}],
        "guestCount": 0,
    }
    assert alice_view["lobby"]["spectators"] == {
        "users": [{"name": "Alice", "icon": "cat", "you": True}],
        "guestCount": 0,
    }
    assert table == before
    assert table["revision"] == rev_before
    assert not tasks

    # Multi-tab dedupe for signed-in spectator Alice.
    alice_tab2 = connect(alice_http)
    assert cmd(alice_tab2, "watch", code=code)["ok"]
    assert state(host)["lobby"]["spectators"] == {
        "users": [{"name": "Alice", "icon": "cat", "you": False}],
        "guestCount": 0,
    }

    # Second signed-in spectator Bobby joins -> `you` first, then case-insensitive name sort.
    bobby_http = app.test_client()
    sign_in(bobby_http, "bobby")
    bobby = connect(bobby_http)
    assert cmd(bobby, "watch", code=code)["ok"]
    assert state(host)["lobby"]["spectators"] == {
        "users": [
            {"name": "Alice", "icon": "cat", "you": False},
            {"name": "bobby", "icon": "dragon", "you": False},
        ],
        "guestCount": 0,
    }
    assert state(bobby)["lobby"]["spectators"] == {
        "users": [
            {"name": "bobby", "icon": "dragon", "you": True},
            {"name": "Alice", "icon": "cat", "you": False},
        ],
        "guestCount": 0,
    }

    # Guest spectators: two tabs sharing one guest cookie dedupe to 1, plus a second distinct guest -> 2.
    guest1_http = app.test_client()
    guest1_http.set_cookie("euchre_server_game_guest", "a" * 32)
    guest1_a = connect(guest1_http)
    guest1_b = connect(guest1_http)
    guest2 = connect()
    assert cmd(guest1_a, "watch", code=code)["ok"]
    assert cmd(guest1_b, "watch", code=code)["ok"]
    assert cmd(guest2, "watch", code=code)["ok"]
    assert state(host)["lobby"]["spectators"]["guestCount"] == 2
    assert table == before
    assert table["revision"] == rev_before

    # Profile icon/name refresh on signed-in command updates spectator display.
    from euchre_server.account_contracts import AccountIdentity

    app.extensions["accounts"].profiles[102] = AccountIdentity(
        102, "BobUpdated", "star", True
    )
    assert cmd(bobby, "watch", code=code)["ok"]
    assert state(host)["lobby"]["spectators"]["users"] == [
        {"name": "Alice", "icon": "cat", "you": False},
        {"name": "BobUpdated", "icon": "star", "you": False},
    ]

    # Seated signed-in player watching on another socket never appears as a spectator.
    host_tab2 = connect(accounts)
    assert cmd(host_tab2, "watch", code=code)["ok"]
    assert [u["name"] for u in state(host_tab2)["lobby"]["spectators"]["users"]] == [
        "Alice",
        "BobUpdated",
    ]

    # Guest unwatch broadcasts decremented count immediately.
    assert cmd(guest2, "unwatch", code=code)["ok"]
    assert state(host)["lobby"]["spectators"]["guestCount"] == 1

    # Spectator disconnect broadcasts removal immediately without scheduling lobby timers.
    tasks.clear()
    bobby.disconnect(namespace=mp.NS)
    assert not tasks
    assert state(host)["lobby"]["spectators"] == {
        "users": [{"name": "Alice", "icon": "cat", "you": False}],
        "guestCount": 1,
    }

    # Switching a spectator to a second live table broadcasts updates to both tables.
    host2 = connect()
    code2 = cmd(host2, "create", name="Host Two")["code"]
    assert cmd(host2, "start", difficulty="easy")["ok"]
    assert state(host2)["lobby"]["spectators"] == {"users": [], "guestCount": 0}

    assert cmd(alice, "watch", code=code2)["ok"]
    assert cmd(alice_tab2, "watch", code=code2)["ok"]
    assert state(host)["lobby"]["spectators"] == {"users": [], "guestCount": 1}
    assert state(host2)["lobby"]["spectators"] == {
        "users": [{"name": "Alice", "icon": "cat", "you": False}],
        "guestCount": 0,
    }

    # Creating a new lobby while spectating broadcasts removal from the spectated table.
    assert cmd(guest1_a, "create", name="New Host")["ok"]
    assert cmd(guest1_b, "create", name="New Host 2")["ok"]
    assert state(host)["lobby"]["spectators"] == {"users": [], "guestCount": 0}

    # Deleting a signed-in spectator's account broadcasts their removal from the spectated table.
    watcher_http = app.test_client()
    sign_in(watcher_http, "WatcherTwo")
    watcher = connect(watcher_http)
    assert cmd(watcher, "watch", code=code2)["ok"]
    assert len(state(host2)["lobby"]["spectators"]["users"]) == 2
    assert post(watcher_http, "delete").status_code == 200
    assert state(host2)["lobby"]["spectators"] == {
        "users": [{"name": "Alice", "icon": "cat", "you": False}],
        "guestCount": 0,
    }
    assert table == before
    assert table["revision"] == rev_before


def test_wsgi_polling_handshake_issues_guest_cookie_and_deduplicates_multi_tab_spectators(
    tables, app
):
    connect, _, mp = tables
    sio = app.extensions["socketio"].server
    eio = sio.eio
    host = connect()
    code = cmd(host, "create", name="Host")["code"]
    assert cmd(host, "start", difficulty="easy")["ok"]
    host.get_received(mp.NS)

    def open_polling(http_client):
        resp = http_client.get("/socket.io/?EIO=4&transport=polling")
        assert resp.status_code == 200
        payload = resp.get_data(as_text=True)
        assert payload.startswith("0"), payload
        return resp, json.loads(payload[1:])["sid"]

    def post_eio(http_client, eio_sid, packet):
        resp = http_client.post(
            f"/socket.io/?EIO=4&transport=polling&sid={eio_sid}", data=packet
        )
        assert resp.status_code == 200
        return resp

    browser1 = app.test_client()
    browser2 = app.test_client()
    open_sessions = []
    try:
        # Tab 1 opens a real WSGI polling handshake without any pre-set cookie.
        resp1, sid1 = open_polling(browser1)
        open_sessions.append((browser1, sid1))
        cookies1 = resp1.headers.getlist("Set-Cookie")
        assert len(cookies1) == 1
        assert cookies1[0].startswith("euchre_server_game_guest=")
        assert "HttpOnly" in cookies1[0]
        assert "SameSite=Lax" in cookies1[0]
        assert "Path=/" in cookies1[0]
        key1 = cookies1[0].split("=", 1)[1].split(";", 1)[0]
        assert len(key1) == 32

        post_eio(browser1, sid1, "40/euchre,")
        sio_sid1 = sio.manager.sid_from_eio_sid(sid1, mp.NS)
        assert sio_sid1 is not None
        assert mp._clients[sio_sid1]["principal"] == f"guest:{key1}"
        post_eio(
            browser1,
            sid1,
            f'42/euchre,0["command",{{"type":"watch","code":"{code}"}}]',
        )
        assert state(host)["lobby"]["spectators"] == {
            "users": [],
            "guestCount": 1,
        }

        # Tab 2 in the same browser shares the cookie jar and receives no duplicate Set-Cookie.
        resp2, sid2 = open_polling(browser1)
        open_sessions.append((browser1, sid2))
        assert resp2.headers.getlist("Set-Cookie") == []
        post_eio(browser1, sid2, "40/euchre,")
        sio_sid2 = sio.manager.sid_from_eio_sid(sid2, mp.NS)
        assert sio_sid2 is not None
        assert mp._clients[sio_sid2]["principal"] == f"guest:{key1}"
        post_eio(
            browser1,
            sid2,
            f'42/euchre,0["command",{{"type":"watch","code":"{code}"}}]',
        )
        assert state(host)["lobby"]["spectators"] == {
            "users": [],
            "guestCount": 1,
        }

        # A second browser receives a distinct guest cookie and increments guestCount to 2.
        resp3, sid3 = open_polling(browser2)
        open_sessions.append((browser2, sid3))
        cookies3 = resp3.headers.getlist("Set-Cookie")
        assert len(cookies3) == 1
        key2 = cookies3[0].split("=", 1)[1].split(";", 1)[0]
        assert len(key2) == 32 and key2 != key1
        post_eio(browser2, sid3, "40/euchre,")
        post_eio(
            browser2,
            sid3,
            f'42/euchre,0["command",{{"type":"watch","code":"{code}"}}]',
        )
        assert state(host)["lobby"]["spectators"] == {
            "users": [],
            "guestCount": 2,
        }

        # Rejected 503 handshakes must not emit Set-Cookie.
        previous_cap = app.config["MAX_SOCKET_CONNECTIONS"]
        app.config["MAX_SOCKET_CONNECTIONS"] = 0
        try:
            rejected = app.test_client().get("/socket.io/?EIO=4&transport=polling")
            assert rejected.status_code == 503
            assert rejected.headers.getlist("Set-Cookie") == []
        finally:
            app.config["MAX_SOCKET_CONNECTIONS"] = previous_cap
    finally:
        for http_client, eio_sid in open_sessions:
            if eio_sid in eio.sockets:
                http_client.post(
                    f"/socket.io/?EIO=4&transport=polling&sid={eio_sid}", data="1"
                )
        assert len(eio.sockets) == 0


@pytest.mark.parametrize("target_status", ["playing", "finished"])
def test_leaving_playing_or_finished_table_detaches_socket_and_never_broadcasts_as_spectator(
    tables, app, accounts, existing_user, target_status
):
    from tests.account_fixtures import add_profile

    connect, _, mp = tables
    add_profile(app, 101, "Bob", icon="dog")
    add_profile(app, 102, "Carol", icon="cat")
    sign_in(accounts)
    bob_http = app.test_client()
    sign_in(bob_http, "Bob")
    carol_http = app.test_client()
    sign_in(carol_http, "Carol")

    alice = connect(accounts)
    bob = connect(bob_http)
    bob_tab2 = connect(bob_http)
    carol = connect(carol_http)

    code = cmd(alice, "create")["code"]
    join(bob, code, 1)
    join(carol, code, 2)
    assert cmd(alice, "start", difficulty="easy")["ok"]
    assert cmd(bob_tab2, "watch", code=code)["ok"]

    table = mp.get_table(code)
    if target_status == "finished":
        table["game"].update(
            phase="game_over",
            scores=[10, 4],
            finishedAt=datetime.now(timezone.utc).isoformat(),
        )
        mp.record_results(table)
        mp.save(table)

    alice.get_received(mp.NS)
    carol.get_received(mp.NS)
    bob.get_received(mp.NS)
    bob_tab2.get_received(mp.NS)

    assert cmd(bob, "leave")["ok"]

    alice_state = state(alice)
    carol_state = state(carol)
    assert alice_state["lobby"]["spectators"] == {"users": [], "guestCount": 0}
    assert carol_state["lobby"]["spectators"] == {"users": [], "guestCount": 0}
    assert bob.get_received(mp.NS) == []
    assert bob_tab2.get_received(mp.NS) == []

    # Departed sockets stay detached and receive no subsequent table broadcasts.
    for client in mp._clients.values():
        if client.get("userId") == 101:
            assert client.get("code") is None
            assert client.get("token") is None

    if target_status == "playing":
        table["game"].update(turn=0, phase="bidding1", passes=0)
        assert cmd(alice, "action", action={"type": "pass"}, revision=table["revision"])[
            "ok"
        ]
        assert state(carol)["lobby"]["spectators"] == {"users": [], "guestCount": 0}
        assert bob.get_received(mp.NS) == []
        assert bob_tab2.get_received(mp.NS) == []

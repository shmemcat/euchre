"""Bot leaderboards contain only real account-owned Euchre results."""

from datetime import datetime

import pytest

from tests.account_fixtures import accounts, existing_user, post, sign_in

NOW = datetime(2026, 10, 21, 12)


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    import euchre_server.euchre_routes as routes

    monkeypatch.setattr(routes, "utcnow", lambda: NOW)


def result(game_id="game-1", **changes):
    return dict(
        id=game_id,
        difficulty="easy",
        won=True,
        conceded=False,
        scores=[10, 5],
        finishedAt="2026-10-21T11:00:00.000Z",
        **changes,
    )


def board(client, category="easy"):
    return client.get(
        "/account/euchre/leaderboard", query_string={"category": category}
    )


def test_guests_cannot_submit_results(accounts, existing_user):
    response = post(accounts, "euchre/results", {"results": [result()]})
    assert response.status_code == 401
    assert board(accounts).json == {"monthly": [], "all_time": []}
    from euchre_server.models import EuchreGameResult

    assert EuchreGameResult.query.count() == 0


def test_upload_requires_csrf_and_preserves_hearts_stats(accounts, existing_user):
    from euchre_server.models import EuchreGameResult

    sign_in(accounts)
    assert (
        accounts.post(
            "/account/euchre/results", json={"results": [result()]}
        ).status_code
        == 403
    )
    saved = post(accounts, "euchre/results", {"results": [result()]})
    assert saved.status_code == 200
    assert saved.json["saved_ids"] == ["game-1"]
    assert EuchreGameResult.query.one().user_id == 42
    assert board(accounts).json["all_time"] == [
        dict(rank=1, username="existing_hearts", profile_icon="user", games_won=1)
    ]
    assert board(accounts).headers["Cache-Control"] == "no-store"


def test_retries_do_not_double_count_or_rewrite_results(accounts, existing_user):
    from euchre_server.models import EuchreGameResult

    sign_in(accounts)
    data = {"results": [result()]}
    assert post(accounts, "euchre/results", data).status_code == 200
    assert post(accounts, "euchre/results", data).status_code == 200
    edited = result()
    edited["scores"] = [11, 5]
    assert (
        post(
            accounts, "euchre/results", {"results": [result("new-game"), edited]}
        ).status_code
        == 409
    )
    assert EuchreGameResult.query.count() == 1
    assert board(accounts).json["all_time"][0]["games_won"] == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"difficulty": "multiplayer"},
        {"difficulty": []},
        {"scores": [9, 8]},
        {"scores": [10, 10]},
        {"scores": [14, 5]},
        {"scores": [True, 5]},
        {"won": False},
        {"conceded": True},
        {"finishedAt": "not-a-date"},
        {"finishedAt": "2026-10-22T12:00:00Z"},
        {"finishedAt": "2026-10-21T11:00:00"},
    ],
)
def test_invalid_or_incomplete_games_are_rejected(accounts, existing_user, changes):
    from euchre_server.models import EuchreGameResult

    sign_in(accounts)
    game = result()
    game.update(changes)
    assert (
        post(
            accounts, "euchre/results", {"results": [result("valid-first"), game]}
        ).status_code
        == 400
    )
    assert EuchreGameResult.query.count() == 0


def test_monthly_and_all_time_rank_actual_wins_by_category(accounts, existing_user):
    from euchre_server import app
    from tests.conftest import add_profile
    from euchre_server.extensions import db

    sign_in(accounts)
    games = [
        result("easy-current"),
        result("easy-old"),
        result("hard-win"),
        result("loss"),
        result("conceded"),
    ]
    games[1]["finishedAt"] = "2026-09-30T23:59:59Z"
    games[2]["difficulty"] = "hardest"
    games[3].update(won=False, scores=[5, 10])
    games[4].update(won=False, conceded=True, scores=[3, 4])
    assert post(accounts, "euchre/results", {"results": games}).status_code == 200
    assert board(accounts).json["monthly"][0]["games_won"] == 1
    assert board(accounts).json["all_time"][0]["games_won"] == 2
    assert board(accounts, "hardest").json["all_time"][0]["games_won"] == 1
    assert board(accounts, "hard").json["all_time"] == []
    add_profile(app, 43, "another_player", "cat")
    sign_in(accounts, "another_player")
    assert (
        post(
            accounts,
            "euchre/results",
            {"user_id": 42, "results": [result("other-1"), result("other-2")]},
        ).status_code
        == 200
    )
    ranked = board(accounts).json["monthly"]
    assert [(row["username"], row["games_won"]) for row in ranked] == [
        ("another_player", 2),
        ("existing_hearts", 1),
    ]
    assert ranked[0]["profile_icon"] == "cat"
    assert set(ranked[0]) == {"username", "rank", "profile_icon", "games_won"}


def test_public_boards_are_top_ten_with_deterministic_ties(accounts):
    from euchre_server.models import EuchreGameResult
    from euchre_server import app
    from tests.conftest import add_profile
    from euchre_server.extensions import db

    for index in reversed(range(12)):
        user = add_profile(app, 100 + index, f"player_{index:02}")
        db.session.add(
            EuchreGameResult(
                user_id=user.id,
                game_id=f"g{index}",
                difficulty="easy",
                won=True,
                conceded=False,
                score=10,
                opponent_score=5,
                completed_at=NOW,
            )
        )
    db.session.commit()
    rows = board(accounts).json["all_time"]
    assert len(rows) == 10
    assert [row["username"] for row in rows] == [
        f"player_{index:02}" for index in range(10)
    ]
    assert [row["rank"] for row in rows] == list(range(1, 11))


def test_account_deletion_removes_its_euchre_rankings(accounts, existing_user):
    from tests.account_fixtures import EXISTING_USER_PASSWORD
    from euchre_server.models import EuchreGameResult

    sign_in(accounts)
    post(accounts, "euchre/results", {"results": [result()]})
    assert (
        post(accounts, "delete", {"password": EXISTING_USER_PASSWORD}).status_code
        == 200
    )
    assert EuchreGameResult.query.count() == 0
    assert board(accounts).json["all_time"] == []


def test_multiplayer_remains_empty_and_unknown_categories_fail(accounts):
    assert board(accounts, "multiplayer").json == {"monthly": [], "all_time": []}
    assert board(accounts, "unknown").status_code == 400


def test_win_leaderboards_exclude_unverified_accounts(accounts, existing_user):
    from euchre_server import app
    from euchre_server.extensions import db
    from euchre_server.models import EuchreGameResult
    from tests.conftest import add_profile

    unverified = add_profile(app, 44, "unverified_player", "cat", verified=False)
    for category in ("easy", "multiplayer"):
        db.session.add(
            EuchreGameResult(
                user_id=existing_user.id,
                game_id=f"verified-{category}",
                difficulty=category,
                won=True,
                conceded=False,
                score=10,
                opponent_score=4,
                completed_at=NOW,
            )
        )
        db.session.add(
            EuchreGameResult(
                user_id=unverified.id,
                game_id=f"unverified-{category}-1",
                difficulty=category,
                won=True,
                conceded=False,
                score=10,
                opponent_score=2,
                completed_at=NOW,
            )
        )
        db.session.add(
            EuchreGameResult(
                user_id=unverified.id,
                game_id=f"unverified-{category}-2",
                difficulty=category,
                won=True,
                conceded=False,
                score=10,
                opponent_score=3,
                completed_at=NOW,
            )
        )
    db.session.commit()

    for category in ("easy", "multiplayer"):
        data = board(accounts, category).json
        for period in ("monthly", "all_time"):
            assert data[period] == [
                dict(
                    rank=1,
                    username="existing_hearts",
                    profile_icon="user",
                    games_won=1,
                )
            ]

    achievements = board(accounts, "achievements").json
    assert achievements["monthly"] == []
    assert [row["username"] for row in achievements["all_time"]] == ["existing_hearts"]

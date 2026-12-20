"""Pass-out rules, saved games and normal dealer rotation."""

import random

import pytest

from euchre_server.euchre_engine import (
    apply_action,
    bot_action,
    effective,
    legal_actions,
    medium_action,
    new_game,
    sample_game,
    simulated_value,
)


def pass_out(game):
    for _ in range(8):
        game = apply_action(game, dict(type="pass"))
    return game


@pytest.mark.parametrize("round_number", [1, 2])
@pytest.mark.parametrize("alone", [False, True])
def test_call_resets_pass_out_count_and_played_hand_rotates_dealer(round_number, alone):
    game = pass_out(new_game(rng=random.Random(3)))
    game = apply_action(game, dict(type="advance"))
    dealer = game["dealer"]
    assert game["consecutivePassOuts"] == 1
    if round_number == 2:
        for _ in range(4):
            game = apply_action(game, dict(type="pass"))
    action = next(
        a for a in legal_actions(game) if a["type"] == "call" and a["alone"] == alone
    )
    game = apply_action(game, action)
    assert game["consecutivePassOuts"] == 0
    while game["phase"] != "round_complete":
        game = apply_action(game, legal_actions(game)[0])
    game = apply_action(game, dict(type="advance"))
    assert game["dealer"] == (dealer + 1) % 4
    scores, results = game["scores"], game["results"]
    game = pass_out(game)
    assert game["message"] == "No calls — Re-deal"
    assert game["scores"] == scores and game["results"] == results
    game = apply_action(game, dict(type="advance"))
    assert game["dealer"] == (dealer + 1) % 4


def test_legacy_game_without_counter_gets_same_dealer_redeal():
    game = new_game()
    del game["consecutivePassOuts"]
    dealer = game["dealer"]
    game = pass_out(game)
    assert game["message"] == "No calls — Re-deal"
    game = apply_action(game, dict(type="advance"))
    assert game["dealer"] == dealer
    assert game["consecutivePassOuts"] == 1


def test_easy_bot_uses_medium_policy_seventy_percent_in_play_and_discard():
    class FixedRng:
        def __init__(self, value):
            self.value = value

        def random(self):
            return self.value

        def choice(self, seq):
            return seq[-1]

    game = new_game("easy", rng=random.Random(1))
    game.update(
        phase="playing",
        turn=2,
        trump="s",
        maker=0,
        alone=False,
        sittingOut=None,
        hands=[
            ["As", "Ks", "Qs", "10s"],
            ["9h", "10h", "Jh", "Qh"],
            ["Js", "9s", "Ah", "Kd"],
            ["Ac", "Kc", "Qc", "10c"],
        ],
        trick=[dict(seat=0, card="Jc"), dict(seat=1, card="As")],
        completedTricks=[],
    )
    assert bot_action(game, rng=FixedRng(0.1)) == dict(type="play", card="9s")
    assert bot_action(game, rng=FixedRng(0.95)) in legal_actions(game)


def test_medium_and_hardest_bots_respect_m10_bidding_and_play_improvements():
    # Partner-dealer bonus (+0.25) must not trigger alone on a 4.85 raw hand.
    game = new_game("medium", rng=random.Random(1))
    game.update(
        phase="bidding1",
        dealer=2,
        turn=0,
        upCard="9s",
        scores=[0, 0],
        hands=[
            ["Js", "Jc", "As", "9h", "9d"],
            ["10h", "Jh", "Qh", "Kh", "Ah"],
            ["Ks", "Qs", "10s", "Ac", "Kc"],
            ["10d", "Jd", "Qd", "Kd", "Ad"],
        ],
    )
    assert medium_action(game) == dict(type="call", suit="s", alone=False)

    # Match-score awareness: neither Medium nor Hardest goes alone at 9 points.
    game.update(
        difficulty="hardest",
        phase="bidding2",
        dealer=3,
        turn=0,
        upCard="9c",
        scores=[9, 9],
        hands=[
            ["Js", "Jc", "As", "Ks", "Ah"],
            ["9h", "10h", "Jh", "Qh", "Kh"],
            ["Qs", "10s", "9s", "Ac", "Kc"],
            ["9d", "10d", "Jd", "Qd", "Kd"],
        ],
    )
    assert medium_action(game) == dict(type="call", suit="s", alone=False)
    assert bot_action(game, rng=random.Random(7)) == dict(
        type="call", suit="s", alone=False
    )

    # Opponent-dealer Right Bower penalty outweighs a Nine upcard.
    game.update(
        difficulty="medium",
        phase="bidding1",
        dealer=1,
        turn=0,
        scores=[0, 0],
        hands=[
            ["As", "Ks", "10s", "Kh", "9h"],
            ["9c", "10c", "Jc", "Qc", "Kc"],
            ["9d", "10d", "Jd", "Qd", "Kd"],
            ["Ah", "Qh", "Jh", "10h", "Ac"],
        ],
        upCard="9s",
    )
    assert medium_action(game)["type"] == "call"
    game["upCard"] = "Js"
    assert medium_action(game) == dict(type="pass")

    # 3rd-seat covers partner's weak lead (Qh) with Ah when 4th seat still acts.
    game.update(
        phase="playing",
        turn=2,
        trump="s",
        maker=0,
        alone=False,
        sittingOut=None,
        hands=[
            ["As", "Ks", "Qs", "10s"],
            ["10h", "Jh", "Kh", "9c"],
            ["Ah", "10d", "9d", "Kd"],
            ["Ac", "Kc", "Qc", "10c"],
        ],
        trick=[dict(seat=0, card="Qh"), dict(seat=1, card="9h")],
        completedTricks=[],
    )
    assert medium_action(game) == dict(type="play", card="Ah")

    # Avoid weak trump leads and leading trump when opponents are void of trump.
    game.update(
        turn=0,
        hands=[
            ["10s", "9s", "Ah", "Kc"],
            ["9h", "10h", "Jh", "Qh"],
            ["Ac", "Qc", "10c", "9c"],
            ["9d", "10d", "Jd", "Qd"],
        ],
        trick=[],
        completedTricks=[],
    )
    assert medium_action(game) == dict(type="play", card="Ah")
    game["hands"][0] = ["Js", "As", "Ah", "Kc"]
    game["completedTricks"] = [
        dict(
            winner=0,
            plays=[
                dict(seat=0, card="Ks"),
                dict(seat=1, card="9h"),
                dict(seat=2, card="9s"),
                dict(seat=3, card="9d"),
            ],
        )
    ]
    assert medium_action(game) == dict(type="play", card="Ah")


def test_sample_game_backtracking_respects_exposed_voids_and_upcard_dealer():
    game = new_game("hard", rng=random.Random(4))
    game.update(
        phase="playing",
        dealer=1,
        turn=0,
        upCard="As",
        trump="s",
        maker=1,
        alone=False,
        sittingOut=None,
        hands=[
            ["Js", "9c", "10d"],
            ["As", "Kh", "Qd"],
            ["Jc", "Ac", "Kd"],
            ["Ks", "Qh", "Jd"],
        ],
        kitty=["9s", "10s", "Qs", "9h"],
        trick=[],
        completedTricks=[
            dict(
                winner=0,
                plays=[
                    dict(seat=0, card="Ah"),
                    dict(seat=1, card="10c"),
                    dict(seat=2, card="10h"),
                    dict(seat=3, card="Kc"),
                ],
            ),
            dict(
                winner=0,
                plays=[
                    dict(seat=0, card="Ad"),
                    dict(seat=1, card="Qc"),
                    dict(seat=2, card="9d"),
                    dict(seat=3, card="Jh"),
                ],
            ),
        ],
    )
    sampled = sample_game(game, random.Random(9))
    assert sampled is not None
    assert sampled["hands"][0] == game["hands"][0]
    # Seat 1 showed void in hearts; seat 3 showed void in hearts and diamonds.
    assert all(effective(c, "s") != "h" for c in sampled["hands"][1])
    assert all(effective(c, "s") not in {"h", "d"} for c in sampled["hands"][3])
    # Picked-up upcard cannot be placed in a non-dealer hand.
    assert "As" not in sampled["hands"][2] and "As" not in sampled["hands"][3]


def test_simulated_value_passes_out_on_fourth_bidding2_pass():
    game = new_game("hard", rng=random.Random(1))
    game.update(
        phase="bidding2",
        dealer=3,
        turn=3,
        passes=3,
        upCard="9c",
        trump=None,
        maker=None,
        alone=False,
        sittingOut=None,
        scores=[0, 0],
        hands=[
            ["Js", "Jc", "As", "Ks", "Qs"],
            ["Jh", "Jd", "Ah", "Kh", "Qh"],
            ["10s", "9s", "Ac", "Kc", "Qc"],
            ["10h", "9h", "10d", "9d", "10c"],
        ],
    )
    assert simulated_value(game, dict(type="pass"), 1, random.Random(2)) == 0.0

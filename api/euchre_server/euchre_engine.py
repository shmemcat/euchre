"""Authoritative partnership Euchre. Wire fields match the browser engine."""

import copy
import random
import uuid
from datetime import datetime, timezone

SUITS = "cdsh"
RANKS = ["9", "10", "J", "Q", "K", "A"]
DECK = [rank + suit for suit in SUITS for rank in RANKS]
NAMES = dict(c="clubs", d="diamonds", s="spades", h="hearts")


def effective(card, trump):
    return (
        trump
        if trump and card == "J" + dict(c="s", s="c", d="h", h="d")[trump]
        else card[-1]
    )


def strength(card, trump):
    if trump and effective(card, trump) == trump:
        return (
            (30 if card[-1] == trump else 29)
            if card[0] == "J"
            else 20 + RANKS.index(card[:-1])
        )
    return RANKS.index(card[:-1])


def legal_cards(hand, trick, trump):
    matching = [
        c
        for c in hand
        if trick and effective(c, trump) == effective(trick[0]["card"], trump)
    ]
    return matching or list(hand)


def winner(plays, trump):
    led = effective(plays[0]["card"], trump)
    return max(
        plays,
        key=lambda p: strength(p["card"], trump)
        + (10 if effective(p["card"], trump) == led else 0),
    )["seat"]


def next_active(seat, sitting_out):
    seat = (seat + 1) % 4
    return (seat + 1) % 4 if seat == sitting_out else seat


def deal(game, rng):
    deck = list(DECK)
    rng.shuffle(deck)
    hands = [[], [], [], []]
    offset = 0
    for count in (2, 3):
        for step in range(1, 5):
            seat = (game["dealer"] + step) % 4
            hands[seat].extend(deck[offset : offset + count])
            offset += count
    game.update(
        phase="bidding1",
        turn=(game["dealer"] + 1) % 4,
        hands=hands,
        kitty=deck[20:],
        upCard=deck[20],
        trump=None,
        maker=None,
        alone=False,
        sittingOut=None,
        passes=0,
        trick=[],
        completedTricks=[],
        tricks=[0, 0],
        message="Choose trump, or pass.",
    )
    return game


def new_game(difficulty="easy", rng=None):
    rng = rng or random.SystemRandom()
    return deal(
        dict(
            version=1,
            id=uuid.uuid4().hex,
            difficulty=difficulty,
            playerName="You",
            handNumber=1,
            consecutivePassOuts=0,
            dealer=rng.randrange(4),
            scores=[0, 0],
            results=[],
            target=10,
            finishedAt=None,
            startedAt=datetime.now(timezone.utc).isoformat(),
            conceded=False,
        ),
        rng,
    )


def legal_actions(g):
    phase = g["phase"]
    if phase in ("bidding1", "bidding2"):
        suits = (
            [g["upCard"][-1]]
            if phase == "bidding1"
            else [s for s in SUITS if s != g["upCard"][-1]]
        )
        return [dict(type="pass")] + [
            dict(type="call", suit=s, alone=a) for s in suits for a in (False, True)
        ]
    if phase in ("discard", "playing"):
        cards = g["hands"][g["turn"]]
        if phase == "playing":
            cards = legal_cards(cards, g["trick"], g["trump"])
        return [
            dict(type="discard" if phase == "discard" else "play", card=c)
            for c in cards
        ]
    return (
        [dict(type="advance")] if phase in ("trick_complete", "round_complete") else []
    )


def apply_action(original, action, rng=None):
    if not isinstance(action, dict) or action not in legal_actions(original):
        raise ValueError("That action is not legal right now.")
    g = copy.deepcopy(original)
    rng = rng or random.SystemRandom()
    seat = g["turn"]
    kind = action["type"]
    if kind == "pass":
        g["passes"] += 1
        g["message"] = f"Seat {seat + 1} passes."
        if g["passes"] == 4:
            if g["phase"] == "bidding1":
                g.update(
                    phase="bidding2",
                    passes=0,
                    turn=(g["dealer"] + 1) % 4,
                    message="Everyone passed. Choose another trump suit, or pass.",
                )
            else:
                g.update(
                    phase="round_complete",
                    passes=0,
                    message=(
                        "No calls — Pass"
                        if g.get("consecutivePassOuts", 0) == 1
                        else "No calls — Re-deal"
                    ),
                )
        else:
            g["turn"] = (seat + 1) % 4
    elif kind == "call":
        g.update(
            consecutivePassOuts=0,
            trump=action["suit"],
            maker=seat,
            alone=action["alone"],
            sittingOut=(seat + 2) % 4 if action["alone"] else None,
        )
        if g["phase"] == "bidding1":
            g["hands"][g["dealer"]].append(g["upCard"])
            g["kitty"].remove(g["upCard"])
            g.update(
                phase="discard", turn=g["dealer"], message="The dealer is discarding."
            )
        else:
            begin_play(g)
    elif kind == "discard":
        g["hands"][seat].remove(action["card"])
        g["kitty"].append(action["card"])
        begin_play(g)
    elif kind == "play":
        g["hands"][seat].remove(action["card"])
        g["trick"].append(dict(seat=seat, card=action["card"]))
        if len(g["trick"]) == (3 if g["alone"] else 4):
            won = winner(g["trick"], g["trump"])
            g["tricks"][won % 2] += 1
            g["completedTricks"].append(
                dict(plays=copy.deepcopy(g["trick"]), winner=won)
            )
            g.update(
                turn=won,
                phase="trick_complete",
                message=f"Seat {won + 1} takes the trick.",
            )
        else:
            g["turn"] = next_active(seat, g["sittingOut"])
    elif kind == "advance":
        if g["phase"] == "round_complete":
            redeal = g["maker"] is None and g.get("consecutivePassOuts", 0) == 0
            g.update(
                dealer=g["dealer"] if redeal else (g["dealer"] + 1) % 4,
                handNumber=g["handNumber"] + 1,
                consecutivePassOuts=1 if redeal else 0,
            )
            return deal(g, rng)
        if len(g["completedTricks"]) == 5:
            maker = g["maker"] % 2
            tricks = g["tricks"][maker]
            side = 1 - maker if tricks < 3 else maker
            points = [0, 0]
            points[side] = (
                2 if tricks < 3 else (4 if g["alone"] else 2) if tricks == 5 else 1
            )
            g["scores"] = [g["scores"][i] + points[i] for i in range(2)]
            g["results"].append(
                dict(
                    hand=g["handNumber"],
                    maker=g["maker"],
                    trump=g["trump"],
                    alone=g["alone"],
                    tricks=list(g["tricks"]),
                    points=points,
                    scores=list(g["scores"]),
                    upCard=g["upCard"],
                    completedTricks=copy.deepcopy(g["completedTricks"]),
                )
            )
            g["phase"] = "game_over" if max(g["scores"]) >= 10 else "round_complete"
            if g["phase"] == "game_over":
                g["finishedAt"] = datetime.now(timezone.utc).isoformat()
            g["message"] = (
                "Euchred!"
                if tricks < 3
                else (
                    "A lone-hand sweep!"
                    if tricks == 5 and g["alone"]
                    else (
                        "Marched! All five tricks!" if tricks == 5 else "Hand complete."
                    )
                )
            )
        else:
            g.update(phase="playing", trick=[])
    return g


def begin_play(g):
    g.update(
        phase="playing",
        turn=next_active(g["dealer"], g["sittingOut"]),
        message=f"{NAMES[g['trump']].capitalize()} trump{' · Going alone' if g['alone'] else ''}.",
    )


def discard_choice(hand, trump):
    def value(c):
        suit = effective(c, trump)
        count = sum(effective(x, trump) == suit for x in hand)
        return (
            40 + strength(c, trump)
            if suit == trump
            else 20 if c[0] == "A" else strength(c, trump)
        ) - (4 if count == 1 and suit != trump else 0)

    return min(hand, key=value)


def hand_value(hand, trump):
    trumps = [c for c in hand if effective(c, trump) == trump]
    value = sum(
        1.55 if strength(c, trump) >= 29 else 1.1 if c[0] == "A" else 0.55
        for c in trumps
    )
    value += sum(0.85 for c in hand if effective(c, trump) != trump and c[0] == "A")
    if len(trumps) >= 3:
        value += (len(trumps) - 2) * 0.4
    if len(trumps) >= 2:
        value += sum(
            0.25
            for s in SUITS
            if s != trump and not any(effective(c, trump) == s for c in hand)
        )
    return value


def _opponent_upcard_penalty(up_card):
    rank = up_card[:-1]
    if rank == "J":
        return 0.8
    if rank == "A":
        return 0.55
    if rank in ("K", "Q"):
        return 0.35
    return 0.2


def inferred_voids(g):
    voids = [set() for _ in range(4)]
    trump = g["trump"]
    if not trump:
        return voids
    for trick in [t["plays"] for t in g["completedTricks"]] + [g["trick"]]:
        if trick:
            led = effective(trick[0]["card"], trump)
            for p in trick[1:]:
                if effective(p["card"], trump) != led:
                    voids[p["seat"]].add(led)
    return voids


def _clone_rollout_game(g):
    """Fast shallow clone for rollouts without copy.deepcopy overhead."""
    return {
        "version": g["version"],
        "id": g["id"],
        "difficulty": g["difficulty"],
        "playerName": g["playerName"],
        "phase": g["phase"],
        "dealer": g["dealer"],
        "turn": g["turn"],
        "hands": [list(h) for h in g["hands"]],
        "kitty": list(g["kitty"]),
        "upCard": g["upCard"],
        "trump": g["trump"],
        "maker": g["maker"],
        "alone": g["alone"],
        "sittingOut": g["sittingOut"],
        "passes": g["passes"],
        "trick": [dict(p) for p in g["trick"]],
        "completedTricks": [
            dict(t, plays=[dict(p) for p in t["plays"]])
            for t in g["completedTricks"]
        ],
        "tricks": list(g["tricks"]),
        "scores": list(g["scores"]),
        "handNumber": g["handNumber"],
        "consecutivePassOuts": g.get("consecutivePassOuts", 0),
        "results": [],
        "message": g["message"],
        "conceded": g["conceded"],
        "startedAt": g["startedAt"],
        "finishedAt": g["finishedAt"],
    }


def _apply_rollout_action(g, action, rng):
    """In-place rule transition for cloned rollout states."""
    kind, seat = action["type"], g["turn"]
    if kind == "pass":
        g["passes"] += 1
        if g["passes"] == 4:
            if g["phase"] == "bidding1":
                g["phase"] = "bidding2"
                g["passes"] = 0
                g["turn"] = (g["dealer"] + 1) % 4
            else:
                g["phase"] = "round_complete"
                g["passes"] = 0
                g["handNumber"] += 1
        else:
            g["turn"] = (seat + 1) % 4
    elif kind == "call":
        g["trump"] = action["suit"]
        g["maker"] = seat
        g["alone"] = bool(action["alone"])
        g["sittingOut"] = (seat + 2) % 4 if action["alone"] else None
        if g["phase"] == "bidding1":
            g["hands"][g["dealer"]].append(g["upCard"])
            if g["upCard"] in g["kitty"]:
                g["kitty"].remove(g["upCard"])
            g["phase"] = "discard"
            g["turn"] = g["dealer"]
        else:
            g["phase"] = "playing"
            g["turn"] = next_active(g["dealer"], g["sittingOut"])
    elif kind == "discard":
        g["hands"][seat].remove(action["card"])
        g["kitty"].append(action["card"])
        g["phase"] = "playing"
        g["turn"] = next_active(g["dealer"], g["sittingOut"])
    elif kind == "play":
        g["hands"][seat].remove(action["card"])
        g["trick"].append(dict(seat=seat, card=action["card"]))
        if len(g["trick"]) == (3 if g["alone"] else 4):
            won = winner(g["trick"], g["trump"])
            g["tricks"][won % 2] += 1
            g["completedTricks"].append(dict(plays=list(g["trick"]), winner=won))
            g["turn"] = won
            g["phase"] = "trick_complete"
        else:
            g["turn"] = next_active(seat, g["sittingOut"])
    elif kind == "advance":
        if len(g["completedTricks"]) == 5:
            maker = g["maker"] % 2
            tricks = g["tricks"][maker]
            side = 1 - maker if tricks < 3 else maker
            points = 2 if tricks < 3 else (4 if g["alone"] else 2) if tricks == 5 else 1
            g["scores"][side] += points
            g["phase"] = "game_over" if max(g["scores"]) >= 10 else "round_complete"
        else:
            g["phase"] = "playing"
            g["trick"] = []
    return g


def medium_action(g, voids=None):
    """Same hand valuation, discard and cooperative policy as browser Medium."""
    actions = legal_actions(g)
    seat, trump = g["turn"], g["trump"]
    hand = g["hands"][seat]
    if g["phase"].startswith("bidding"):
        choices = [a for a in actions if a["type"] == "call" and not a["alone"]]

        def evaluated(a):
            s = a["suit"]
            cards = list(hand)
            if g["phase"] == "bidding1" and seat == g["dealer"]:
                cards.append(g["upCard"])
                cards.remove(discard_choice(cards, s))
            raw = hand_value(cards, s)
            value = raw
            if g["phase"] == "bidding1":
                if g["dealer"] == (seat + 2) % 4:
                    value += 0.25
                elif g["dealer"] % 2 != seat % 2:
                    value -= _opponent_upcard_penalty(g["upCard"])
            return value, raw

        scored = [(evaluated(a), a) for a in choices]
        (value, raw), best = max(scored, key=lambda item: item[0][0])
        my_score = g["scores"][seat % 2]
        return (
            dict(best, alone=my_score < 9 and raw >= 5.0)
            if value >= 2.65
            else dict(type="pass")
        )
    if g["phase"] == "discard":
        return dict(type="discard", card=discard_choice(hand, trump))
    if g["phase"] == "playing":
        low = lambda a: strength(a["card"], trump)
        if g["trick"]:
            current = winner(g["trick"], trump)
            if current % 2 == seat % 2:
                trick_size = 3 if g["sittingOut"] is not None else 4
                if len(g["trick"]) == trick_size - 1:
                    return min(actions, key=low)
                winning_card = next(
                    p["card"] for p in g["trick"] if p["seat"] == current
                )
                partner_strong = (
                    strength(winning_card, trump) >= 26
                    if effective(winning_card, trump) == trump
                    else winning_card[:-1] == "A"
                )
                if partner_strong:
                    return min(actions, key=low)
                winners = [
                    a
                    for a in actions
                    if winner(g["trick"] + [dict(seat=seat, card=a["card"])], trump)
                    == seat
                ]
                if not winners:
                    return min(actions, key=low)
                led = effective(g["trick"][0]["card"], trump)
                in_suit = [a for a in winners if effective(a["card"], trump) == led]
                if in_suit:
                    return max(in_suit, key=low)
                if (
                    effective(winning_card, trump) != trump
                    and winning_card[:-1] != "K"
                ):
                    cheap_trumps = [
                        a
                        for a in winners
                        if effective(a["card"], trump) == trump
                        and strength(a["card"], trump) < 29
                    ]
                    if cheap_trumps:
                        return min(cheap_trumps, key=low)
                return min(actions, key=low)
            winning = [
                a
                for a in actions
                if winner(g["trick"] + [dict(seat=seat, card=a["card"])], trump) == seat
            ]
            return min(winning if winning else actions, key=low)
        aces = [
            a
            for a in actions
            if a["card"][:-1] == "A" and effective(a["card"], trump) != trump
        ]
        trumps = [a for a in actions if effective(a["card"], trump) == trump]
        plain = [a for a in actions if effective(a["card"], trump) != trump]
        known_voids = inferred_voids(g) if voids is None else voids
        opponents_void_trump = all(
            trump in known_voids[s]
            for s in range(4)
            if s % 2 != seat % 2 and s != g["sittingOut"]
        )
        if seat % 2 == g["maker"] % 2 and len(trumps) >= 2 and not opponents_void_trump:
            top_trump = max(trumps, key=low)
            top_strength = strength(top_trump["card"], trump)
            if top_strength >= 26 or (len(trumps) >= 3 and top_strength >= 25):
                return top_trump
        return (
            aces[0]
            if aces
            else min(
                plain if g["sittingOut"] is not None and plain else actions, key=low
            )
        )
    return actions[0]


def sample_game(g, rng):
    """Sample from own hand and public history, respecting exposed voids via backtracking."""
    seat = g["turn"]
    own = g["hands"][seat]
    plays = [p for t in g["completedTricks"] for p in t["plays"]] + g["trick"]
    played = {p["card"] for p in plays}
    picked_up = g["maker"] is not None and g["trump"] == g["upCard"][-1]
    dead = set() if picked_up else {g["upCard"]}
    if picked_up and seat == g["dealer"] and g["phase"] != "discard":
        dead.add(g["kitty"][-1])  # A dealer remembers only their own discard.
    unknown = [c for c in DECK if c not in own and c not in played and c not in dead]
    rng.shuffle(unknown)
    voids = inferred_voids(g)
    hands = [[], [], [], []]
    hands[seat] = list(own)
    capacity = [0 if s == seat else len(g["hands"][s]) for s in range(4)]
    kitty_need = len(unknown) - sum(capacity)
    if kitty_need < 0:
        return None
    capacity.append(kitty_need)
    trump = g["trump"]
    dealer = g["dealer"]
    up_card = g["upCard"]
    up_must_be_dealer = picked_up and g["phase"] == "discard"

    def allowed(card, slot):
        if slot == 4:
            return not (up_must_be_dealer and card == up_card)
        if slot == seat:
            return False
        if trump and effective(card, trump) in voids[slot]:
            return False
        if picked_up and card == up_card and slot != dealer:
            return False
        return True

    # Most-constrained-variable ordering keeps backtracking fast even with tight voids.
    unknown.sort(
        key=lambda c: sum(1 for slot in range(5) if capacity[slot] > 0 and allowed(c, slot))
    )
    kitty_extra = []
    attempts = 0

    def assign(index):
        nonlocal attempts
        if index == len(unknown):
            return True
        attempts += 1
        if attempts > 4000:
            return False
        card = unknown[index]
        weighted = [
            slot
            for slot, count in enumerate(capacity)
            if count > 0 and allowed(card, slot)
            for _ in range(count)
        ]
        rng.shuffle(weighted)
        seen_slots = set()
        for slot in weighted:
            if slot in seen_slots:
                continue
            seen_slots.add(slot)
            capacity[slot] -= 1
            if slot < 4:
                hands[slot].append(card)
            else:
                kitty_extra.append(card)
            if assign(index + 1):
                return True
            if slot < 4:
                hands[slot].pop()
            else:
                kitty_extra.pop()
            capacity[slot] += 1
        return False

    if not assign(0):
        return None
    sampled = _clone_rollout_game(g)
    sampled["hands"] = hands
    sampled["kitty"] = kitty_extra + list(dead)
    return sampled


def simulated_value(g, action, side, rng):
    my_before = g["scores"][side]
    opp_before = g["scores"][1 - side]
    hand_number = g["handNumber"]
    state = _clone_rollout_game(g)
    _apply_rollout_action(state, action, rng)
    for _ in range(40):
        if state["handNumber"] != hand_number:
            return 0.0  # Eight passes: a fresh, unobserved deal.
        if state["phase"] in ("round_complete", "game_over"):
            my_after = min(10, state["scores"][side])
            opp_after = min(10, state["scores"][1 - side])
            delta = (my_after - my_before) - (opp_after - opp_before)
            if my_after >= 10:
                delta += 6.0
            elif opp_after >= 10:
                delta -= 6.0
            return float(delta)
        _apply_rollout_action(state, medium_action(state), rng)
    return 0.0


def bot_action(g, rng=None, cooperate=None):
    """Hard levels compare moves across 32/128/384 hypothetical deals."""
    rng = rng or random.SystemRandom()
    actions = legal_actions(g)
    basic = medium_action(g)
    if g["difficulty"] == "easy":
        if g["phase"].startswith("bidding"):
            if basic["type"] == "call":
                return dict(basic, alone=False)
            calls = [a for a in actions if a["type"] == "call" and not a["alone"]]
            return rng.choice(calls) if rng.random() < 0.12 else dict(type="pass")
        return basic if rng.random() < 0.7 else rng.choice(actions)
    if g["difficulty"] == "medium" or len(actions) == 1:
        return basic
    side = g["turn"] % 2
    candidates = (
        [a for a in actions if not (a["type"] == "call" and a["alone"])]
        if g["phase"].startswith("bidding") and g["scores"][side] >= 9
        else actions
    )
    totals = [0.0] * len(candidates)
    samples = 0
    for i in range(dict(hard=32, harder=128, hardest=384)[g["difficulty"]]):
        sampled = sample_game(g, rng)
        if sampled:
            for index, action in enumerate(candidates):
                totals[index] += simulated_value(sampled, action, side, rng)
            samples += 1
        if cooperate and i % 4 == 0:
            cooperate()
    if not samples:
        return basic
    best = max(range(len(candidates)), key=lambda i: totals[i])
    baseline = candidates.index(basic) if basic in candidates else -1
    margin = dict(hard=0.4, harder=0.12, hardest=0.04)[g["difficulty"]]
    return (
        candidates[best]
        if baseline < 0 or (totals[best] - totals[baseline]) / samples > margin
        else basic
    )

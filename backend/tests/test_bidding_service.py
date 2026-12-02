"""Bidding in the shared match service: the deal wait, timers and automatic actions, trump calls, exits and
forfeits, saving and restoring, what players and spectators receive, and complete bot matches. Bidding is
opened only inside these tests; normal users still cannot play it."""
import asyncio
import copy
import dataclasses
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement as base  # noqa: E402,F401  (imports the app with test settings)
import game_service as game_service_module  # noqa: E402
import game_types  # noqa: E402
from fake_mongo import Database  # noqa: E402
from game_service import DEAL_CONFIRM_LIMIT, GameService, Hub, deadline_timestamp  # noqa: E402
from game_types import BIDDING  # noqa: E402
from game_types.bidding import bots as bidding_bots  # noqa: E402
from game_types.bidding.engine import new_deck, right_of  # noqa: E402

ENV = base.ENV
T0 = base.T0
SIX = [f"u{i}" for i in range(6)]


@pytest.fixture(autouse=True)
def open_bidding_for_these_tests(monkeypatch):
    monkeypatch.setenv("BIDDING_ENABLED", "true")
    monkeypatch.setitem(game_types.GAMES, BIDDING,
                        dataclasses.replace(game_types.GAMES[BIDDING], open_to_players=True))


def run(coro):
    return asyncio.run(coro)


def user(uid):
    return {"env": ENV, "user_id": uid, "username": uid, "display_name": uid, "coins": 1000, "medals": 50,
            "stats": {"games_played": 0, "wins": 0, "losses": 0},
            "progression": {"metrics_initialized": True, "current_win_streak": 0, "best_win_streak": 0}}


def make_service(db, now, **kwargs):
    service = GameService(db, Hub(), clock=lambda: now[0], schedule_turn_timers=False, env=ENV, **kwargs)
    service.kick_bots = lambda gid: None
    service._schedule_next = lambda gid: None
    return service


async def new_match(now, bots=(), target=30, public=False, turn_duration=30):
    seats = [f"bot_{i}" if i in bots else uid for i, uid in enumerate(SIX)]
    db = Database({"users": [user(u) for u in SIX if not u.startswith("bot")],
                   "rooms": [{"env": ENV, "code": "BID001", "status": "playing", "game_id": None}]})
    service = make_service(db, now)
    room = {"code": "BID001", "game_type": BIDDING, "seats": seats, "target": target, "dealer_seat": 0,
            "turn_duration": turn_duration, "is_public": public,
            "bots": {f"bot_{i}": {"username": f"Bot {i}"} for i in bots}}
    game = await service.create(room)
    db.rooms.docs[0]["game_id"] = game["id"]
    return db, service, game


async def confirm_all(service, game):
    for seat, uid in enumerate(SIX):
        if not any(p["seat"] == seat and p.get("is_bot") for p in game["players"]):
            await service.confirm_deal(uid, {"game_id": game["id"], "round": game["state"]["round_no"]})


def uid_at(game, seat):
    return game["players"][seat]["user_id"]


async def act(service, game, seat, action, **data):
    return await service.handle(uid_at(game, seat), {"game_id": game["id"], "action": action, **data})


async def expire(service, game, now):
    """Run the clock past the current deadline and let the timer act."""
    now[0] = deadline_timestamp(service._timer_deadline_value(game)) + 0.01
    return await service._timeout_turn(game["id"], service._timer_token(game))


def seconds_left(game, now):
    return round(deadline_timestamp(game["turn_deadline"]) - now[0], 3)


# ---------------- starting a match ----------------
def test_a_bidding_match_deals_six_hands_and_waits_for_the_deal_before_the_first_bid():
    async def case():
        now = [T0]
        db, service, game = await new_match(now)
        assert game["game_type"] == BIDDING and [p["team"] for p in game["players"]] == [0, 1, 0, 1, 0, 1]
        state = game["state"]
        assert state["phase"] == "bidding" and [len(h) for h in state["hands"]] == [8] * 6
        assert game["turn_phase"] == "dealing" and game["turn_deadline"] is None
        assert deadline_timestamp(game["deal_deadline"]) == T0 + DEAL_CONFIRM_LIMIT
        assert db.games.docs[0]["turn_phase"] == "dealing"  # stored like that
        first = right_of(state["dealer"])
        reply = await act(service, game, first, "bid", bid=6)
        assert reply == {"type": "error", "message": "Cards are still being dealt"} and state["bids"] == []
        await confirm_all(service, game)
        assert game["turn_phase"] == "normal" and service._turn_seat(game) == first
        assert seconds_left(game, now) == 15  # a bidding turn: 15 seconds, whatever the card timer is

    run(case())


def test_without_every_confirmation_the_first_bid_starts_after_12_seconds_at_most():
    async def case():
        now = [T0]
        _, service, game = await new_match(now)
        await service.confirm_deal("u0", {"game_id": game["id"], "round": 1})
        assert await expire(service, game, now) == "turn_started"
        assert now[0] - T0 < DEAL_CONFIRM_LIMIT + 0.1 and seconds_left(game, now) == 15

    run(case())


def test_public_tables_play_to_30_with_15_second_card_turns():
    async def case():
        now = [T0]
        _, _, game = await new_match(now, public=True, target=54)
        assert (game["state"]["target"], game["turn_duration"]) == (30, 15)

    run(case())


# ---------------- timers and automatic actions ----------------
def test_an_expired_bidding_turn_is_a_skip_without_extra_time():
    async def case():
        now = [T0]
        _, service, game = await new_match(now)
        await confirm_all(service, game)
        first = service._turn_seat(game)
        assert await expire(service, game, now) == "auto_decision"  # no grace for bidding
        assert game["state"]["bids"] == [{"seat": first, "bid": None}]
        assert service._turn_seat(game) == right_of(first) and seconds_left(game, now) == 15

    run(case())


def test_when_everybody_lets_time_run_out_the_dealer_plays_the_automatic_5():
    async def case():
        now = [T0]
        _, service, game = await new_match(now)
        await confirm_all(service, game)
        for _ in range(6):
            await expire(service, game, now)
        s = game["state"]
        assert (s["phase"], s["bidder"], s["contract"]) == ("playing", s["dealer"], 5)
        assert s["turn"] == right_of(s["dealer"]) and seconds_left(game, now) == 30  # the card timer

    run(case())


def test_an_expired_card_turn_gets_5_extra_seconds_then_a_random_allowed_card_is_played():
    async def case():
        now = [T0]
        _, service, game = await new_match(now)
        await confirm_all(service, game)
        for _ in range(6):
            await expire(service, game, now)
        seat = game["state"]["turn"]
        hand = list(game["state"]["hands"][seat])
        assert await expire(service, game, now) == "grace"
        assert game["turn_phase"] == "grace"
        assert await expire(service, game, now) == "auto_play"
        assert game["state"]["trick"][0][0] == seat and game["state"]["trick"][0][1] in hand

    run(case())


def scenario(game):
    """Bidder: seat 2 (team A), contract 6; seat 3 has led clubs and seat 4 is void in clubs."""
    s = game["state"]
    s.update(phase="playing", bids=[{"seat": 2, "bid": 6}], bid_turn=None, high_bid=6, high_bidder=2, bidder=2,
             contract=6, turn=4, trick=[[3, "5C"]])
    s["hands"] = [["AC", "KD"], ["KC"], ["QC", "AS", "KS", "3H"], [], ["9S", "9D"], ["4C"]]


def test_calling_trump_gives_the_bidder_15_seconds_then_the_caller_a_new_card_timer():
    async def case():
        now = [T0]
        _, service, game = await new_match(now)
        await confirm_all(service, game)
        scenario(game)
        service._assign_turn_deadline(game)
        assert (await act(service, game, 2, "call_trump"))["type"] == "error"  # not the bidder's turn (nor right)
        assert await act(service, game, 4, "call_trump") is None
        assert game["state"]["phase"] == "trump_choice" and service._turn_seat(game) == 2
        assert seconds_left(game, now) == 15
        assert await act(service, game, 4, "play", card="9S") == {"type": "error",
                                                                 "message": "You cannot play a card now"}
        assert await expire(service, game, now) == "auto_decision"  # no grace; the longest suit
        assert game["state"]["trump"] == "S"  # seat 2: two spades beat one club, one heart
        assert service._turn_seat(game) == 4 and seconds_left(game, now) == 30
        assert game["turn_phase"] == "normal"
        reply = await act(service, game, 4, "play", card="9D")
        assert reply == {"type": "error", "message": "You called trump, so you must play a trump"}
        assert await act(service, game, 4, "play", card="9S") is None

    run(case())


def test_the_bidder_chooses_trump_and_a_trump_call_is_never_made_automatically():
    async def case():
        now = [T0]
        _, service, game = await new_match(now)
        await confirm_all(service, game)
        scenario(game)
        service._assign_turn_deadline(game)
        await expire(service, game, now)  # grace
        await expire(service, game, now)  # a random allowed card, not a call
        assert game["state"]["phase"] == "playing" and game["state"]["trump"] is None
        assert game["state"]["trick"][-1][0] == 4

    run(case())


# ---------------- exits ----------------
def test_an_exit_makes_the_players_team_forfeit_and_is_settled_without_dehla_pakad_statistics():
    async def case():
        now = [T0]
        db, service, game = await new_match(now)
        await confirm_all(service, game)
        await act(service, game, 3, "exit")
        stored = db.games.docs[0]
        assert stored["status"] == "finished" and stored["state"]["winner_team"] == 0
        assert stored["state"]["forfeited_by"] == 3 and stored["state"]["scores"] == [0, 0]
        plan = stored["settlement"]
        assert (plan["game_type"], plan["outcome"], plan["profiles"], plan["forfeit"], plan["status"]) == (
            BIDDING, "winner", True, True, "complete")
        assert [row["game_type"] for row in db.matches.docs] == [BIDDING]
        for doc in db.users.docs:
            # Dehla Pakad's totals never change; no coins at a free table; the unfinished round changes no
            # medals. The forfeit is a win (150 XP) for each winner and a loss (0 XP) for the other team.
            assert doc["stats"] == user(doc["user_id"])["stats"] and doc["coins"] == 1000 and doc["medals"] == 50
            won = SIX.index(doc["user_id"]) % 2 == 0
            bidding = doc["game_stats"]["bidding"]
            assert doc["progression"]["xp"] == (150 if won else 0)
            assert (bidding["stats"]["wins"], bidding["stats"]["losses"]) == ((1, 0) if won else (0, 1))
        assert game["id"] not in service.games and db.rooms.docs[0]["status"] == "finished"

    run(case())


def test_a_disconnected_player_is_played_for_and_can_continue_after_reconnecting():
    async def case():
        now = [T0]
        _, service, game = await new_match(now)
        await confirm_all(service, game)
        first = service._turn_seat(game)
        # Nobody is connected: the timers still run the match (a skip, then the next player's turn).
        await expire(service, game, now)
        assert game["status"] == "active" and service._turn_seat(game) == right_of(first)
        view = service.view_for(game, uid_at(game, first))  # what a reconnecting player receives
        assert view["state"]["bids"] == [{"seat": first, "bid": None}] and len(view["state"]["hand"]) == 8
        assert await act(service, game, right_of(first), "bid", bid=7) is None

    run(case())


# ---------------- saving and restoring ----------------
def test_a_bidding_match_is_restored_after_a_restart_and_continues():
    async def case():
        now = [T0]
        db, service, game = await new_match(now)
        await confirm_all(service, game)
        first = service._turn_seat(game)
        await act(service, game, first, "bid", bid=6)
        restarted = make_service(Database(db.snapshot()), now)
        await restarted.load_active()
        again = restarted.games[game["id"]]
        assert again["state"] == game["state"] and again["turn_deadline"] == game["turn_deadline"]
        nxt = right_of(first)
        assert await act(restarted, again, nxt, "bid", bid=7) is None
        assert again["state"]["high_bid"] == 7

    run(case())


# ---------------- what players and spectators receive ----------------
def cards_in(payload):
    text = json.dumps(payload)
    return {c for c in new_deck() if f'"{c}"' in text}


def test_players_and_spectators_never_receive_another_players_cards():
    async def case():
        now = [T0]
        _, service, game = await new_match(now)
        hands = game["state"]["hands"]
        for seat, uid in enumerate(SIX):
            assert cards_in(service.view_for(game, uid)) == set(hands[seat])
        assert cards_in(service.view_for(game, "stranger")) == set()
        assert cards_in(service.spectator_view(game)) == set()

    run(case())


# ---------------- bots ----------------
def test_bots_decide_from_their_own_seat_view_only(monkeypatch):
    seen = []
    for name in ("choose_bid", "choose_trump", "should_call_trump", "choose_card"):
        original = getattr(bidding_bots, name)

        def spy(view, _original=original):
            seen.append(copy.deepcopy(view))
            return _original(view)
        monkeypatch.setattr(bidding_bots, name, spy)

    async def case():
        now = [T0]
        _, service, game = await new_match(now, bots=range(6))
        rules = service._rules(game)
        for _ in range(60):
            turn = service._bot_turn(game)
            if not turn or game["state"]["phase"] not in ("bidding", "trump_choice", "playing"):
                break
            action, seat = turn
            data = rules.bot_action(game, action, seat)
            rules.bot_apply(game, seat, action, data)
        assert seen
        for view in seen:
            assert "hands" not in view and cards_in({"hand": view["hand"]}) <= cards_in(view)
            own = set(view["hand"])
            others = {c for s, h in enumerate(game["state"]["hands"]) if s != view["my_seat"] for c in h}
            assert not (cards_in({k: v for k, v in view.items() if k not in ("trick", "last_trick")}) - own) & others

    run(case())


def test_bots_never_act_for_a_human_seat():
    async def case():
        now = [T0]
        _, service, game = await new_match(now, bots=(1, 3, 5))
        game["turn_phase"] = "normal"
        s = game["state"]
        for seat in range(6):
            s["bid_turn"] = seat
            assert (service._bot_turn(game) is not None) == (seat in (1, 3, 5))

    run(case())


def test_six_bots_play_complete_bidding_matches(monkeypatch):
    monkeypatch.setattr(game_service_module, "NEXT_ROUND_DELAY", 0)

    async def nap(_):
        await asyncio.sleep(0)

    async def case(seed):
        now = [T0]
        db = Database({"users": [], "rooms": [{"env": ENV, "code": "BID001", "status": "playing", "game_id": None}]})
        service = GameService(db, Hub(), clock=lambda: now[0], sleep=nap, schedule_turn_timers=False, env=ENV)
        room = {"code": "BID001", "game_type": BIDDING, "seats": [f"bot_{i}" for i in range(6)], "target": 30,
                "dealer_seat": 0, "turn_duration": 30, "bots": {f"bot_{i}": {"username": f"Bot {i}"} for i in range(6)}}
        game = await service.create(room)
        db.rooms.docs[0]["game_id"] = game["id"]
        service.kick_bots(game["id"])
        for _ in range(200000):
            await asyncio.sleep(0)
            if db.games.docs[0]["status"] != "active":
                break
        task = service.bot_tasks.get(game["id"])
        if task:
            await task  # the last bot action also settles the match: let it finish
        stored = db.games.docs[0]
        assert stored["status"] == "finished", stored["state"]["phase"]
        s = stored["state"]
        assert max(s["scores"]) >= 30 and s["winner_team"] in (0, 1) and s["rounds"]
        for r in s["rounds"]:
            assert r["points"] in ((r["bid"], 2 * r["bid"]) if r["bid"] < 8 else (8, 16))
        assert stored["settlement"]["status"] == "complete" and stored["has_bots"]
        await service.drain_background_tasks()
        return len(s["rounds"])

    assert all(run(case(seed)) >= 1 for seed in range(3))

"""The first turn after trump starts only once every human player has seen the deal, or at the saved
12-second safety limit, and always with its full configured duration."""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from game_service import (  # noqa: E402
    DEAL_CONFIRM_LIMIT, TURN_DURATIONS, TURN_GRACE_SECONDS, GameService, Hub, deadline_timestamp, utc_iso,
)
from test_gameplay_service import confirm_deal, new_game, run, uid_for  # noqa: E402

T0 = 1_800_000_000.0


async def choose_trump(service, game, suit="S"):
    seat = game["state"]["trump_selector"]
    return await service.handle(uid_for(seat), {"game_id": game["id"], "action": "select_trump", "suit": suit})


async def dealing_game(*, duration=30, bots=()):
    """A match that has just had trump confirmed at T0 (dealer 0, so seat 1 leads)."""
    now = [T0]
    service, game, db, sockets = await new_game(now=now)
    game["turn_duration"] = duration
    for seat in bots:
        game["players"][seat]["is_bot"] = True
    service.kick_bots = lambda gid: None  # bot tests drive _run_bots themselves
    assert await choose_trump(service, game) is None
    return service, game, db, sockets, now


def slow_database(service):
    """Yield control on every save and log entry, as real MongoDB calls do, to open every race window."""
    persist, log = service._persist_turn_timing, service._log

    async def slow_persist(game):
        for _ in range(3):
            await asyncio.sleep(0)
        await persist(game)

    async def slow_log(*args):
        for _ in range(3):
            await asyncio.sleep(0)
        await log(*args)

    service._persist_turn_timing, service._log = slow_persist, slow_log


def count_clock_starts(service):
    starts, original = [], service._start_turn_clock

    def counted(game, key):
        starts.append(key)
        original(game, key)

    service._start_turn_clock = counted
    return starts


def starts_logged(db):
    return [e["data"] for e in db.game_events.docs if e["type"] == "first_turn_started"]


def assert_waiting(game, deal_deadline=T0 + DEAL_CONFIRM_LIMIT):
    assert game["turn_phase"] == "dealing" and game["turn_deadline"] is None
    assert game["turn_grace_deadline"] is None
    assert deadline_timestamp(game["deal_deadline"]) == deal_deadline


def assert_started(game, at, duration=30):
    assert game["turn_phase"] == "normal" and game["deal_deadline"] is None
    assert deadline_timestamp(game["turn_deadline"]) == at + duration


class ManualSleeper:
    def __init__(self):
        self.waits = []

    async def __call__(self, seconds):
        future = asyncio.get_running_loop().create_future()
        self.waits.append((seconds, future))
        await future


async def settle():
    for _ in range(30):
        await asyncio.sleep(0)


# ---------- full first turn ----------

def test_the_safety_limit_is_twelve_seconds():
    assert DEAL_CONFIRM_LIMIT == 12


@pytest.mark.parametrize("duration", TURN_DURATIONS)
def test_the_last_confirmation_starts_the_first_turn_with_its_full_duration(duration):
    async def case():
        service, game, db, sockets, now = await dealing_game(duration=duration)
        for seat in range(4):
            message = sockets[uid_for(seat)].states()[-1]
            assert message["turn_phase"] == "dealing" and message["turn_deadline"] is None
            assert len(message["state"]["hand"]) == 13
        now[0] += 4.25
        await confirm_deal(service, game, [2, 0, 3])
        assert_waiting(game)
        now[0] += 1.5
        await confirm_deal(service, game, [1])
        assert_started(game, T0 + 5.75, duration)
        saved = await db.games.find_one({"id": game["id"]})
        assert_started(saved, T0 + 5.75, duration)
        for seat in range(4):  # everyone is told, with the same deadline
            message = sockets[uid_for(seat)].states()[-1]
            assert message["turn_phase"] == "normal" and message["turn_deadline"] == game["turn_deadline"]
            assert message["turn_duration"] == duration and message["turn_seat"] == 1
        assert [(s["reason"], s["confirmed_seats"]) for s in starts_logged(db)] == [("confirmed", [0, 1, 2, 3])]

    run(case())


@pytest.mark.parametrize("late", [0, 0.8, 600])
@pytest.mark.parametrize("duration", TURN_DURATIONS)
def test_the_fallback_also_gives_the_full_duration_even_when_it_is_processed_late(duration, late):
    async def case():
        service, game, db, sockets, now = await dealing_game(duration=duration)
        await confirm_deal(service, game, [0, 1])
        now[0] = T0 + DEAL_CONFIRM_LIMIT - 0.001
        assert await service._timeout_turn(game["id"], service._timer_token(game)) is None
        assert_waiting(game)
        now[0] = T0 + DEAL_CONFIRM_LIMIT + late
        assert await service._timeout_turn(game["id"], service._timer_token(game)) == "turn_started"
        assert_started(game, now[0], duration)
        assert_started(await db.games.find_one({"id": game["id"]}), now[0], duration)
        assert game["state"]["trick"] == []  # no card was played for anybody
        assert sockets["u3"].states()[-1]["turn_deadline"] == game["turn_deadline"]
        assert [(s["reason"], s["confirmed_seats"]) for s in starts_logged(db)] == [("time_limit", [0, 1])]

    run(case())


def test_later_turns_and_grace_are_unchanged():
    async def case():
        service, game, _, _, now = await dealing_game(duration=20)
        await confirm_deal(service, game)
        for _ in range(5):  # into the second trick
            now[0] += 2
            seat = game["state"]["turn"]
            card = service.view_for(game, uid_for(seat))["state"]["legal"][0]
            assert await service.handle(uid_for(seat), {"game_id": game["id"], "action": "play", "card": card}) is None
            assert_started(game, now[0], 20)  # the next turn's timer starts at once
        now[0] += 20
        assert await service._timeout_turn(game["id"], service._timer_token(game)) == "grace"
        assert deadline_timestamp(game["turn_grace_deadline"]) == now[0] + TURN_GRACE_SECONDS

    run(case())


# ---------- the saved deadline ----------

@pytest.mark.parametrize("chosen_by", ["player", "bot", "timeout"])
def test_the_limit_counts_from_the_moment_trump_is_confirmed_and_reconnects_meanwhile_start_nothing(chosen_by):
    """Saving and logging take time after trump is applied, and a reconnect can land in exactly that gap."""
    async def case():
        now = [T0]
        service, game, db, _ = await new_game(now=now)
        gid, log = game["id"], service._log
        service.kick_bots = lambda _: None
        during = []

        async def slow_log(*args):
            if game["state"]["trump"]:
                now[0] += 3
                await service.get(gid)  # a page refresh or reconnect, which does not take the match lock
                during.append((game["turn_phase"], game["turn_deadline"]))
            await log(*args)

        async def no_wait(_):
            await asyncio.sleep(0)

        service._log, service.sleep = slow_log, no_wait
        confirmed_at = T0
        if chosen_by == "player":
            assert await choose_trump(service, game) is None
        elif chosen_by == "bot":
            game["players"][1]["is_bot"] = True
            await service._run_bots(gid)
        else:
            confirmed_at = now[0] = T0 + game["turn_duration"] + TURN_GRACE_SECONDS
            # First the grace period starts, then (already over) the default suit is chosen.
            async with service.locks[gid]:
                assert await service._advance_turn_timer_locked(game) == "auto_decision"
        assert during == [("dealing", None)]
        assert game["state"]["phase"] == "playing" and now[0] == confirmed_at + 3
        assert_waiting(game, confirmed_at + DEAL_CONFIRM_LIMIT)
        assert_waiting(await db.games.find_one({"id": gid}), confirmed_at + DEAL_CONFIRM_LIMIT)

    run(case())


def test_reconnects_and_restarts_never_reset_extend_or_skip_the_limit():
    async def case():
        service, game, db, _, now = await dealing_game(duration=45)
        gid = game["id"]
        await confirm_deal(service, game, [0, 1, 2])
        for step in (1, 3, 2):
            now[0] += step
            assert await service.get(gid) is game  # sync_game and page loads
            view = service.view_for(game, "u3")
            assert view["turn_phase"] == "dealing" and view["turn_deadline"] is None
            assert_waiting(game)
        socket = object()
        service.hub.add("u3", socket)
        service.hub.remove("u3", socket)  # a connection drop does not end the wait either
        assert_waiting(game)

        restored = GameService(db, Hub(), clock=lambda: now[0], schedule_turn_timers=False)
        await restored.load_active()
        again = restored.games[gid]
        assert again is not game
        assert_waiting(again)
        assert_waiting(await db.games.find_one({"id": gid}))
        # Confirmations live in memory: the missing seat alone is not enough, everyone confirms again.
        await confirm_deal(restored, again, [3])
        assert_waiting(again)
        now[0] += 1
        await confirm_deal(restored, again, [0, 1, 2])
        assert_started(again, now[0], 45)

    run(case())


@pytest.mark.parametrize("restart_at,remaining", [(5, 7), (12, None), (500, None)])
def test_after_a_restart_only_the_remaining_time_is_waited(restart_at, remaining):
    async def case():
        _, game, db, _, now = await dealing_game(duration=15)
        now[0] = T0 + restart_at
        sleeper = ManualSleeper()
        restored = GameService(db, Hub(), clock=lambda: now[0], schedule_turn_timers=True, sleep=sleeper)
        await restored.load_active()
        again = restored.games[game["id"]]
        await settle()
        if remaining is not None:
            assert_waiting(again)
            assert [seconds for seconds, _ in sleeper.waits] == [remaining]
            now[0] += remaining
            sleeper.waits[0][1].set_result(None)
            await settle()
        assert_started(again, now[0], 15)
        assert sleeper.waits[-1][0] == 15
        restored._cancel_turn_timeout(game["id"])

    run(case())


def test_a_first_turn_already_running_when_this_version_is_released_keeps_its_deadline():
    async def case():
        service, game, db, _, now = await dealing_game()
        deadline = utc_iso(T0 + 30)  # what the previous version saved when trump was chosen
        saved = {"turn_phase": "normal", "turn_deadline": deadline}
        await db.games.update_one({"id": game["id"]}, {"$set": saved})
        for doc in db.games.docs:
            doc.pop("deal_deadline", None)
        now[0] += 5
        restored = GameService(db, Hub(), clock=lambda: now[0], schedule_turn_timers=False)
        await restored.load_active()
        again = restored.games[game["id"]]
        assert again["turn_phase"] == "normal" and again["turn_deadline"] == deadline

    run(case())


# ---------- who may confirm what ----------

def test_only_a_matching_confirmation_from_a_human_seat_counts():
    async def case():
        service, game, _, _, now = await dealing_game(bots=[3])
        gid, round_no = game["id"], game["state"]["round_no"]
        await confirm_deal(service, game, [0, 1])
        good = {"game_id": gid, "round": round_no}
        rejected = [
            ("stranger", good), ("u3", good), ("", good), (None, good),  # not seated, a bot's seat, no user
            ("stranger", {**good, "user_id": "u2", "seat": 2}),  # the seat only comes from the signed-in user
            ("u0", {**good, "user_id": "u2", "seat": 2}),  # counts (again) for seat 0 only
            ("u2", {"round": round_no}), ("u2", {**good, "game_id": "another-game"}),
            ("u2", {**good, "game_id": [gid]}), ("u2", {**good, "game_id": {"$ne": None}}),
            ("u2", {"game_id": gid}),
        ] + [("u2", {**good, "round": bad}) for bad in (round_no - 1, round_no + 1, True, "1", 1.0, None, [1])]
        for uid, message in rejected:
            assert await service.confirm_deal(uid, message) is None
            assert_waiting(game)
            assert service.deal_confirmations[gid][1] == {0, 1}, (uid, message)
        assert "stranger" not in service.locks and "another-game" not in service.locks
        now[0] += 1
        await service.confirm_deal("u2", good)
        assert_started(game, now[0])

    run(case())


def test_a_confirmation_only_counts_in_the_match_it_names():
    async def case():
        service, game, _, _, _ = await dealing_game()
        other = await service.create({"code": "ROOM02", "seats": [uid_for(s) for s in (3, 2, 1, 0)], "dealer_seat": 0,
                                      "target": 5, "is_public": False, "host_id": "u0", "turn_duration": 30})
        # In the other match these players sit in different seats.
        await service.handle("u2", {"game_id": other["id"], "action": "select_trump", "suit": "H"})
        await confirm_deal(service, other, [3])
        assert service.deal_confirmations[other["id"]][1] == {0}
        assert service.deal_confirmations[game["id"]][1] == set()
        await confirm_deal(service, other, [0, 1, 2])
        assert other["turn_phase"] == "normal"
        assert_waiting(game)

    run(case())


def test_confirmations_before_trump_and_for_an_older_round_are_not_kept():
    async def case():
        now = [T0]
        service, game, _, _ = await new_game(now=now)
        before = {k: game.get(k) for k in ("turn_id", "turn_phase", "turn_deadline")}
        await confirm_deal(service, game)
        assert {k: game.get(k) for k in before} == before  # the selector's own timer is untouched
        assert game["id"] not in service.deal_confirmations
        await choose_trump(service, game)
        assert_waiting(game)
        await confirm_deal(service, game)
        assert_started(game, T0)

        # The next round waits again, and round 1 confirmations do not count for it.
        s = game["state"]
        s.update(phase="round_over", result={"next_dealer": 1}, turn=None)
        game["next_round_at"] = utc_iso(now[0])
        await service._next_round_later(game["id"])
        assert s["round_no"] == 2 and game["turn_phase"] == "normal"
        assert deadline_timestamp(game["turn_deadline"]) == now[0] + 30  # selector's timer as before
        now[0] += 9
        await choose_trump(service, game)
        for uid in ("u0", "u1", "u2", "u3"):
            await service.confirm_deal(uid, {"game_id": game["id"], "round": 1})
        assert_waiting(game, now[0] + DEAL_CONFIRM_LIMIT)
        await confirm_deal(service, game)
        assert_started(game, now[0])

    run(case())


# ---------- exactly one start ----------

def test_simultaneous_and_repeated_confirmations_start_one_turn_and_one_timer():
    async def case():
        service, game, db, sockets, now = await dealing_game()
        slow_database(service)
        sleeper = ManualSleeper()
        service.schedule_turn_timers, service.sleep = True, sleeper
        starts = count_clock_starts(service)
        before = len(sockets["u0"].states())
        now[0] += 4
        message = {"game_id": game["id"], "round": game["state"]["round_no"]}
        await asyncio.gather(*(service.confirm_deal(uid_for(seat), message) for _ in range(5) for seat in range(4)))
        await settle()
        assert len(starts) == 1 and len(starts_logged(db)) == 1
        assert_started(game, T0 + 4)
        assert len(sockets["u0"].states()) == before + 1  # announced once
        assert [seconds for seconds, _ in sleeper.waits] == [30]
        service._cancel_turn_timeout(game["id"])

    run(case())


@pytest.mark.parametrize("confirmation_first", [True, False])
@pytest.mark.parametrize("offset", [0, 0.001, 2])
def test_a_confirmation_at_or_after_the_limit_never_beats_or_repeats_the_fallback(confirmation_first, offset):
    async def case():
        service, game, db, sockets, now = await dealing_game()
        slow_database(service)
        starts = count_clock_starts(service)
        await confirm_deal(service, game, [0, 1, 2])
        before = len(sockets["u0"].states())
        now[0] = T0 + DEAL_CONFIRM_LIMIT + offset
        token = service._timer_token(game)
        calls = [lambda: confirm_deal(service, game, [3]), lambda: service._timeout_turn(game["id"], token)]
        await asyncio.gather(*(call() for call in (calls if confirmation_first else calls[::-1])))
        assert len(starts) == 1
        assert [(s["reason"], s["confirmed_seats"]) for s in starts_logged(db)] == [("time_limit", [0, 1, 2])]
        assert_started(game, now[0])
        assert len(sockets["u0"].states()) == before + 1

    run(case())


def test_just_before_the_limit_the_confirmation_wins_and_the_old_fallback_does_nothing():
    async def case():
        service, game, db, _, now = await dealing_game()
        slow_database(service)
        starts = count_clock_starts(service)
        token = service._timer_token(game)
        now[0] = T0 + DEAL_CONFIRM_LIMIT - 0.001
        await confirm_deal(service, game)
        timing = (game["turn_id"], game["turn_phase"], game["turn_deadline"])
        assert_started(game, deadline_timestamp(game["turn_deadline"]) - 30)
        assert abs(deadline_timestamp(game["turn_deadline"]) - (now[0] + 30)) < 0.002
        now[0] = T0 + DEAL_CONFIRM_LIMIT + 1
        assert await service._timeout_turn(game["id"], token) is None
        assert (game["turn_id"], game["turn_phase"], game["turn_deadline"]) == timing
        assert len(starts) == 1 and [s["reason"] for s in starts_logged(db)] == ["confirmed"]

    run(case())


def test_late_confirmations_after_the_fallback_are_ignored():
    async def case():
        service, game, db, sockets, now = await dealing_game()
        starts = count_clock_starts(service)
        now[0] = T0 + DEAL_CONFIRM_LIMIT
        await service._timeout_turn(game["id"], service._timer_token(game))
        timing = {k: game[k] for k in ("turn_id", "turn_phase", "turn_deadline", "turn_grace_deadline", "deal_deadline")}
        saved = await db.games.find_one({"id": game["id"]})
        sent = len(sockets["u0"].states())
        for _ in range(2):
            now[0] += 7
            await confirm_deal(service, game)
        assert {k: game[k] for k in timing} == timing and await db.games.find_one({"id": game["id"]}) == saved
        assert len(starts) == 1 and len(starts_logged(db)) == 1
        assert len(sockets["u0"].states()) == sent and game["id"] not in service.deal_confirmations

        # Not even once the turn has run out: only its own timer may move it on.
        now[0] = T0 + DEAL_CONFIRM_LIMIT + 31
        await confirm_deal(service, game)
        assert game["turn_phase"] == "normal" and game["state"]["trick"] == []

    run(case())


def test_a_confirmation_waits_for_the_match_lock():
    """E.g. while the trump choice itself is still being saved."""
    async def case():
        service, game, db, _, now = await dealing_game()
        async with service.locks[game["id"]]:
            waiting = asyncio.create_task(confirm_deal(service, game))
            await settle()
            assert_waiting(game)
            assert service.deal_confirmations[game["id"]][1] == set() and starts_logged(db) == []
        await waiting
        assert_started(game, now[0])

    run(case())


def test_reconnects_while_waiting_save_nothing():
    """get() saves without the match lock, so a needless save could overwrite the start of the turn."""
    async def case():
        service, game, db, _, _ = await dealing_game()
        saves, update_one = [], db.games.update_one

        async def counted(*args, **kwargs):
            saves.append(args)
            return await update_one(*args, **kwargs)

        db.games.update_one = counted
        for _ in range(3):
            await service.get(game["id"])
        assert saves == []
        assert_waiting(game)

    run(case())


# ---------- scheduled timers ----------

@pytest.mark.parametrize("confirmed_by", [(), (0, 1, 2)])
def test_players_who_never_confirm_cannot_block_the_match(confirmed_by):
    async def case():
        now = [T0]
        service, game, _, sockets = await new_game(now=now)
        for uid, socket in sockets.items():
            if uid not in {uid_for(s) for s in confirmed_by}:
                service.hub.remove(uid, socket)  # offline
        sleeper = ManualSleeper()
        service.schedule_turn_timers, service.sleep = True, sleeper
        await choose_trump(service, game)
        await confirm_deal(service, game, confirmed_by)
        await settle()
        assert [seconds for seconds, _ in sleeper.waits] == [DEAL_CONFIRM_LIMIT]
        assert_waiting(game)
        now[0] += DEAL_CONFIRM_LIMIT
        sleeper.waits[0][1].set_result(None)
        await settle()
        assert_started(game, now[0])
        assert [seconds for seconds, _ in sleeper.waits] == [DEAL_CONFIRM_LIMIT, 30]  # one new timer
        # An absent player's turn is then handled by the usual grace period and automatic play.
        now[0] += 30
        sleeper.waits[1][1].set_result(None)
        await settle()
        assert game["turn_phase"] == "grace" and sleeper.waits[2][0] == TURN_GRACE_SECONDS
        service._cancel_turn_timeout(game["id"])

    run(case())


def test_starting_by_confirmation_replaces_the_safety_limit_timer():
    async def case():
        now = [T0]
        service, game, _, _ = await new_game(now=now)
        sleeper = ManualSleeper()
        service.schedule_turn_timers, service.sleep = True, sleeper
        await choose_trump(service, game)
        safety = service.turn_timers[game["id"]]
        await settle()
        now[0] += 4
        await confirm_deal(service, game)
        await settle()
        assert safety.done() and service.turn_timers[game["id"]] is not safety
        assert [seconds for seconds, _ in sleeper.waits] == [DEAL_CONFIRM_LIMIT, 30]
        service._cancel_turn_timeout(game["id"])

    run(case())


def test_the_safety_limit_still_runs_if_saving_the_trump_choice_fails():
    async def case():
        now = [T0]
        service, game, _, _ = await new_game(now=now)
        sleeper = ManualSleeper()
        service.schedule_turn_timers, service.sleep = True, sleeper
        log = service._log

        async def broken_log(*_):
            raise RuntimeError("database unavailable")

        service._log = broken_log
        with pytest.raises(RuntimeError):
            await choose_trump(service, game)
        service._log = log
        await settle()
        assert_waiting(game)
        now[0] += DEAL_CONFIRM_LIMIT
        sleeper.waits[-1][1].set_result(None)
        await settle()
        assert_started(game, now[0])
        service._cancel_turn_timeout(game["id"])

    run(case())


# ---------- actions while waiting ----------

def test_no_card_can_be_played_until_the_first_turn_starts():
    async def case():
        service, game, _, _, now = await dealing_game()
        card = service.view_for(game, "u1")["state"]["legal"][0]
        play = {"game_id": game["id"], "action": "play", "card": card}
        await confirm_deal(service, game, [1])  # e.g. the first player has reduced motion turned on
        seq = game["state"]["seq"]
        assert await service.handle("u1", play) == {"type": "error", "message": "Cards are still being dealt"}
        assert game["state"]["seq"] == seq and game["state"]["trick"] == []
        assert_waiting(game)
        now[0] += 4
        await confirm_deal(service, game, [0, 2, 3])
        assert await service.handle("u1", play) is None
        assert game["state"]["trick"] == [[1, card]]
        assert_started(game, now[0])  # the second player's turn, also full

    run(case())


def test_a_play_that_arrives_at_the_limit_is_accepted_once_the_fallback_has_started_the_turn():
    async def case():
        service, game, db, _, now = await dealing_game()
        card = service.view_for(game, "u1")["state"]["legal"][0]
        now[0] = T0 + DEAL_CONFIRM_LIMIT
        assert await service.handle("u1", {"game_id": game["id"], "action": "play", "card": card}) is None
        assert game["state"]["trick"] == [[1, card]] and len(starts_logged(db)) == 1
        assert_started(game, now[0])

    run(case())


@pytest.mark.parametrize("action", ["exit", "forfeit"])
def test_leaving_while_cards_are_dealt_ends_the_wait_for_good(action):
    async def case():
        service, game, db, _, now = await dealing_game()
        service.schedule_turn_timers, service.sleep = True, ManualSleeper()
        service._schedule_turn_timeout(game)
        token = service._timer_token(game)
        await confirm_deal(service, game, [0, 1, 2])
        assert await service.handle("u2", {"game_id": game["id"], "action": action}) is None
        await service.drain_background_tasks()
        assert game["status"] == ("cancelled" if action == "exit" else "finished")
        assert game["id"] not in service.deal_confirmations and game["id"] not in service.turn_timers
        await confirm_deal(service, game, [3])
        now[0] += DEAL_CONFIRM_LIMIT
        assert await service._timeout_turn(game["id"], token) is None
        saved = await db.games.find_one({"id": game["id"]})
        for doc in (game, saved):
            assert all(doc[k] is None for k in ("turn_id", "turn_phase", "turn_deadline", "deal_deadline"))
        assert starts_logged(db) == []

    run(case())


# ---------- bots ----------

async def bot_lead_game():
    """Bots in seats 1 (chooses trump and leads) to 3; only the human in seat 0 has to confirm."""
    now = [T0]
    service, game, db, sockets = await new_game(now=now)
    for seat in (1, 2, 3):
        game["players"][seat]["is_bot"] = True
    pauses = []

    async def no_wait(seconds):
        pauses.append(seconds)
        await asyncio.sleep(0)

    service.sleep, service.pauses = no_wait, pauses
    service.kick_bots(game["id"])
    await service.bot_tasks[game["id"]]
    return service, game, db, sockets, now


@pytest.mark.parametrize("start", ["confirmed", "fallback", "rejected_action"])
def test_bots_wait_for_the_deal_and_play_as_soon_as_the_first_turn_starts(start):
    async def case():
        service, game, db, _, now = await bot_lead_game()
        gid = game["id"]
        # The bot chose trump after its usual pause, then stopped: the cards are still being dealt.
        assert service.pauses == [4.5] and game["state"]["phase"] == "playing"
        assert_waiting(game)
        now[0] += 5
        service.kick_bots(gid)  # e.g. another event wakes the bots: they still wait
        await service.bot_tasks[gid]
        assert game["state"]["trick"] == [] and service.pauses == [4.5]

        if start == "confirmed":
            await confirm_deal(service, game, [0])
        else:
            now[0] = T0 + DEAL_CONFIRM_LIMIT
            if start == "fallback":
                assert await service._timeout_turn(gid, service._timer_token(game)) == "turn_started"
            else:
                # A rejected action can be what notices that the limit has passed; it must wake the bots too.
                reply = await service.handle("u0", {"game_id": gid, "action": "play", "card": "AS"})
                assert reply["type"] == "error"
        assert_started(game, now[0])
        await service.bot_tasks[gid]
        assert [seat for seat, _ in game["state"]["trick"]] == [1, 2, 3]
        assert service.pauses == [4.5, 0.9, 0.9, 0.9]  # the normal pause for every bot card
        assert len(starts_logged(db)) == 1
        assert not [e for e in db.game_events.docs if e["type"] == "turn_auto_play"]

    run(case())


def test_a_bot_seat_is_never_waited_for_and_every_human_seat_is():
    async def case():
        service, game, _, _, now = await dealing_game(bots=[1, 3])
        await confirm_deal(service, game, [0])
        assert_waiting(game)
        now[0] += 2
        await confirm_deal(service, game, [2])
        assert_started(game, now[0])

    run(case())


# ---------- spectators ----------

def test_spectators_see_no_timer_while_cards_are_dealt_and_cannot_confirm():
    async def case():
        service, game, _, _, now = await dealing_game()
        view = service.spectator_view(game)
        assert view["turn_phase"] == "dealing" and view["turn_deadline"] is None
        assert "deal_deadline" not in view and "hand" not in view["state"]
        await confirm_deal(service, game, [0, 1, 2])
        await service.confirm_deal("watcher", {"game_id": game["id"], "round": 1})
        assert_waiting(game)
        await confirm_deal(service, game, [3])
        assert service.spectator_view(game)["turn_deadline"] == utc_iso(now[0] + 30)

    run(case())

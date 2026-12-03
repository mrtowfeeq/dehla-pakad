"""Administrative cancellation and persistent maintenance on a REAL MongoDB replica set (v1.2.0 Phase 1):
what the in-memory tests cannot prove. Real processes are killed before and after every write of an
administrative cancellation of both games; separate processes race a cancellation against the last card and
an exit; and stake rooms start while another client stores maintenance.

Like tests/test_settlement_mongo.py (whose guards and helpers it reuses), it is skipped unless
SETTLEMENT_TEST_MONGO_URL points to a replica set on THIS computer, uses only synthetic data in its own new
databases, and deletes only those.
"""
import asyncio
import os
import random
import sys
import threading
from datetime import datetime, timedelta, timezone
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from pymongo.monitoring import CommandListener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement_mongo as real  # noqa: E402  (skips this module too without a local replica set)
import test_settlement as base  # noqa: E402
import test_bidding_rewards as rewards  # noqa: E402
import test_admin_cancel as cancel  # noqa: E402
import maintenance  # noqa: E402
import server  # noqa: E402
from fake_mongo import Database  # noqa: E402
from wallet import Wallet  # noqa: E402

AS_SCRIPT = __name__ == "__main__"
T0 = base.T0


# ---------- the two games: data, flows and what a player can gain or lose ----------

def data(game):
    return (cancel.dehla_db() if game == "dehla" else cancel.bidding_db()).snapshot()


def facts(game, db):
    if game == "dehla":
        return cancel.facts(db)
    out = rewards.facts(db)
    out["cancelled_rows"] = sorted((r["game_id"], r["kind"], tuple(sorted(r["refunds"].items())))
                                   for r in db.cancelled_matches.docs)
    return out


def expected(game, action):
    db = Database(data(game))
    flows = {"admin": cancel.CANCEL,
             "finish": (lambda d: base.finish(d, card="AD")) if game == "dehla" else rewards.finish,
             "exit": base.exit_flow if game == "dehla" else rewards.exit_by("p0")}
    asyncio.run(flows[action](db))
    return facts(game, db)


async def act(db, game, action, now):
    """What one backend that was just started does: the administrator's cancellation, the last card or an
    exit, then its own recovery pass."""
    service = base.make_service(db, now, live=False)
    await service.load_active()
    if "g1" in service.games:
        service.games["g1"]["turn_deadline"] = None
        if action == "admin":
            await service.admin_cancel("g1", cancel.ADMIN, cancel.REASON)
        elif action == "exit":
            await service.cancel("g1", "u0" if game == "dehla" else "p0")
        elif game == "dehla":
            await base.play(service, "AD")
        else:
            await service.handle("p1", {"game_id": "g1", "action": "play", "card": "AS"})
    await service.settlements.recover_due()
    await service.drain_background_tasks()
    for task in service._resync_tasks.values():
        task.cancel()


def child(name, game, action, number=0, when="before"):
    environment = {**os.environ, "SETTLEMENT_TEST_MONGO_URL": real.URL}
    return real.subprocess.Popen([sys.executable, "-B", __file__, real.URL, name, game, action, str(number), when],
                                 stdout=real.subprocess.DEVNULL, stderr=real.subprocess.PIPE, env=environment)


def human_ids(game):
    return base.UIDS if game == "dehla" else rewards.SIX


def coins(saved):
    return {d["user_id"]: d["coins"] for d in saved.users.docs}


# ---------- a real process killed at every write ----------

@pytest.mark.parametrize("game", ["dehla", "bidding"])
def test_a_real_process_killed_at_every_write_of_an_admin_cancellation_refunds_exactly_once(game):
    want = expected(game, "admin")
    before = coins(Database(data(game)))
    committed = []
    for when in ("before", "after"):
        for number in range(1, 300):
            async def work(client, db, number=number, when=when):
                killed = await real.wait_for(child(db.name, game, "admin", number, when))
                now = [T0]
                await real.recover(db, now)
                saved = await real.read(db)
                stored = saved.games.docs[0]
                if stored["status"] == "active":
                    # The cancellation was not stored: a restart never cancels the match by itself and
                    # nobody was refunded or given a cancellation row.
                    assert "settlement" not in stored and stored["state"]["phase"] != "cancelled"
                    assert coins(saved) == before and saved.cancelled_matches.docs == []
                    await act(db, game, "admin", now)
                    await real.recover(db, now)
                    saved = await real.read(db)
                else:
                    committed.append((when, number))
                    assert stored["status"] == "cancelled" and stored["cancel_kind"] == "admin"
                assert facts(game, saved) == want, (when, number)
                assert len(saved.cancelled_matches.docs) == 1
                assert saved.games.docs[0]["settlement"]["status"] == "complete"
                return killed
            if not real.with_database(data(game), work):
                assert number > 10  # the whole flow ran without reaching this write
                break
        else:
            raise AssertionError("the flow never finished")
    assert committed, "no kill happened after the final state was stored"


# ---------- separate processes that disagree ----------

@pytest.mark.parametrize("game", ["dehla", "bidding"])
@pytest.mark.parametrize("actions", [("admin", "finish", "exit"), ("finish", "admin", "admin"),
                                     ("exit", "admin", "finish", "admin")])
def test_a_cancellation_racing_the_last_card_and_an_exit_in_other_processes_stores_and_settles_one_result(game, actions):
    wanted = {a: expected(game, a) for a in set(actions)}
    seen = set()

    async def work(client, db):
        processes = [child(db.name, game, action) for action in actions]
        for process in processes:
            assert not await real.wait_for(process)
        await real.recover(db, [T0 + 10 ** 6])
        saved = await real.read(db)
        result = next(a for a, f in wanted.items() if facts(game, saved) == f)
        seen.add(result)
        assert len(saved.cancelled_matches.docs) == (1 if result == "admin" else 0)
        assert saved.games.docs[0]["settlement"]["status"] == "complete"

    for _ in range(4):
        real.with_database(data(game), work)
    print(game, actions, "outcomes seen:", sorted(seen))


# ---------- maintenance stored by another client while stake rooms start ----------

ROOMS = 8


class Claims(CommandListener):
    """When each room claim (the only findAndModify on rooms) was sent and acknowledged."""

    def __init__(self):
        self.lock, self.pending, self.claims = threading.Lock(), {}, []

    def started(self, event):
        if event.command_name == "findAndModify" and event.command.get("findAndModify") == "rooms":
            code = event.command["query"]["code"]
            with self.lock:
                self.pending[event.request_id] = (code, time.perf_counter())

    def succeeded(self, event):
        with self.lock:
            if event.request_id in self.pending:
                code, sent = self.pending.pop(event.request_id)
                self.claims.append((code, sent, time.perf_counter()))

    def failed(self, event):
        with self.lock:
            self.pending.pop(event.request_id, None)


def stake_rooms(round_no):
    rooms, users = [], []
    for i in range(ROOMS):
        seats = [f"r{round_no}-{i}-{k}" for k in range(4)]
        rooms.append({"env": server.ENV, "code": f"M{round_no:03d}{i:03d}", "host_id": seats[0], "is_public": False,
                      "status": "lobby", "target": 7, "dealer_seat": 0, "seats": seats, "bots": {},
                      "ready": {u: True for u in seats}, "stake_tier": "chai"})
        users += [{"user_id": u, "env": server.ENV, "username": u, "coins": 1000} for u in seats]
    return rooms, users


def install(monkeypatch, db):
    """This process's backend on the real database. It has not seen any maintenance change yet."""
    service = base.make_service(db, live=False)
    service.settlements.ready = True
    service.broadcast = AsyncMock()
    service.kick_bots = Mock()
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "games", service)
    monkeypatch.setattr(server, "wallet", service.wallet)
    monkeypatch.setattr(server, "broadcast_room", AsyncMock(side_effect=lambda room: {"code": room["code"]}))
    monkeypatch.setattr(server.hub, "send_many", AsyncMock())
    monkeypatch.setattr(server.hub, "send", AsyncMock())
    monkeypatch.setattr(server, "maintenance_refusal_after_claim", server.maintenance_refusal_after_claim.real)
    server.MAINTENANCE.update(doc=maintenance.blank(), loaded=True, closing=False)
    return service


async def check_rooms(db, rooms):
    """Each room is either playing a stored game whose four entries were each taken once, or back in the
    lobby with nobody charged and no hold. None is left starting."""
    outcome = {}
    for room in rooms:
        saved = await db.rooms.find_one({"code": room["code"]}, {"_id": 0})
        ledger = await db.coin_ledger.find({"user_id": {"$in": room["seats"]}}, {"_id": 0}).to_list(None)
        balances = {d["user_id"]: d["coins"] for d in await db.users.find({"user_id": {"$in": room["seats"]}}).to_list(None)}
        if saved["status"] == "playing":
            game = await db.games.find_one({"id": saved["game_id"]})
            assert game and game["status"] == "active" and game["stake"]["entry"] == 100
            assert sorted(e["user_id"] for e in ledger) == sorted(room["seats"])
            assert all(e["key"].startswith("stake_entry:") and e["amount"] == -100 for e in ledger)
            assert balances == {u: 900 for u in room["seats"]}
        else:
            assert saved["status"] == "lobby" and "stake_hold" not in saved, saved
            assert ledger == [] and balances == {u: 1000 for u in room["seats"]}
        outcome[room["code"]] = saved["status"]
    return outcome


def test_stake_rooms_starting_while_another_client_stores_maintenance_never_charge_a_later_claim(monkeypatch):
    claims = Claims()
    totals = {"playing": 0, "lobby": 0}

    async def case():
        name = real.PREFIX + os.urandom(16).hex()
        client, other = real.connect(claims), real.connect()
        try:
            await real.check_replica_set(client)
            db = await real.prepare(client, name, {})
            install(monkeypatch, db)
            for round_no in range(40):
                if round_no >= 12 and totals["playing"] and totals["lobby"]:
                    break  # at least 12 rounds, and until both outcomes were seen
                rooms, users = stake_rooms(round_no)
                await db.rooms.insert_many([dict(r) for r in rooms])
                await db.users.insert_many([dict(u) for u in users])
                await db.admin_state.delete_many({})
                claims.claims.clear()
                activated = {}

                async def console_activates():
                    # Another process (the server-console tool) stores maintenance directly.
                    await asyncio.sleep(random.uniform(0, 0.06))
                    fields = maintenance.planned(maintenance.blank(), "activate", reason="Database upgrade",
                                                 actor={"source": "test"})
                    await maintenance.store(other[name].admin_state, server.ENV, 0, fields)
                    activated["at"] = time.perf_counter()

                async def start(room):
                    await asyncio.sleep(random.uniform(0, 0.06))
                    try:
                        await server._start(dict(room))
                        return "started"
                    except HTTPException as error:
                        assert error.status_code == 503 and "maintenance" in error.detail, error.detail
                        return "refused"

                results = await asyncio.gather(console_activates(), *(start(r) for r in rooms))
                await server.games.drain_background_tasks()
                outcome = await check_rooms(db, rooms)
                for room, result in zip(rooms, results[1:]):
                    assert outcome[room["code"]] == ("playing" if result == "started" else "lobby")
                    totals[outcome[room["code"]]] += 1
                for code, sent, acknowledged in claims.claims:
                    if sent > activated["at"]:
                        # Claimed after maintenance was stored: never started, nobody charged.
                        assert outcome[code] == "lobby", code
                    if outcome[code] == "playing":
                        # Every match that went ahead had stored its claim before maintenance was stored.
                        assert acknowledged < activated["at"], code
                # Anything started from now on is refused before any entry is taken.
                late, _ = stake_rooms(500 + round_no)
                await db.rooms.insert_one(dict(late[0]))
                await db.users.insert_many([{"user_id": u, "env": server.ENV, "username": u, "coins": 1000}
                                            for u in late[0]["seats"]])
                with pytest.raises(HTTPException) as error:
                    await server._start(dict(late[0]))
                assert error.value.status_code == 503
                await check_rooms(db, late[:1])
        finally:
            for task in list(server.games._resync_tasks.values()):
                task.cancel()
            await client.drop_database(name)
            client.close()
            other.close()
            server.MAINTENANCE.update(doc=maintenance.blank(), loaded=True, closing=False)

    asyncio.run(case())
    print("starts that went ahead:", totals["playing"], "refused:", totals["lobby"])
    # The race was really exercised: some starts were ahead of the activation and some behind it.
    assert totals["playing"] and totals["lobby"]


def test_a_scheduled_start_that_has_passed_refuses_a_stake_start_although_nothing_stored_the_activation(monkeypatch):
    async def work(client, db):
        install(monkeypatch, db)
        rooms, users = stake_rooms(0)
        await db.rooms.insert_one(dict(rooms[0]))
        await db.users.insert_many([dict(u) for u in users[:4]])
        start = datetime.now(timezone.utc) + timedelta(seconds=1)
        fields = maintenance.planned(maintenance.blank(), "schedule", reason="Database upgrade",
                                     starts_at=maintenance.now_iso(start), actor={"source": "test"})
        await maintenance.store(db.admin_state, server.ENV, 0, fields)
        await asyncio.sleep(1.2)  # the background worker never ran: the stored state still says "scheduled"
        assert (await db.admin_state.find_one({}))["state"] == "scheduled"
        with pytest.raises(HTTPException) as error:
            await server._start(dict(rooms[0]))
        assert error.value.status_code == 503 and "Database upgrade" in error.value.detail
        await check_rooms(db, rooms[:1])

    try:
        real.with_database({}, work)
    finally:
        server.MAINTENANCE.update(doc=maintenance.blank(), loaded=True, closing=False)


async def run_child(name, game, action, number, when):
    if not name.startswith(real.PREFIX):
        raise RuntimeError("not a test database")
    checker = real.connect()
    await real.check_replica_set(checker)
    checker.close()
    client = real.connect(real.KillAt(number, when)) if number else real.connect()
    await act(client[name], game, action, [T0])
    client.close()


if AS_SCRIPT:
    asyncio.run(run_child(sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), sys.argv[6]))

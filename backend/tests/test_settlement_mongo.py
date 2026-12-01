"""Settlement on a REAL MongoDB replica set: what the in-memory tests cannot prove (real indexes, write
concerns, unique upserts, separate processes that are killed, and a change of the primary).

Skipped unless SETTLEMENT_TEST_MONGO_URL points to a replica set on THIS computer, for example:

    SETTLEMENT_TEST_MONGO_URL=mongodb://127.0.0.1:27017/?replicaSet=rs0

Any other host is refused, including a replica-set member elsewhere. Each test uses its own new database and
deletes only that one. The test that makes the primary step down also needs SETTLEMENT_TEST_STEP_DOWN=1:
use a replica set that exists only for these tests. They must pass before a release (docs/settlement.md).
"""
import asyncio
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError, PyMongoError
from pymongo.monitoring import CommandListener
from pymongo.uri_parser import parse_uri

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

AS_SCRIPT = __name__ == "__main__"
URL = sys.argv[1] if AS_SCRIPT else os.environ.get("SETTLEMENT_TEST_MONGO_URL", "")
LOCAL = {"127.0.0.1", "localhost", "::1"}
WRITES = {"insert", "update", "findAndModify", "delete"}
PREFIX = "settlement_test_"

if not URL:
    pytest.skip("real MongoDB suite: set SETTLEMENT_TEST_MONGO_URL to a local test replica set", allow_module_level=True)
if URL.lower().startswith("mongodb+srv:") or not all(host in LOCAL for host, _ in parse_uri(URL)["nodelist"]):
    raise RuntimeError("the real MongoDB suite only runs against a replica set on this computer")

# Imports the app with test settings only (test_stakes replaces the .env loading).
import test_settlement as base  # noqa: E402
from fake_mongo import NAMES, Database  # noqa: E402
from server import INDEXES, SETTLEMENT_UNIQUE_INDEXES  # noqa: E402


class KillAt(CommandListener):
    """Ends the process, without any cleanup, before or after its n-th write command."""

    def __init__(self, number, when):
        self.number, self.when, self.sent, self.lock = number, when, 0, threading.Lock()
        self.target = None

    def started(self, event):
        if event.command_name in WRITES:
            with self.lock:
                self.sent += 1
                if self.sent == self.number:
                    self.target = event.request_id
                    if self.when == "before":
                        os._exit(9)

    def succeeded(self, event):
        if self.when == "after" and event.request_id == self.target:
            os._exit(9)

    def failed(self, event):
        pass


def connect(*listeners):
    return AsyncIOMotorClient(URL, serverSelectionTimeoutMS=15000, event_listeners=list(listeners))


async def check_replica_set(client):
    hello = await client.admin.command("hello")
    hosts = [h.rsplit(":", 1)[0].strip("[]") for h in hello.get("hosts", [])]
    if not hello.get("setName") or not hosts or not set(hosts) <= LOCAL:
        raise RuntimeError("the test replica set must exist and have all of its members on this computer")


async def prepare(client, name, data):
    assert name.startswith(PREFIX)
    db = client[name]
    for collection, models in INDEXES.items():
        await db[collection].create_indexes(models)
    for collection, docs in data.items():
        if docs:
            await db[collection].insert_many([dict(d) for d in docs])
    return db


async def read(db):
    data = {}
    for name in NAMES:
        data[name] = await db[name].find({}, {"_id": 0}).to_list(None)
    for name in ("users", "games"):
        data[name].sort(key=lambda d: d.get("user_id") or d["id"])
    return Database(data)


def with_database(data, work):
    async def case():
        client, name = connect(), PREFIX + uuid.uuid4().hex
        try:
            await check_replica_set(client)
            return await work(client, await prepare(client, name, data))
        finally:
            await client.drop_database(name)
            client.close()
    return asyncio.run(case())


def starting_data():
    return base.make_db(base.make_game()).snapshot()


async def recover(db, now):
    for _ in range(3):
        now[0] += 3600
        service = base.make_service(db, now, live=False)
        await service.load_active()
        await service.settlements.recover_due()
        await service.drain_background_tasks()
    return service


async def finish_or_exit(db, action, now):
    service = base.make_service(db, now, live=False)
    await service.load_active()
    if "g1" in service.games:
        if action == "exit":
            await service.cancel("g1", "u0")
        else:
            service.games["g1"]["turn_deadline"] = None
            await base.play(service, action)
    await service.settlements.recover_due()
    await service.drain_background_tasks()
    for task in service._resync_tasks.values():
        task.cancel()


def child(name, action, number=0, when="before"):
    return subprocess.Popen([sys.executable, "-B", __file__, URL, name, action, str(number), when],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


async def wait_for(process):
    _, error = await asyncio.to_thread(process.communicate, None, 120)
    assert process.returncode in (0, 9), error.decode()[-2000:]
    return process.returncode == 9


def expected(action):
    db = base.make_db(base.make_game())
    asyncio.run(base.exit_flow(db) if action == "exit" else base.finish(db, card=action))
    return base.facts(db)


# ---------- tests ----------

def test_the_required_unique_indexes_exist_and_are_enforced():
    async def work(client, db):
        for collection, fields in SETTLEMENT_UNIQUE_INDEXES.items():
            indexes = await db[collection].list_indexes().to_list(None)
            assert any(i.get("unique") and tuple(i["key"]) == fields and "partialFilterExpression" not in i
                       for i in indexes), collection
            doc = {field: f"same-{field}" for field in fields}
            await db[collection].insert_one(dict(doc))
            with pytest.raises(DuplicateKeyError):
                await db[collection].insert_one(dict(doc))

    with_database({}, work)


@pytest.mark.parametrize("action", ["AD", "exit"])
def test_a_real_process_killed_at_every_write_settles_exactly_once(action):
    want = expected(action)
    for when in ("before", "after"):
        for number in range(1, 200):
            async def work(client, db, number=number, when=when):
                killed = await wait_for(child(db.name, action, number, when))
                now = [base.T0]
                await recover(db, now)
                saved = await read(db)
                if saved.games.docs[0]["status"] == "active":
                    assert base.balance(saved) == {u: 900 for u in base.UIDS}
                    await finish_or_exit(db, action, now)
                    await recover(db, now)
                    saved = await read(db)
                assert base.facts(saved) == want, (when, number)
                return killed
            if not with_database(starting_data(), work):
                assert number > 10  # the whole flow ran without reaching this write
                break
        else:
            raise AssertionError("the flow never finished")


@pytest.mark.parametrize("actions", [("AD", "AD", "AD", "AD"), ("AD", "QD", "AD", "QD"), ("AD", "exit", "QD", "exit")])
def test_separate_processes_that_disagree_store_and_settle_one_result(actions):
    wanted = [expected(a) for a in sorted(set(actions))]

    async def work(client, db):
        processes = [child(db.name, action) for action in actions]
        for process in processes:
            assert not await wait_for(process)
        await recover(db, [base.T0 + 10 ** 6])
        assert base.facts(await read(db)) in wanted

    for _ in range(5):
        with_database(starting_data(), work)


def test_a_game_and_its_refund_can_never_both_be_stored():
    async def work(client, db):
        for i in range(20):
            gid, service = f"start-{i}", base.make_service(db, live=False)
            created, voided = await asyncio.gather(
                service.create(base.lobby(), stake=base.stake(), game_id=gid),
                base.make_service(db, live=False).void_start(gid, "ROOM01", base.stake(), base.UIDS),
                return_exceptions=True)
            docs = await db.games.find({"id": gid}).to_list(None)
            assert len(docs) == 1
            if docs[0]["status"] == "void":
                assert isinstance(created, DuplicateKeyError) and voided is None
            else:
                assert created["id"] == gid and voided["id"] == gid

    users = [base.make_user(u, wallet_keys=["starting_coins:start"], settlement_receipts={}) for u in base.UIDS]
    with_database({"users": users}, work)


def test_simultaneous_coin_changes_and_history_stay_exact():
    async def work(client, db):
        wallets = [base.Wallet(db, env=base.ENV) for _ in range(4)]
        jobs = [w.apply("u0", 10, "gain", str(i)) for i in range(5) for w in wallets]
        jobs += [w.settle("u1", action, amount, base.REF, "g1") for w in wallets for action, amount in (("win", 180), ("refund", 100))]
        await asyncio.gather(*jobs, return_exceptions=True)  # "busy" after many conflicts is allowed: it is retried
        for i in range(5):
            await wallets[0].apply("u0", 10, "gain", str(i))
        await wallets[0].flush_all()
        saved = await read(db)
        assert base.balance(saved)["u0"] == 950 and base.balance(saved)["u1"] in (1080, 1000)
        assert not any(u.get("wallet_outbox") for u in saved.users.docs)
        rows = [e for e in saved.coin_ledger.docs if e["user_id"] == "u0"]
        assert sorted(e["balance_after"] for e in rows) == [910, 920, 930, 940, 950]
        assert sum(e["user_id"] == "u1" for e in saved.coin_ledger.docs) == 1

    with_database({"users": [base.make_user(u) for u in base.UIDS]}, work)


def test_a_consistent_copy_of_every_collection_restores_to_the_same_result():
    async def work(client, db):
        await wait_for(child(db.name, "AD", 8, "after"))
        copy_name = PREFIX + uuid.uuid4().hex
        try:
            restored = await prepare(client, copy_name, (await read(db)).snapshot())
            await recover(restored, [base.T0])
            assert base.facts(await read(restored)) == expected_result
        finally:
            await client.drop_database(copy_name)

    expected_result = expected("AD")
    with_database(starting_data(), work)


@pytest.mark.skipif(os.environ.get("SETTLEMENT_TEST_STEP_DOWN") != "1", reason="set SETTLEMENT_TEST_STEP_DOWN=1")
def test_a_change_of_the_primary_during_settlement_loses_and_repeats_nothing():
    want = expected("AD")

    async def work(client, db):
        async def step_down():
            for _ in range(3):
                try:
                    await client.admin.command("replSetStepDown", 5, secondaryCatchUpPeriodSecs=2, force=True)
                except PyMongoError:
                    pass  # the connection is closed by the step-down itself
                await asyncio.sleep(2)

        async def settle():
            now = [base.T0]
            for _ in range(10):
                try:
                    await finish_or_exit(db, "AD", now)
                except Exception:
                    await asyncio.sleep(1)
                now[0] += 3600
        await asyncio.gather(step_down(), settle())
        for attempt in range(30):
            try:
                await recover(db, [base.T0 + 10 ** 6 + attempt * 10 ** 5])
                break
            except PyMongoError:
                await asyncio.sleep(1)
        assert base.facts(await read(db)) == want

    with_database(starting_data(), work)


async def run_child(name, action, number, when):
    if not name.startswith(PREFIX):
        raise RuntimeError("not a test database")
    checker = connect()
    await check_replica_set(checker)
    checker.close()
    client = connect(KillAt(number, when)) if number else connect()
    await finish_or_exit(client[name], action, [base.T0])
    client.close()


if AS_SCRIPT:
    asyncio.run(run_child(sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5]))

"""TURN credential refresh: a voice member gets a replacement credential before the current one expires.

The refresh is sent on the member's own WebSocket ping (VoiceService.heartbeat), so a disconnected client is
sent nothing, and a client may ask for one (voice_ice_refresh). TURN stays optional: without TURN nothing
changes.
"""
import asyncio
import base64
import copy
import hashlib
import hmac
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from voice import ICE_REFRESH_MIN_INTERVAL_SECONDS, VoiceService  # noqa: E402

from test_voice_chat import FakeGames, MemoryDb, Socket  # noqa: E402

SECRET = "server-only-test-secret"
ROOM_KEY = "preview:ROOM1"
START = 1_800_000_000.0


def build(*, turn=True, ttl=600):
    room = {"env": "preview", "code": "ROOM1", "is_public": True, "status": "playing", "game_id": "game-1",
            "seats": ["p1", "p2", "p3", "p4"], "spectators_enabled": True}
    game = {"env": "preview", "id": "game-1", "room_code": "ROOM1", "is_public": True, "status": "active",
            "spectators_enabled": True, "players": [{"user_id": f"p{seat + 1}", "seat": seat} for seat in range(4)]}
    users = {f"p{i}": {"username": f"player{i}", "display_name": f"Player {i}", "role": "member"} for i in range(1, 5)}
    clock = {"mono": 0.0, "wall": START}

    async def load_user(uid):
        return copy.deepcopy(users.get(uid))

    service = VoiceService(
        MemoryDb([room], [game]), FakeGames([game]), env="preview", load_user=load_user,
        has_spectate_permission=lambda role: False, participant_limit=6,
        clock=lambda: clock["mono"], wall_clock=lambda: clock["wall"], stun_urls=["stun:voice.test:3478"],
        turn_urls=["turn:voice.test:3478?transport=udp"] if turn else [], turn_shared_secret=SECRET if turn else "",
        turn_ttl=ttl)
    return service, clock


def advance(clock, seconds):
    clock["mono"] += seconds
    clock["wall"] += seconds


def turn_entry(message):
    return next((server for server in message["ice_servers"] if "username" in server), None)


def refreshes(ws):
    return [message for message in ws.messages if message.get("type") == "voice_ice_servers"]


async def join(service, uid, ws):
    await service.handle(uid, ws, {"type": "voice_join", "game_id": "game-1"})
    return ws.latest("voice_joined")


@pytest.mark.parametrize("ttl,margin", [(60, 30), (600, 120), (3600, 720)])
def test_refresh_is_due_before_expiry_with_room_for_at_least_one_25_second_ping(ttl, margin):
    service, _ = build(ttl=ttl)
    assert service._ice_refresh_margin() == margin
    assert margin > 25


def test_join_reports_the_credential_expiry_and_a_ping_before_the_refresh_time_sends_nothing():
    async def scenario():
        service, clock = build(ttl=600)
        ws = Socket()
        joined = await join(service, "p1", ws)
        credential = turn_entry(joined)
        assert joined["ice_expires_at"] == int(START) + 600
        assert joined["ice_expires_in"] == 600  # relative: clients time refreshes from this, not their clock
        assert credential["username"].startswith(f"{int(START) + 600}:")
        member = service.sessions[ROOM_KEY]["members"]["p1"]
        assert member["ice_refresh_at"] == int(START) + 600 - 120
        advance(clock, 479)
        await service.heartbeat("p1", ws)
        assert refreshes(ws) == []

    asyncio.run(scenario())


def test_ping_after_the_refresh_time_sends_one_new_valid_credential_and_no_duplicate():
    async def scenario():
        service, clock = build(ttl=600)
        ws = Socket()
        joined = await join(service, "p1", ws)
        old = turn_entry(joined)
        advance(clock, 480)
        await service.heartbeat("p1", ws)
        await service.heartbeat("p1", ws)  # the next ping right after: nothing new
        sent = refreshes(ws)
        assert len(sent) == 1
        message = sent[0]
        fresh = turn_entry(message)
        assert message["session_id"] == joined["session_id"]
        assert message["ice_servers"][0] == {"urls": ["stun:voice.test:3478"]}
        assert fresh["username"] != old["username"]
        assert fresh["username"].startswith(f"{int(START) + 480 + 600}:")
        assert message["ice_expires_at"] == int(START) + 480 + 600
        assert message["ice_expires_in"] == 600
        expected = base64.b64encode(hmac.new(SECRET.encode(), fresh["username"].encode(), hashlib.sha1).digest()).decode()
        assert fresh["credential"] == expected
        assert SECRET not in str(message)
        # The next refresh is scheduled from the new credential.
        advance(clock, 479)
        await service.heartbeat("p1", ws)
        assert len(refreshes(ws)) == 1
        advance(clock, 1)
        await service.heartbeat("p1", ws)
        assert len(refreshes(ws)) == 2

    asyncio.run(scenario())


def test_a_ping_long_after_expiry_still_gets_a_fresh_credential():
    async def scenario():
        service, clock = build(ttl=600)
        ws = Socket()
        await join(service, "p1", ws)
        advance(clock, 85)  # keep the member fresh (stale cleanup is 90 s without a ping)
        await service.heartbeat("p1", ws)
        service.sessions[ROOM_KEY]["members"]["p1"]["ice_refresh_at"] -= 10_000  # e.g. a missed refresh
        await service.heartbeat("p1", ws)
        sent = refreshes(ws)
        assert len(sent) == 1 and sent[0]["ice_expires_at"] > clock["wall"]

    asyncio.run(scenario())


def test_only_the_member_whose_own_socket_pings_is_refreshed():
    async def scenario():
        service, clock = build(ttl=600)
        first, second = Socket(), Socket()
        await join(service, "p1", first)
        await join(service, "p2", second)
        advance(clock, 80)
        await service.heartbeat("p2", second)  # p2 keeps pinging; p1 stays silent (e.g. disconnected)
        advance(clock, 400)
        await service.heartbeat("p2", second)
        assert len(refreshes(second)) == 1
        assert refreshes(first) == []
        assert "p2" not in str(refreshes(first))

    asyncio.run(scenario())


def test_reconnect_on_a_new_socket_gets_fresh_credentials_and_the_old_socket_gets_nothing():
    async def scenario():
        service, clock = build(ttl=600)
        old_ws, new_ws = Socket(), Socket()
        old_join = await join(service, "p1", old_ws)
        advance(clock, 300)
        new_join = await join(service, "p1", new_ws)
        assert new_join["ice_expires_at"] == int(START) + 300 + 600
        assert turn_entry(new_join)["username"] != turn_entry(old_join)["username"]
        for _ in range(8):  # 480 s of pings (stale cleanup removes members silent for 90 s)
            advance(clock, 60)
            await service.heartbeat("p1", old_ws)
            await service.heartbeat("p1", new_ws)
        assert refreshes(old_ws) == []  # the replaced socket is never refreshed
        assert len(refreshes(new_ws)) == 1  # due 480 s after the new socket's own credential

    asyncio.run(scenario())


def test_rejoin_on_the_same_socket_issues_a_fresh_credential():
    async def scenario():
        service, clock = build(ttl=600)
        ws = Socket()
        first = await join(service, "p1", ws)
        advance(clock, 200)
        again = await join(service, "p1", ws)
        assert again["ice_expires_at"] == int(START) + 200 + 600
        assert service.sessions[ROOM_KEY]["members"]["p1"]["ice_refresh_at"] == int(START) + 200 + 600 - 120
        assert turn_entry(again)["username"] != turn_entry(first)["username"]

    asyncio.run(scenario())


def test_client_refresh_requests_are_validated_and_limited():
    async def scenario():
        service, clock = build(ttl=600)
        ws, other = Socket(), Socket()
        joined = await join(service, "p1", ws)
        session_id = joined["session_id"]
        await service.handle("p1", ws, {"type": "voice_ice_refresh", "session_id": "stale-session"})
        assert ws.latest("voice_error")["message"] == "Invalid or expired voice session"
        await service.handle("p1", ws, {"type": "voice_ice_refresh", "session_id": session_id, "extra": 1})
        assert ws.latest("voice_error")["message"] == "Invalid voice refresh request"
        await service.handle("p2", other, {"type": "voice_ice_refresh", "session_id": session_id})
        assert other.latest("voice_error")["message"] == "Invalid or expired voice session"  # not a member
        await service.handle("p1", ws, {"type": "voice_ice_refresh", "session_id": session_id})
        assert refreshes(ws) == []  # a credential was issued less than ICE_REFRESH_MIN_INTERVAL_SECONDS ago
        advance(clock, ICE_REFRESH_MIN_INTERVAL_SECONDS)
        await service.handle("p1", ws, {"type": "voice_ice_refresh", "session_id": session_id})
        await service.handle("p1", ws, {"type": "voice_ice_refresh", "session_id": session_id})
        assert len(refreshes(ws)) == 1
        assert refreshes(ws)[0]["ice_expires_at"] == int(START) + ICE_REFRESH_MIN_INTERVAL_SECONDS + 600

    asyncio.run(scenario())


def test_failed_send_to_a_closed_socket_is_ignored():
    async def scenario():
        service, clock = build(ttl=600)
        ws = Socket()
        await join(service, "p1", ws)

        async def broken(message):
            raise RuntimeError("socket closed")

        ws.send_json = broken
        advance(clock, 85)
        await service.heartbeat("p1", ws)
        service.sessions[ROOM_KEY]["members"]["p1"]["ice_refresh_at"] = 0
        await service.heartbeat("p1", ws)  # must not raise

    asyncio.run(scenario())


def test_turn_disabled_keeps_stun_only_payloads_and_never_refreshes():
    async def scenario():
        service, clock = build(turn=False)
        ws = Socket()
        joined = await join(service, "p1", ws)
        assert joined["ice_servers"] == [{"urls": ["stun:voice.test:3478"]}]
        assert "ice_expires_at" not in joined and "ice_expires_in" not in joined
        assert "ice_refresh_at" not in service.sessions[ROOM_KEY]["members"]["p1"]
        for _ in range(5):
            advance(clock, 80)
            await service.heartbeat("p1", ws)
        await service.handle("p1", ws, {"type": "voice_ice_refresh", "session_id": joined["session_id"]})
        assert refreshes(ws) == []
        assert not [m for m in ws.messages if m.get("type") == "voice_error"]

    asyncio.run(scenario())


def test_other_members_never_see_credential_timing():
    async def scenario():
        service, _ = build(ttl=600)
        first, second = Socket(), Socket()
        await join(service, "p1", first)
        await join(service, "p2", second)
        private = {"ice_expires_at", "ice_refresh_at", "ice_issued_at", "ice_servers", "username", "credential"}

        def keys(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    yield key
                    yield from keys(item)
            elif isinstance(value, list):
                for item in value:
                    yield from keys(item)

        shared = [m for m in first.messages + second.messages if m.get("type") in ("voice_presence", "voice_peer_joined")]
        assert shared
        for message in shared:
            assert not private & set(keys(message))

    asyncio.run(scenario())


def test_ice_expires_in_is_the_remaining_lifetime_whatever_the_absolute_clock():
    service, clock = build(ttl=600)
    member = {}
    service._ice_servers(member)
    advance(clock, 250)
    assert service._ice_expiry_field(member) == {"ice_expires_at": int(START) + 600, "ice_expires_in": 350}
    advance(clock, 10_000)
    assert service._ice_expiry_field(member)["ice_expires_in"] == 0  # never negative

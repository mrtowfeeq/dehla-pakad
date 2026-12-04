"""Protocol limits proposed for v1.2.1 deployment: Uvicorn ``--ws-max-size 65536`` (and the existing
``--ws-max-queue 32``), tested with a real Uvicorn server and a real WebSocket client on 127.0.0.1.

Every legitimate client message fits easily: the largest is a voice offer, which voice.py refuses above
MAX_SIGNAL_BYTES (16 KiB, measured with every non-ASCII character escaped, so its UTF-8 form is never larger);
chat inputs are limited to 300 characters; the authentication message carries one session token (a few KiB).
Anything above 64 KiB is refused by the protocol layer itself (close 1009) before the application sees it."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

uvicorn = pytest.importorskip("uvicorn")
websockets = pytest.importorskip("websockets")

from fastapi import FastAPI, WebSocket, WebSocketDisconnect  # noqa: E402

import voice  # noqa: E402
from ws_connection import MAX_INBOUND_MESSAGE_CHARS, MessageTooLarge, receive_limited  # noqa: E402

WS_MAX_SIZE = 65536  # the proposed --ws-max-size
WS_MAX_QUEUE = 32    # Uvicorn's default --ws-max-queue, made explicit in the proposed configuration


def echo_app(delay=0.0):
    app = FastAPI()

    @app.websocket("/ws")
    async def endpoint(ws: WebSocket):
        await ws.accept()
        try:
            while True:
                try:
                    msg = await receive_limited(ws)
                except MessageTooLarge:
                    await ws.close(code=1009)
                    return
                if delay:
                    await asyncio.sleep(delay)
                await ws.send_text(json.dumps({"type": "ok", "n": msg.get("n"), "kind": msg.get("type")}))
        except WebSocketDisconnect:
            return

    return app


async def serve(app):
    config = uvicorn.Config(app, host="127.0.0.1", port=0, ws="websockets", ws_max_size=WS_MAX_SIZE,
                            ws_max_queue=WS_MAX_QUEUE, lifespan="off", log_level="warning")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    task = asyncio.create_task(server.serve())
    for _ in range(500):
        if server.started:
            break
        await asyncio.sleep(0.01)
    assert server.started
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, task, f"ws://127.0.0.1:{port}/ws"


async def stop(server, task):
    server.should_exit = True
    await asyncio.wait_for(task, 10)


def run(coro):
    return asyncio.run(coro)


def largest_voice_offer():
    """The largest offer voice.py accepts: SDP lines (CRLF, each escaped to 4 characters in JSON) up to the
    16 KiB signal limit, then the UTF-8 text a browser sends (JSON.stringify keeps non-ASCII unescaped)."""
    msg = {"type": "voice_offer", "session_id": "s" * 40, "to_peer_id": "p" * 80, "connection_id": "c" * 170,
           "signal_id": "x" * 80, "created_at_ms": 1764800000000,
           "description": {"type": "offer", "sdp": ""}}
    line = "a=candidate:1 1 udp 2122260223 192.0.2.1 50000 typ host generation 0 network-id 1 ü\r\n"
    while True:
        candidate = {**msg, "description": {"type": "offer", "sdp": msg["description"]["sdp"] + line}}
        if len(candidate["description"]["sdp"]) > voice.MAX_SDP_CHARS or len(
                json.dumps(candidate, separators=(",", ":"), ensure_ascii=True)) > voice.MAX_SIGNAL_BYTES:
            return msg
        msg = candidate


def test_every_legitimate_message_is_accepted_under_the_proposed_limit():
    async def case():
        server, task, url = await serve(echo_app())
        try:
            offer = largest_voice_offer()
            messages = [
                {"type": "auth", "token": "e" * 8192},  # a session token several times larger than usual
                {"type": "game_action", "game_id": "g" * 36, "action": "play", "card": "10H", "n": 1},
                {"type": "private_lobby_chat", "room_code": "ROOM01", "text": "😀" * 300},  # 300 x 4 bytes
                {"type": "chat", "room_code": "ROOM01", "text": "ā" * 300},
                offer,
                {"type": "voice_ice_candidate", "candidate": {"candidate": "c" * voice.MAX_CANDIDATE_CHARS}},
                {"type": "ping"},
            ]
            sizes = [len(json.dumps(m, separators=(",", ":"), ensure_ascii=False).encode()) for m in messages]
            assert max(sizes) <= voice.MAX_SIGNAL_BYTES + 1024 < WS_MAX_SIZE // 3
            async with websockets.connect(url, max_size=None) as client:
                for message in messages:
                    await client.send(json.dumps(message, separators=(",", ":"), ensure_ascii=False))
                    reply = json.loads(await asyncio.wait_for(client.recv(), 5))
                    assert reply["kind"] == message["type"]
        finally:
            await stop(server, task)

    run(case())


def test_a_message_over_the_limit_is_refused_by_the_protocol_with_1009():
    async def case():
        server, task, url = await serve(echo_app())
        try:
            # Just under the limit: accepted by the protocol and by the application check.
            async with websockets.connect(url, max_size=None) as client:
                text = json.dumps({"type": "chat", "pad": "a" * (WS_MAX_SIZE - 100)})
                assert len(text.encode()) <= WS_MAX_SIZE and len(text) <= MAX_INBOUND_MESSAGE_CHARS
                await client.send(text)
                assert json.loads(await asyncio.wait_for(client.recv(), 5))["kind"] == "chat"
            # Over the limit in bytes: closed by the protocol layer (1009) before the application reads it.
            for pad in ("a" * (WS_MAX_SIZE + 10), "é" * (MAX_INBOUND_MESSAGE_CHARS // 2 + 10)):
                async with websockets.connect(url, max_size=None) as client:
                    await client.send(json.dumps({"type": "chat", "pad": pad}, ensure_ascii=False))
                    with pytest.raises(websockets.ConnectionClosed) as closed:
                        await asyncio.wait_for(client.recv(), 5)
                    assert closed.value.rcvd is not None and closed.value.rcvd.code == 1009
        finally:
            await stop(server, task)

    run(case())


def test_a_burst_beyond_the_protocol_queue_is_slowed_never_dropped_or_reordered():
    async def case():
        server, task, url = await serve(echo_app(delay=0.002))
        try:
            async with websockets.connect(url, max_size=None) as client:
                count = WS_MAX_QUEUE * 6
                for n in range(count):  # far more than the protocol queue holds while the server is busy
                    await client.send(json.dumps({"type": "voice_ice_candidate", "n": n}))
                received = [json.loads(await asyncio.wait_for(client.recv(), 10))["n"] for _ in range(count)]
                assert received == list(range(count))
        finally:
            await stop(server, task)

    run(case())

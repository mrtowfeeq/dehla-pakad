"""Shared first-message authentication helpers for local WebSocket clients."""

import json


async def authenticate_socket(ws, token):
    await ws.send(json.dumps({"type": "auth", "token": token}))
    return ws


def deal_complete(message):
    """The reply a real client sends once it has shown the deal, for a game_state message that waits for it
    (turn_phase "dealing"); None for any other message."""
    if message.get("type") != "game_state" or message.get("turn_phase") != "dealing":
        return None
    return json.dumps({"type": "deal_complete", "game_id": message["game_id"], "round": message["state"]["round_no"]})


async def connect_authenticated(url, token):
    import websockets

    return await authenticate_socket(await websockets.connect(url), token)

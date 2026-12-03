"""Administrative match supervision (v1.2.0 Phase 2): grants for private cards and admin voice, the private
hands message and the read-only inspection view.

Security rules kept here:
- A grant belongs to one administrator, one match and one admin spectator session (the WebSocket that
  joined, and the session id issued for that join). Anything else (another socket, a reconnection, another
  match) does not match it, so nothing is restored silently.
- One grant of each kind per administrator: granting another match ends the previous one.
- The private hands message holds only the cards each seat already holds. The undealt deck and the deal
  order are never read. It is sent only to the socket the grant is bound to, never stored or logged.
"""
import secrets

KINDS = ("cards", "voice")
EVENT_FIELDS = {"card", "suit", "bid", "declare", "forfeit", "bot", "stage", "cards_each", "winner",
                "number", "contract", "hath_band", "trump", "turn_id"}
EVENT_LIMIT = 40


def new_session_id():
    return secrets.token_urlsafe(18)


class PrivilegedGrants:
    """In memory only: a restart ends every grant (an administrator confirms again)."""

    def __init__(self):
        self.grants = {}  # (kind, uid) -> {"game_id", "ws", "session_id"}

    def set(self, kind, uid, game_id, ws, session_id):
        assert kind in KINDS
        self.grants[(kind, uid)] = {"game_id": game_id, "ws": ws, "session_id": session_id}

    def get(self, kind, uid):
        return self.grants.get((kind, uid))

    def pop(self, kind, uid):
        return self.grants.pop((kind, uid), None)

    def active(self, kind, uid, game_id, ws=None):
        grant = self.grants.get((kind, uid))
        return bool(grant and grant["game_id"] == game_id and (ws is None or grant["ws"] is ws))

    def matching(self, *, uid=None, game_id=None, ws=None, kind=None):
        """Every (kind, uid, grant) that fits all the given filters."""
        return [(k, u, g) for (k, u), g in list(self.grants.items())
                if (kind is None or k == kind) and (uid is None or u == uid)
                and (game_id is None or g["game_id"] == game_id) and (ws is None or g["ws"] is ws)]

    def users(self):
        return {uid for (_kind, uid) in self.grants}


def private_hands_message(game, hands, active_seats=None):
    """The message for one card grant: each seat's held cards (sorted), nothing else that is hidden."""
    state = game.get("state") or {}
    return {
        "type": "admin_private_cards", "game_id": game["id"], "seq": state.get("seq"),
        "phase": state.get("phase"), "round_no": state.get("round_no"),
        "hands": [{"seat": seat, "cards": list(cards)} for seat, cards in enumerate(hands)],
        **({"active_seats": list(active_seats)} if active_seats is not None else {}),
    }


def cleared_message(game_id, reason):
    return {"type": "admin_private_cards_cleared", "game_id": game_id, "reason": reason}


def public_event(event):
    """A logged match event with only whitelisted scalar fields (never a hand or the deck)."""
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    safe = {k: v for k, v in data.items() if k in EVENT_FIELDS and (v is None or isinstance(v, (str, int, bool)))}
    seat = event.get("seat")
    return {"type": str(event.get("type") or "")[:40], "seat": seat if isinstance(seat, int) else None,
            "at": event.get("ts"), "data": safe}


def inspection_view(game, spectator, *, hand_counts, ordinary_spectators, admins, voice, events, last_action_at):
    """Read-only supervision of one match: public facts only (no hand, no deck)."""
    players = []
    online = {p.get("seat"): p.get("online") for p in spectator.get("players") or []}
    for player in game.get("players") or []:
        seat = player.get("seat")
        players.append({
            "seat": seat, "team": seat % 2 if isinstance(seat, int) else None,
            "user_id": None if player.get("is_bot") else player.get("user_id"),
            "display_name": player.get("display_name") or player.get("username"),
            "is_bot": bool(player.get("is_bot")), "online": bool(online.get(seat)),
            "cards_left": hand_counts[seat] if isinstance(seat, int) and seat < len(hand_counts) else None,
        })
    return {
        "game_id": game["id"], "room_code": game.get("room_code"), "game_type": spectator.get("game_type"),
        "status": game.get("status"), "is_public": bool(game.get("is_public")),
        "spectators_enabled": bool(game.get("is_public") or game.get("spectators_enabled")),
        "stake": game.get("stake"), "created_at": game.get("created_at"),
        "turn_duration": game.get("turn_duration"), "turn_deadline": game.get("turn_deadline"),
        "turn_phase": game.get("turn_phase", "normal"), "turn_grace_deadline": game.get("turn_grace_deadline"),
        "turn_seat": spectator.get("turn_seat"), "next_round_at": spectator.get("next_round_at"),
        "last_action_at": last_action_at, "server_time": spectator.get("server_time"),
        "players": players, "state": spectator.get("state"),
        "spectators": {"ordinary": ordinary_spectators, "admins": admins},
        "voice": voice, "events": [public_event(e) for e in events][-EVENT_LIMIT:],
        "settlement_status": (game.get("settlement") or {}).get("status"),
    }

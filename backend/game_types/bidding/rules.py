"""Bidding behind the shared GameRules interface (see game_types/base.py)."""
import secrets

# Same module objects as game_service.py (plain imports from the backend folder), so engine.GameError
# raised here is the one the match service catches.
try:
    from game_types.base import GameError, GameRules
    from game_types.bidding import bots
    from game_types.bidding.engine import PUBLIC_TARGET, SEATS, Bidding, legal_cards, longest_suit, sort_hand
except ModuleNotFoundError:  # pragma: no cover - imported as the backend package
    from backend.game_types.base import GameError, GameRules
    from backend.game_types.bidding import bots
    from backend.game_types.bidding.engine import PUBLIC_TARGET, SEATS, Bidding, legal_cards, longest_suit, sort_hand

BID_SECONDS = 15           # a bidding turn: no extra time
TRUMP_CHOICE_SECONDS = 15  # the bidder choosing trump: no extra time
PUBLIC_TURN_DURATION = 15  # a card turn at a public table (private tables: the host's choice)


def _valid_seat(seat):
    return seat if isinstance(seat, int) and not isinstance(seat, bool) and seat in range(SEATS) else None


class BiddingRules(GameRules):
    game_type = "bidding"
    waits_for_deal_at_round_start = True  # the first bidding turn waits until the deal has been shown
    exit_forfeits = True

    def seat_count(self):
        return SEATS

    def public_turn_duration(self):
        return PUBLIC_TURN_DURATION

    def new_state(self, room):
        target = PUBLIC_TARGET if room.get("is_public") else room["target"]
        return Bidding.new(target=target).s  # the first dealer is chosen at random

    def view(self, state, seat):
        return Bidding(state).view(seat)

    def turn_seat(self, game):
        state = game.get("state") or {}
        phase = state.get("phase")
        if phase == "bidding":
            return _valid_seat(state.get("bid_turn"))
        if phase == "trump_choice":
            return _valid_seat(state.get("bidder"))
        if phase == "playing":
            return _valid_seat(state.get("turn"))
        return None

    # ---------- actions ----------
    def apply(self, game, seat, action, msg):
        if game.get("turn_phase") == "dealing" and action in ("bid", "skip", "call_trump", "choose_trump", "play"):
            raise GameError("Cards are still being dealt")
        m = Bidding(game["state"])
        if action == "bid":
            value = msg.get("bid")
            m.bid(seat, value)
            return {"bid": value}, False
        if action == "skip":
            m.skip(seat)
            return {}, False
        if action == "call_trump":
            m.call_trump(seat)
            return {}, False
        if action == "choose_trump":
            m.choose_trump(seat, str(msg.get("suit", "")))
            return {"suit": game["state"]["trump"]}, False
        if action == "play":
            card = str(msg.get("card", ""))
            m.play(seat, card)
            return {"card": card}, False
        if action == "forfeit":
            m.forfeit(seat)
            return {}, False
        raise GameError("Unknown action")

    def timeout_action(self, game, seat):
        """Bidding: skip (the dealer's automatic 5 stands when nobody bid). Choosing trump: the bidder's
        longest suit. Playing: a random allowed card. Trump is never called automatically."""
        s = game["state"]
        phase = s.get("phase")
        if phase == "bidding":
            return "skip", {}
        if phase == "trump_choice":
            return "choose_trump", {"suit": longest_suit(s["hands"][seat])}
        if phase == "playing":
            allowed = legal_cards(s, seat)
            if not allowed:
                raise GameError("No allowed card is available for the timed-out turn")
            return "play", {"card": secrets.SystemRandom().choice(allowed)}
        raise GameError("No default action for this phase")

    def forfeit(self, state, seat):
        Bidding(state).forfeit(seat)

    def cancel(self, state, seat):
        raise GameError("A Bidding match is never cancelled: the exiting player's team forfeits")

    def admin_void(self, state):
        Bidding(state).admin_void()  # only an administrator: Exit Match still forfeits

    def admin_hands(self, state):
        hands = state.get("hands") if isinstance(state.get("hands"), list) else []
        active = [s for s in (state.get("active_seats") or []) if isinstance(s, int)]
        return [sort_hand(list(h)) if isinstance(h, list) else [] for h in hands[:SEATS]], active

    def next_round(self, state):
        Bidding(state).next_round()
        return True

    def turn_seconds(self, game, card_duration):
        phase = (game.get("state") or {}).get("phase")
        if phase == "bidding":
            return BID_SECONDS
        if phase == "trump_choice":
            return TRUMP_CHOICE_SECONDS
        return card_duration

    def has_grace(self, game):
        return (game.get("state") or {}).get("phase") == "playing"

    # ---------- bots: they see only their own seat's view ----------
    def bot_turn(self, game):
        bot_seats = {p["seat"] for p in game["players"] if p.get("is_bot")}
        if not bot_seats or game.get("turn_phase") == "dealing":
            return None
        seat = self.turn_seat(game)
        if seat not in bot_seats:
            return None
        phase = game["state"]["phase"]
        if phase == "bidding":
            return "bid", seat
        if phase == "trump_choice":
            return "choose_trump", seat
        return "play", seat

    def bot_action(self, game, action, seat):
        view = self.view(game["state"], seat)
        if action == "bid":
            value = bots.choose_bid(view)
            return {"bid": value} if value else {"skip": True}
        if action == "choose_trump":
            return {"suit": bots.choose_trump(view)}
        if bots.should_call_trump(view):
            return {"call_trump": True}
        return {"card": bots.choose_card(view)}

    def bot_apply(self, game, seat, action, data):
        """A bot's decision as an ordinary action (bid or skip; call trump or play)."""
        if action == "bid" and data.get("skip"):
            return "skip", self.apply(game, seat, "skip", {})
        if action == "play" and data.get("call_trump"):
            return "call_trump", self.apply(game, seat, "call_trump", {})
        return action, self.apply(game, seat, action, data)

    def bot_delay(self, state):
        if state["phase"] == "playing" and not state["trick"] and state["tricks"]:
            return 1.9  # let the finished trick be collected first
        return 1.2 if state["phase"] in ("bidding", "trump_choice") else 0.9

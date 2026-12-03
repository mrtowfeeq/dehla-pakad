"""Dehla Pakad's rules behind the shared GameRules interface.

A thin adapter: the rules themselves stay in engine.py and bots.py, unchanged. The logic below was moved
here from game_service.py as it was, so the match service can run more than one game.
"""

# Same module objects as game_service.py (plain imports from the backend folder), so engine.GameError
# raised here is the one the match service catches.
try:
    import bots
    from engine import GameError, Match, legal_cards, sort_hand
    from game_types.base import GameRules
except ModuleNotFoundError:  # pragma: no cover - imported as the backend package
    from backend import bots
    from backend.engine import GameError, Match, legal_cards, sort_hand
    from backend.game_types.base import GameRules

SEATS = 4
PUBLIC_TURN_DURATION = 30


def _valid_seat(seat):
    return seat if isinstance(seat, int) and not isinstance(seat, bool) and seat in range(SEATS) else None


class DehlaPakadRules(GameRules):
    game_type = "dehla_pakad"
    counts_round_wins = True

    def seat_count(self):
        return SEATS

    def public_turn_duration(self):
        return PUBLIC_TURN_DURATION

    def new_state(self, room):
        return Match.new(dealer=room["dealer_seat"], target=room["target"]).s

    def view(self, state, seat):
        return Match(state).view(seat)

    # ---------- whose turn ----------
    @staticmethod
    def _decision_seat(game, team, preferred):
        """The seat that owns a team decision's timer: a human who can actually answer the prompt.

        Either teammate may decide; the trick winner is preferred, but a bot seat is skipped when its
        partner is human because bots only decide for all-bot teams.
        """
        if team not in (0, 1) or isinstance(team, bool):
            return None
        seats = [team, team + 2]
        if preferred in seats:
            seats.sort(key=lambda s: s != preferred)
        bot_seats = {p.get("seat") for p in game.get("players", ()) if p.get("is_bot")}
        return next((s for s in seats if s not in bot_seats), seats[0])

    def turn_seat(self, game):
        state = game.get("state") or {}
        phase = state.get("phase")
        if phase not in ("trump_select", "playing", "koth_decision", "gs_decision"):
            return None
        if phase == "trump_select":
            return _valid_seat(state.get("trump_selector"))
        if phase == "koth_decision":
            return self._decision_seat(game, state.get("koth_decision"), _valid_seat(state.get("turn")))
        if phase == "gs_decision":
            return self._decision_seat(game, state.get("gs_eligible"), _valid_seat(state.get("turn")))
        return _valid_seat(state.get("turn"))

    # ---------- actions ----------
    def apply(self, game, seat, action, msg):
        m = Match(game["state"])
        deal_wait = False
        if action == "select_trump":
            m.select_trump(seat, str(msg.get("suit", "")))
            deal_wait = True
        elif action == "play":
            if game.get("turn_phase") == "dealing":
                raise GameError("Cards are still being dealt")
            m.play(seat, str(msg.get("card", "")))
        elif action == "koth":
            m.koth_decide(seat, bool(msg.get("declare")))
        elif action == "grand_slam":
            m.grand_slam_decide(seat, bool(msg.get("declare")))
        elif action == "forfeit":
            m.forfeit(seat)
        else:
            raise GameError("Unknown action")
        return {k: msg.get(k) for k in ("suit", "card", "declare") if k in msg}, deal_wait

    def timeout_action(self, game, seat):
        # Approved rule: an expired turn plays the first legal card; an expired selection or declaration takes
        # the default choice. Trump: the selector's strongest suit among their first five cards. Koth and
        # Grand Slam: decline.
        s = game["state"]
        phase = s.get("phase")
        if phase == "playing":
            candidates = legal_cards(s["hands"][seat], s["trick"])
            if not candidates:
                raise GameError("No legal card is available for the timed-out turn")
            return "play", {"card": candidates[0]}
        if phase == "trump_select":
            return "select_trump", {"suit": bots.choose_trump(s["hands"][seat])}
        if phase == "koth_decision":
            return "koth", {"declare": False}
        if phase == "gs_decision":
            return "grand_slam", {"declare": False}
        raise GameError("No default action for this phase")

    def forfeit(self, state, seat):
        Match(state).forfeit(seat)

    def cancel(self, state, seat):
        Match(state).cancel(seat)

    def admin_void(self, state):
        Match(state).admin_void()

    def admin_hands(self, state):
        hands = state.get("hands") if isinstance(state.get("hands"), list) else []
        return [sort_hand(list(h)) if isinstance(h, list) else [] for h in hands[:4]], None

    def next_round(self, state):
        Match(state).next_round()
        return False  # the selector's timer starts at once; the deal wait follows the trump choice

    # ---------- bots ----------
    def bot_turn(self, game):
        s = game["state"]
        bot_seats = {p["seat"] for p in game["players"] if p.get("is_bot")}
        if not bot_seats or game.get("turn_phase") == "dealing":
            return None  # kicked again when the first turn starts
        team_is_bots = lambda t: {t, t + 2} <= bot_seats  # noqa: E731
        if s["phase"] == "trump_select" and s["trump_selector"] in bot_seats:
            return "select_trump", s["trump_selector"]
        if s["phase"] == "playing" and s["turn"] in bot_seats:
            return "play", s["turn"]
        if s["phase"] == "koth_decision" and team_is_bots(s["koth_decision"]):
            return "koth", s["koth_decision"]
        if s["phase"] == "gs_decision" and team_is_bots(s["gs_eligible"]):
            return "grand_slam", s["gs_eligible"]
        return None

    def bot_action(self, game, action, seat):
        s = game["state"]
        if action == "select_trump":
            return {"suit": bots.choose_trump(s["hands"][seat])}
        if action == "play":
            return {"card": bots.choose_card(s, seat)}
        if action == "koth":
            return {"declare": bots.decide_koth(s, seat)}
        return {"declare": bots.decide_grand_slam(s, seat)}

    def bot_delay(self, state):
        # Pace bots to the table: let clients finish the selector's deal / trick-collection animations
        # first. The first lead needs no pause for the deal: its turn only starts after it.
        if state["phase"] == "trump_select":
            return 4.5
        if state["phase"] == "playing" and not state["trick"] and state["tricks"]:
            return 1.9
        return 0.9

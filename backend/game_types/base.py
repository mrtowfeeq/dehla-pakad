"""The interface between the shared match service (game_service.GameService) and one game's rules.

The match service owns everything shared: the per-match lock, saving and reloading, turn timers and their
grace period, the wait for the deal animation, bots' pacing, broadcasting and settlement. A game's rules
own its state: how a match starts, which actions exist, whose turn it is, what each seat may see, what
happens when a turn expires and how a bot plays. The state is a plain dict, saved as the game's "state".

Every method that changes the state raises ``GameError`` (from engine.py) for a refused action and leaves
the state unchanged in that case.
"""

# Same module objects as game_service.py (plain imports from the backend folder), so engine.GameError
# raised here is the one the match service catches.
try:
    from engine import GameError
except ModuleNotFoundError:  # pragma: no cover - imported as the backend package
    from backend.engine import GameError


class GameRules:
    game_type = None
    # The turn after the cards of a new round are dealt waits until every human has seen the deal (at most
    # DEAL_CONFIRM_LIMIT). Dehla Pakad waits after trump is chosen instead (apply returns deal_wait=True).
    waits_for_deal_at_round_start = False
    # Round wins are counted in the player's statistics (Dehla Pakad's "stats.<type>_wins").
    counts_round_wins = False
    # Exit Match makes the exiting player's team forfeit (instead of cancelling the match for everyone).
    exit_forfeits = False

    def new_state(self, room):
        raise NotImplementedError

    def team_of(self, seat):
        return seat % 2

    def seat_count(self):
        raise NotImplementedError

    def view(self, state, seat):
        """What one seat may see (None: no seat). Never another player's hidden cards."""
        raise NotImplementedError

    def turn_seat(self, game):
        """The seat whose timer runs now, or None."""
        raise NotImplementedError

    def apply(self, game, seat, action, msg):
        """Apply a player's action. Returns (public data to log, whether the turn now waits for the deal)."""
        raise NotImplementedError

    def timeout_action(self, game, seat):
        """The action taken for ``seat`` when its turn expires: (action, data) for apply()."""
        raise NotImplementedError

    def forfeit(self, state, seat):
        """``seat``'s team forfeits the match."""
        raise NotImplementedError

    def cancel(self, state, seat):
        """Exit Match for a game that cancels (exit_forfeits False)."""
        raise NotImplementedError

    def admin_void(self, state):
        """An administrator ends the match for everybody, in every game: no winner and no forfeit."""
        raise NotImplementedError

    def admin_hands(self, state):
        """For an administrator's private-card view: every seat's held cards, sorted. Only cards already
        dealt to a seat; never the undealt deck or the deal order. Returns (hands, active_seats or None)."""
        raise NotImplementedError

    def next_round(self, state):
        """Deal the next round. Returns whether its first turn waits for the deal."""
        raise NotImplementedError

    def turn_seconds(self, game, card_duration):
        """Length of the current turn. ``card_duration`` is the table's configured turn length."""
        return card_duration

    def has_grace(self, game):
        """Whether the current turn gets the extra grace seconds when its timer ends."""
        return True

    def public_turn_duration(self):
        raise NotImplementedError

    def bot_turn(self, game):
        """(action, seat) a bot must take now, or None."""
        raise NotImplementedError

    def bot_action(self, game, action, seat):
        """The data for a bot's action (see apply). Uses only what the bot's seat may see."""
        raise NotImplementedError

    def bot_apply(self, game, seat, action, data):
        """Apply a bot's decision. Returns (the action taken, apply()'s result)."""
        return action, self.apply(game, seat, action, data)

    def bot_delay(self, state):
        return 0.9


__all__ = ["GameError", "GameRules"]

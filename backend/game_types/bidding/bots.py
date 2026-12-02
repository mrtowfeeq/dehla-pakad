"""Bidding bots. A bot decides from ``Bidding.view(seat)`` only: its own hand plus what every player at the
table can see (bids, trump, the cards played). It is never given the saved state, so it cannot see another
player's cards or the order of the deck."""
# Same module objects as game_service.py (plain imports from the backend folder), so engine.GameError
# raised here is the one the match service catches.
try:
    from game_types.bidding.engine import RANK_VALUE, SUITS, longest_suit, rank, suit, team_of, trick_winner
except ModuleNotFoundError:  # pragma: no cover - imported as the backend package
    from backend.game_types.bidding.engine import RANK_VALUE, SUITS, longest_suit, rank, suit, team_of, trick_winner


def _value(card):
    return RANK_VALUE[rank(card)]


def _lowest(cards):
    return min(cards, key=lambda c: (_value(c), SUITS.index(suit(c))))


def _highest(cards):
    return max(cards, key=lambda c: (_value(c), -SUITS.index(suit(c))))


def estimate_tricks(hand):
    """A rough count of the tricks this hand can win: high cards, plus long suits."""
    count = 0.0
    for s in SUITS:
        cards = sorted((_value(c) for c in hand if suit(c) == s), reverse=True)
        top = RANK_VALUE["A"]
        for i, value in enumerate(cards):
            if value >= top - i:  # an unbroken run from the ace: A, A-K, A-K-Q ...
                count += 1
            elif value == RANK_VALUE["K"] and len(cards) >= 2:
                count += 0.5
        count += max(0, len(cards) - 4) * 0.5
    return count


def choose_bid(view):
    """A bid of 6, 7 or 8, or None to skip. The team's tricks count together, so a hand need not make the
    whole bid alone; Hath Band needs every trick alone."""
    allowed = sorted(view.get("can_bid") or [])
    if not allowed:
        return None
    own = estimate_tricks(view["hand"])
    if own >= 7.5 and 8 in allowed:
        return 8
    team_estimate = own + 2.5  # the two teammates' share, unseen
    affordable = [bid for bid in allowed if bid < 8 and team_estimate >= bid + 0.5]
    return affordable[0] if affordable else None  # the lowest bid that beats the current one


def choose_trump(view):
    """The bidder's longest suit, ties by its highest cards."""
    return longest_suit(view["hand"])


def _winning(view):
    trick = view["trick"]
    if not trick:
        return None
    return trick_winner(trick, view.get("trump"))


def should_call_trump(view):
    """Call only for the bidder's team, and only when an opponent is winning the trick: the bidder chooses the
    suit, which helps the bidder's side."""
    if not view.get("can_call_trump"):
        return False
    me, bidder = view["my_seat"], view["bidder"]
    winner = _winning(view)
    return team_of(me) == team_of(bidder) and winner is not None and team_of(winner) != team_of(me)


def choose_card(view):
    legal = view["legal"]
    if len(legal) == 1:
        return legal[0]
    trick = view["trick"]
    me = view["my_seat"]
    if not trick:
        return _highest(legal)  # lead strongly
    winner = _winning(view)
    if team_of(winner) == team_of(me):
        return _lowest(legal)  # a teammate is winning: save high cards
    beating = [c for c in legal if trick_winner(trick + [[me, c]], view.get("trump")) == me]
    return _lowest(beating) if beating else _lowest(legal)

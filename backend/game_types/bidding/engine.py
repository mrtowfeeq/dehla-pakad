"""Bidding: the authoritative six-player engine. The rules are docs/bidding-rules.md (approved v1.1).

Seats 0..5 go anti-clockwise: "the player to X's right" is (X + 1) % 6 and every turn order moves that way.
Teams alternate: team 0 = seats 0, 2, 4 and team 1 = seats 1, 3, 5.

The state is a plain dict, saved with the game and restored after a restart. Only Bidding.view() may hand
cards to a client, and it shows a seat its own hand only. A refused action raises GameError and leaves the
state unchanged: every check is made before anything is written.
"""
import secrets

# Same module objects as game_service.py (plain imports from the backend folder), so engine.GameError
# raised here is the one the match service catches.
try:
    from engine import GameError
except ModuleNotFoundError:  # pragma: no cover - imported as the backend package
    from backend.engine import GameError

SEATS = 6
HAND_SIZE = 8
TRICKS = 8
SUITS = ["S", "H", "D", "C"]
RANKS = ["A", "K", "Q", "J", "10", "9", "8", "7", "6", "5", "4", "3"]  # no 2s
RANK_VALUE = {r: 13 - i for i, r in enumerate(RANKS)}
DEALER_BID = 5
BIDS = (6, 7, 8)
HATH_BAND = 8
TARGET_RANGE = (30, 54)
PUBLIC_TARGET = 30


def suit(card):
    return card[-1]


def rank(card):
    return card[:-1]


def team_of(seat):
    return seat % 2


def right_of(seat):
    return (seat + 1) % SEATS


def new_deck():
    return [r + s for s in SUITS for r in RANKS]


def shuffled_deck():
    deck = new_deck()
    secrets.SystemRandom().shuffle(deck)
    return deck


def sort_hand(hand):
    return sorted(hand, key=lambda c: (SUITS.index(suit(c)), -RANK_VALUE[rank(c)]))


def legal_cards(state, seat):
    """Cards ``seat`` may play now: follow the suit led if possible; a player who called trump in this trick
    must play a trump if they have one."""
    hand = state["hands"][seat]
    trick = state["trick"]
    if not trick:
        return list(hand)
    led = suit(trick[0][1])
    follow = [c for c in hand if suit(c) == led]
    if follow:
        return follow
    if state.get("trump") and state.get("trump_caller") == seat and state.get("trump_call_trick") == len(state["tricks"]):
        trumps = [c for c in hand if suit(c) == state["trump"]]
        if trumps:
            return trumps
    return list(hand)


def trick_winner(cards, trump):
    """Highest trump if any card of the trump suit is in the trick (also cards played before trump was
    chosen), otherwise the highest card of the suit led."""
    led = suit(cards[0][1])

    def strength(entry):
        card = entry[1]
        if trump and suit(card) == trump:
            return 2, RANK_VALUE[rank(card)]
        if suit(card) == led:
            return 1, RANK_VALUE[rank(card)]
        return 0, 0

    return max(cards, key=strength)[0]


def longest_suit(hand, rng=None):
    """The suit with the most cards in ``hand``; ties by the highest card, then the next, and so on; a
    remaining tie (or an empty hand) at random."""
    rng = rng or secrets.SystemRandom()
    if not hand:
        return rng.choice(SUITS)

    def key(s):
        ranks = sorted((RANK_VALUE[rank(c)] for c in hand if suit(c) == s), reverse=True)
        return len(ranks), ranks

    best = max(key(s) for s in SUITS)
    return rng.choice([s for s in SUITS if key(s) == best])


class Bidding:
    def __init__(self, state):
        self.s = state

    # ---------- match lifecycle ----------
    @classmethod
    def new(cls, target, dealer=None, deck=None):
        if not isinstance(target, int) or isinstance(target, bool) or not TARGET_RANGE[0] <= target <= TARGET_RANGE[1]:
            raise GameError(f"The target lead must be from {TARGET_RANGE[0]} to {TARGET_RANGE[1]} points")
        if dealer is None:
            dealer = secrets.randbelow(SEATS)  # the first dealer is chosen at random
        if dealer not in range(SEATS):
            raise GameError("Invalid dealer")
        m = cls({"target": target, "scores": [0, 0], "dealer": dealer, "round_no": 0, "rounds": [],
                 "winner_team": None, "forfeited_by": None, "seq": 0, "events": []})
        m.start_round(deck)
        return m

    def start_round(self, deck=None):
        s = self.s
        deck = list(deck) if deck else shuffled_deck()
        if sorted(deck) != sorted(new_deck()):
            raise GameError("The deck must hold the 48 cards without 2s")
        s["round_no"] += 1
        dealer = s["dealer"]
        order = [(dealer + 1 + i) % SEATS for i in range(SEATS)]  # the dealer is dealt last
        hands = [[] for _ in range(SEATS)]
        for i, card in enumerate(deck):
            hands[order[i % SEATS]].append(card)
        s.update(hands=hands, phase="bidding", bids=[], bid_turn=right_of(dealer), high_bid=DEALER_BID,
                 high_bidder=dealer, bidder=None, contract=None, hath_band=False, active_seats=list(range(SEATS)),
                 trump=None, trump_caller=None, trump_call_trick=None, trick=[], tricks=[], last_trick=None,
                 tricks_won=[0, 0], turn=None, result=None, events=[])
        self._event("deal", dealer=dealer, cards_each=HAND_SIZE)

    def next_round(self):
        s = self.s
        if s["phase"] != "round_over":
            raise GameError("The round is not over")
        s["dealer"] = s["result"]["next_dealer"]
        self.start_round()

    def _event(self, kind, **data):
        self.s["seq"] += 1
        self.s["events"].append({"seq": self.s["seq"], "type": kind, **data})

    # ---------- bidding ----------
    def _bidding_turn(self, seat):
        s = self.s
        if s["phase"] != "bidding":
            raise GameError("Bidding is over")
        if seat != s["bid_turn"]:
            raise GameError("It is not your turn to bid")

    def bid(self, seat, value):
        s = self.s
        self._bidding_turn(seat)
        if isinstance(value, bool) or value not in BIDS:
            raise GameError("A bid must be 6, 7 or 8")
        if value <= s["high_bid"]:
            raise GameError("A bid must be higher than the current highest bid")
        s["bids"].append({"seat": seat, "bid": value})
        s["high_bid"], s["high_bidder"] = value, seat
        self._event("bid", seat=seat, bid=value)
        if value == HATH_BAND:
            self._end_bidding()  # a confirmed 8 ends bidding at once
        else:
            self._next_bidder(seat)

    def skip(self, seat):
        """Pass. For the dealer when nobody else bid, this keeps the automatic 5."""
        self._bidding_turn(seat)
        self.s["bids"].append({"seat": seat, "bid": None})
        self._event("skip", seat=seat)
        self._next_bidder(seat)

    def _next_bidder(self, seat):
        s = self.s
        if seat == s["dealer"]:
            self._end_bidding()  # the dealer has the last turn
        else:
            s["bid_turn"] = right_of(seat)

    def _end_bidding(self):
        s = self.s
        bidder, contract = s["high_bidder"], s["high_bid"]
        hath = contract == HATH_BAND
        team = team_of(bidder)
        active = [seat for seat in range(SEATS) if not hath or seat == bidder or team_of(seat) != team]
        s.update(phase="playing", bid_turn=None, bidder=bidder, contract=contract, hath_band=hath,
                 active_seats=active, turn=bidder if hath else right_of(bidder))
        self._event("bidding_over", bidder=bidder, contract=contract, hath_band=hath)

    # ---------- trump ----------
    def can_call_trump(self, seat):
        s = self.s
        if s["phase"] != "playing" or s["hath_band"] or s["trump"] or s["turn"] != seat:
            return False
        if seat == s["bidder"] or not s["trick"]:
            return False
        led = suit(s["trick"][0][1])
        return not any(suit(c) == led for c in s["hands"][seat])

    def call_trump(self, seat):
        s = self.s
        if s["phase"] != "playing" or s["turn"] != seat:
            raise GameError("It is not your turn")
        if s["hath_band"]:
            raise GameError("There is no trump in Hath Band")
        if s["trump"]:
            raise GameError("Trump has already been chosen this round")
        if seat == s["bidder"]:
            raise GameError("The bidder cannot call trump")
        if not self.can_call_trump(seat):
            raise GameError("You can call trump only when you cannot follow the suit led")
        s["phase"] = "trump_choice"
        s["trump_caller"] = seat
        s["trump_call_trick"] = len(s["tricks"])
        self._event("trump_called", seat=seat)

    def choose_trump(self, seat, value):
        s = self.s
        if s["phase"] != "trump_choice":
            raise GameError("Trump has not been called")
        if seat != s["bidder"]:
            raise GameError("Only the bidder chooses trump")
        if value not in SUITS:
            raise GameError("Choose spades, hearts, diamonds or clubs")
        s["trump"] = value
        s["phase"] = "playing"  # the caller's turn continues
        self._event("trump_chosen", seat=seat, suit=value)

    # ---------- card play ----------
    def play(self, seat, card):
        s = self.s
        if s["phase"] != "playing":
            raise GameError("You cannot play a card now")
        if seat != s["turn"]:
            raise GameError("It is not your turn")
        if card not in s["hands"][seat]:
            raise GameError("You do not have that card")
        if card not in legal_cards(s, seat):
            if s.get("trump_caller") == seat and s.get("trump_call_trick") == len(s["tricks"]):
                raise GameError("You called trump, so you must play a trump")
            raise GameError("You must follow the suit led")
        s["hands"][seat].remove(card)
        s["trick"].append([seat, card])
        self._event("play", seat=seat, card=card)
        if len(s["trick"]) == len(s["active_seats"]):
            self._complete_trick()
        else:
            s["turn"] = self._next_active(seat)

    def _next_active(self, seat):
        nxt = right_of(seat)
        while nxt not in self.s["active_seats"]:
            nxt = right_of(nxt)
        return nxt

    def _complete_trick(self):
        s = self.s
        trick = s["trick"]
        winner = trick_winner(trick, s["trump"])
        s["tricks_won"][team_of(winner)] += 1
        s["tricks"].append({"cards": trick, "winner": winner})
        s["last_trick"] = {"cards": trick, "winner": winner}
        s["trick"] = []
        s["turn"] = winner
        self._event("trick", winner=winner, number=len(s["tricks"]))
        team, contract = team_of(s["bidder"]), s["contract"]
        made, against = s["tricks_won"][team], s["tricks_won"][1 - team]
        if s["hath_band"]:
            if against >= 1:
                self._finish(made=False)
            elif made == TRICKS:
                self._finish(made=True)
        elif made >= contract:
            self._finish(made=True)
        elif against >= TRICKS + 1 - contract:
            self._finish(made=False)

    def _finish(self, made):
        s = self.s
        team = team_of(s["bidder"])
        winner = team if made else 1 - team
        points = s["contract"] if made else 2 * s["contract"]
        s["scores"][winner] += points
        dealer = s["dealer"]
        dealer_team = team_of(dealer)
        ahead = s["scores"][dealer_team] > s["scores"][1 - dealer_team]
        next_dealer = right_of(dealer) if ahead else dealer
        s["result"] = {"winner_team": winner, "type": "hath_band" if s["hath_band"] else "normal",
                       "made": made, "points": points, "bid": s["contract"], "bidder": s["bidder"],
                       "dealer": dealer, "next_dealer": next_dealer, "tricks_won": list(s["tricks_won"]),
                       "trump": s["trump"]}
        s["rounds"].append({"round": s["round_no"], **s["result"]})
        s["turn"] = None
        self._event("round_over", **s["result"])
        # The target is a lead: a team wins once its score is at least `target` points above the other's.
        # Only the round's winner gains points, so only its lead can reach the target.
        if s["scores"][winner] - s["scores"][1 - winner] >= s["target"]:
            s["phase"] = "match_over"
            s["winner_team"] = winner
        else:
            s["phase"] = "round_over"

    # ---------- leaving ----------
    def forfeit(self, seat):
        """``seat``'s team forfeits: the other team wins at once. An unfinished round scores nothing."""
        s = self.s
        if s["phase"] in ("match_over", "cancelled"):
            raise GameError("Match is already over")
        if seat not in range(SEATS):
            raise GameError("Invalid seat")
        s["phase"] = "match_over"
        s["winner_team"] = 1 - team_of(seat)
        s["forfeited_by"] = seat
        s["turn"] = None
        s["bid_turn"] = None
        self._event("forfeit", seat=seat)

    def admin_void(self):
        """An administrator ended the match: no points, no winner, nobody forfeits. The unfinished round
        counts for nothing; rounds already completed keep what they gave."""
        s = self.s
        if s["phase"] in ("match_over", "cancelled"):
            raise GameError("Match is already over")
        s["phase"] = "cancelled"
        s["turn"] = None
        s["bid_turn"] = None
        s["admin_cancelled"] = True
        self._event("admin_cancelled")

    # ---------- what one seat may see ----------
    def view(self, seat):
        s = self.s
        own = seat in range(SEATS)
        hand = s["hands"][seat] if own else []
        playing = s["phase"] == "playing" and own and s.get("turn") == seat
        return {
            "game_type": "bidding", "phase": s["phase"], "round_no": s["round_no"], "dealer": s["dealer"],
            "target": s["target"], "scores": list(s["scores"]), "my_seat": seat if own else None,
            "hand": sort_hand(hand), "hand_counts": [len(h) for h in s["hands"]],
            "bids": [dict(b) for b in s["bids"]], "bid_turn": s.get("bid_turn"), "high_bid": s.get("high_bid"),
            "high_bidder": s.get("high_bidder"), "bidder": s.get("bidder"), "contract": s.get("contract"),
            "hath_band": s.get("hath_band"), "active_seats": list(s.get("active_seats") or []),
            "trump": s.get("trump"), "trump_caller": s.get("trump_caller"), "turn": s.get("turn"),
            "trick": [list(t) for t in s["trick"]], "last_trick": s.get("last_trick"),
            "tricks_played": len(s["tricks"]), "tricks_won": list(s["tricks_won"]),
            "legal": sort_hand(legal_cards(s, seat)) if playing else [],
            "can_call_trump": self.can_call_trump(seat) if own else False,
            "can_bid": [b for b in BIDS if b > s["high_bid"]] if s["phase"] == "bidding" and own and s.get("bid_turn") == seat else [],
            "result": s.get("result"), "rounds": [dict(r) for r in s["rounds"]], "winner_team": s.get("winner_team"),
            "forfeited_by": s.get("forfeited_by"), "seq": s["seq"],
        }

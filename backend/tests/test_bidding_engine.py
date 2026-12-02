"""Bidding engine: every rule of docs/bidding-rules.md (approved v1.0), and what each seat may see."""
import copy
import json
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import GameError  # noqa: E402
from game_types.bidding.engine import (  # noqa: E402
    SEATS, Bidding, legal_cards, longest_suit, new_deck, right_of, team_of, trick_winner)


def fresh(dealer=5, target=30):
    return Bidding.new(target=target, dealer=dealer, deck=new_deck())


def refused(fn, *args):
    """The action is refused and changes nothing."""
    state = copy.deepcopy(fn.__self__.s)
    with pytest.raises(GameError):
        fn(*args)
    assert fn.__self__.s == state


def playing(bidder=2, contract=6, hands=None, dealer=5, trump=None):
    """A normal round after bidding: ``bidder`` won with ``contract``; hands are replaced by ``hands``.
    A contract of 5 is always the dealer's (nobody bid higher)."""
    if contract == 5:
        bidder = dealer
    m = fresh(dealer=dealer)
    seat = right_of(dealer)
    while m.s["phase"] == "bidding":
        if seat == bidder and contract > 5:
            m.bid(seat, contract)
        else:
            m.skip(seat)
        seat = right_of(seat)
    assert (m.s["bidder"], m.s["contract"]) == (bidder, contract)
    if hands is not None:
        m.s["hands"] = [list(hands.get(s, [])) for s in range(SEATS)]
    m.s["trump"] = trump
    return m


def play_trick(m, cards):
    """The rest of the current trick: each seat in turn plays the given card, {seat: card}."""
    for _ in range(len(m.s["active_seats"]) - len(m.s["trick"])):
        seat = m.s["turn"]
        m.play(seat, cards[seat])


# ---------------- players, cards and dealing ----------------
def test_a_deal_gives_all_six_players_eight_cards_of_a_48_card_deck_without_twos():
    m = Bidding.new(target=30)
    hands = m.s["hands"]
    cards = [c for h in hands for c in h]
    assert [len(h) for h in hands] == [8] * 6 and len(set(cards)) == 48
    assert not any(c[:-1] == "2" for c in cards) and sorted(cards) == sorted(new_deck())
    assert m.s["phase"] == "bidding" and "deck" not in m.s
    assert [team_of(s) for s in range(6)] == [0, 1, 0, 1, 0, 1]  # teams alternate


def test_the_first_dealer_is_random_and_only_valid_targets_are_accepted():
    assert {Bidding.new(target=30).s["dealer"] for _ in range(200)} == set(range(6))
    for target in (29, 55, "30", True, None):
        with pytest.raises(GameError):
            Bidding.new(target=target)
    assert Bidding.new(target=54).s["target"] == 54


# ---------------- bidding ----------------
def test_bidding_goes_anti_clockwise_from_the_dealers_right_and_the_dealer_bids_last():
    m = fresh(dealer=5)
    assert (m.s["bid_turn"], m.s["high_bid"], m.s["high_bidder"]) == (0, 5, 5)  # the dealer holds 5
    m.bid(0, 6)
    refused(m.bid, 0, 7)  # one turn per player
    refused(m.skip, 2)    # not their turn
    m.skip(1)
    refused(m.bid, 2, 6)  # must be higher
    m.bid(2, 7)           # outbidding a teammate is allowed
    m.skip(3)
    m.skip(4)
    assert m.s["bid_turn"] == 5
    m.skip(5)             # the dealer skips: the highest bid wins
    assert (m.s["phase"], m.s["bidder"], m.s["contract"], m.s["hath_band"]) == ("playing", 2, 7, False)
    assert m.s["turn"] == 3 and m.s["active_seats"] == list(range(6))  # the bidder's right leads


@pytest.mark.parametrize("value", [5, 9, 0, "6", True, None, 6.5])
def test_only_6_7_and_8_are_bids(value):
    refused(fresh().bid, 0, value)


def test_the_dealer_keeps_5_or_raises_it_when_everybody_else_skips():
    for keep in (True, False):
        m = fresh(dealer=1)
        for seat in (2, 3, 4, 5, 0):
            m.skip(seat)
        if keep:
            m.skip(1)
            assert (m.s["bidder"], m.s["contract"]) == (1, 5)
        else:
            m.bid(1, 7)
            assert (m.s["bidder"], m.s["contract"]) == (1, 7)
        assert m.s["turn"] == 2


def test_the_dealer_can_outbid_everyone_on_the_last_turn():
    m = fresh(dealer=3)
    m.bid(4, 6)
    for seat in (5, 0, 1, 2):
        m.skip(seat)
    refused(m.bid, 3, 6)
    m.bid(3, 7)
    assert (m.s["bidder"], m.s["contract"]) == (3, 7)


def test_a_bid_of_8_ends_bidding_at_once_and_starts_hath_band():
    m = fresh(dealer=5)
    m.skip(0)
    m.bid(1, 8)
    s = m.s
    assert (s["phase"], s["bidder"], s["contract"], s["hath_band"]) == ("playing", 1, 8, True)
    assert s["active_seats"] == [0, 1, 2, 4] and s["turn"] == 1  # bidder plus three opponents; bidder leads
    assert [b["seat"] for b in s["bids"]] == [0, 1]  # nobody else got a turn


# ---------------- normal card play ----------------
def test_players_must_follow_suit_and_the_highest_card_of_the_suit_led_wins_without_trump():
    hands = {3: ["5H", "AS"], 4: ["KH", "QS"], 5: ["3H"], 0: ["AH", "KS"], 1: ["4H"], 2: ["6H"]}
    m = playing(bidder=2, hands=hands)
    m.play(3, "5H")
    refused(m.play, 4, "QS")  # has a heart
    play_trick(m, {4: "KH", 5: "3H", 0: "AH", 1: "4H", 2: "6H"})
    assert m.s["last_trick"]["winner"] == 0 and m.s["turn"] == 0  # the winner leads the next trick
    assert m.s["tricks_won"] == [1, 0]


def test_a_round_without_a_trump_call_finishes_without_trump():
    m = playing(contract=5)
    deck = sorted(new_deck())
    m.s["hands"] = [deck[i * 8:(i + 1) * 8] for i in range(6)]
    rng = random.Random(3)
    while m.s["phase"] == "playing":
        seat = m.s["turn"]
        m.play(seat, rng.choice(legal_cards(m.s, seat)))  # nobody ever calls trump
    assert m.s["trump"] is None and m.s["phase"] == "round_over" and m.s["result"]["trump"] is None


# ---------------- calling trump ----------------
def trump_trick():
    """Bidder: seat 2 (team A). Seat 3 leads clubs."""
    hands = {3: ["5C"], 4: ["KS", "3D"], 5: ["5S", "4D"], 0: ["AC"], 1: ["KC"], 2: ["QC", "3S"]}
    m = playing(bidder=2, hands=hands)
    m.play(3, "5C")
    return m


def test_cards_already_played_count_as_trump_once_the_bidder_chooses_their_suit():
    m = trump_trick()
    m.play(4, "KS")  # no clubs, no call yet
    assert not m.can_call_trump(4)  # seat 4 has played
    assert m.can_call_trump(5)
    m.call_trump(5)
    assert m.s["phase"] == "trump_choice" and m.s["turn"] == 5
    refused(m.choose_trump, 5, "S")   # only the bidder chooses
    refused(m.play, 5, "5S")          # play waits for the choice
    refused(m.choose_trump, 2, "X")
    m.choose_trump(2, "S")
    assert (m.s["phase"], m.s["trump"]) == ("playing", "S")
    refused(m.play, 5, "4D")          # the caller must play a trump they hold
    assert legal_cards(m.s, 5) == ["5S"]
    play_trick(m, {5: "5S", 0: "AC", 1: "KC", 2: "QC"})
    assert m.s["last_trick"]["winner"] == 4  # K♠, played before the call, is the highest trump


def test_the_led_suit_can_be_chosen_and_then_every_card_of_it_counts():
    hands = {3: ["AH"], 4: ["3S", "3D"], 5: ["3H"], 0: ["4H"], 1: ["5H"], 2: ["6H"]}
    m = playing(bidder=2, hands=hands)
    m.play(3, "AH")
    m.call_trump(4)
    m.choose_trump(2, "H")
    assert legal_cards(m.s, 4) == ["3S", "3D"]  # no heart to play: any card
    play_trick(m, {4: "3D", 5: "3H", 0: "4H", 1: "5H", 2: "6H"})
    assert m.s["last_trick"]["winner"] == 3  # A♥ wins


def test_who_may_call_trump_and_when():
    m = trump_trick()
    m.play(4, "KS")
    refused(m.call_trump, 0)  # not their turn
    m.s["turn"] = 2
    refused(m.call_trump, 2)  # the bidder never calls
    m.s["turn"] = 5
    m.call_trump(5)
    m.choose_trump(2, "D")
    m.play(5, "4D")
    m.play(0, "AC")
    m.s["hands"][1] = ["9S"]
    refused(m.call_trump, 1)  # once per round
    hands = {3: ["5H"], 4: ["KH"]}
    m = playing(bidder=2, hands=hands)
    refused(m.call_trump, 3)  # leading: no suit led yet
    m.play(3, "5H")
    refused(m.call_trump, 4)  # can follow suit


def test_after_the_call_only_the_caller_must_play_trump_in_that_trick():
    m = trump_trick()
    m.play(4, "3D")
    m.call_trump(5)
    m.choose_trump(2, "S")
    m.play(5, "5S")
    m.s["hands"][0] = ["4S", "9D"]  # no clubs: playing a trump is optional for them
    assert sorted(legal_cards(m.s, 0)) == ["4S", "9D"]
    m.play(0, "9D")
    m.play(1, "KC")
    m.s["hands"][2] = ["QC", "3S"]
    m.play(2, "QC")
    assert m.s["last_trick"]["winner"] == 5
    m.s["hands"][5] = ["7C", "8S"]
    m.s["hands"][0] = ["AH"]
    m.play(5, "7C")
    assert sorted(legal_cards(m.s, 0)) == ["AH"]  # the caller's duty was for that trick only


def test_there_is_no_trump_in_hath_band():
    m = fresh(dealer=5)
    m.bid(0, 8)
    m.s["hands"] = [["AH", "KH"], [], ["3S"], [], ["4S"], ["5S"]]
    m.play(0, "AH")
    assert not m.can_call_trump(1) and m.s["turn"] == 1
    refused(m.call_trump, 1)


# ---------------- end of a round ----------------
def test_a_made_bid_ends_the_round_at_once_and_scores_the_bid():
    m = playing(bidder=2, contract=6, hands={s: [f"{r}H"] for s, r in zip(range(6), "AKQJ98")})
    m.s["tricks_won"] = [5, 2]
    m.s["turn"] = 0
    play_trick(m, {0: "AH", 1: "KH", 2: "QH", 3: "JH", 4: "9H", 5: "8H"})
    r = m.s["result"]
    assert (m.s["phase"], r["made"], r["points"], m.s["scores"]) == ("round_over", True, 6, [6, 0])
    assert m.s["rounds"][-1]["round"] == 1


@pytest.mark.parametrize("contract,against", [(5, 4), (6, 3), (7, 2)])
def test_a_bid_fails_when_the_opponents_win_9_minus_the_bid_and_they_score_twice_the_bid(contract, against):
    # Bidder on team A: seat 2, or for a contract of 5 the dealer, seat 0.
    m = playing(bidder=2, contract=contract, dealer=0, hands={s: [f"{r}H"] for s, r in zip(range(6), "KAQJ98")})
    assert team_of(m.s["bidder"]) == 0
    m.s["tricks_won"] = [0, against - 1]
    m.s["turn"] = 0
    play_trick(m, {0: "KH", 1: "AH", 2: "QH", 3: "JH", 4: "9H", 5: "8H"})
    r = m.s["result"]
    assert (r["made"], r["winner_team"], r["points"], m.s["scores"]) == (False, 1, 2 * contract, [0, 2 * contract])
    assert m.s["phase"] == "round_over"


def test_hath_band_ends_as_soon_as_an_opponent_wins_a_trick_and_scores_16():
    m = fresh(dealer=5)
    m.skip(0)
    m.bid(1, 8)  # team B, seats 3 and 5 sit out
    m.s["hands"] = [["AH"], ["KH", "QH"], ["3H"], ["8S"], ["4H"], ["9S"]]
    m.play(1, "KH")
    refused(m.play, 3, "8S")  # sitting out
    for seat, card in ((2, "3H"), (4, "4H"), (0, "AH")):
        assert m.s["turn"] == seat
        m.play(seat, card)
    r = m.s["result"]
    assert (r["type"], r["made"], r["winner_team"], r["points"]) == ("hath_band", False, 0, 16)
    assert m.s["scores"] == [16, 0] and m.s["phase"] == "round_over"


def test_hath_band_is_won_with_all_eight_tricks_for_8_points():
    m = fresh(dealer=5)
    m.skip(0)
    m.bid(1, 8)
    m.s["tricks_won"] = [0, 7]
    m.s["hands"] = [["3H"], ["AH"], ["4H"], [], ["5H"], []]
    for seat, card in ((1, "AH"), (2, "4H"), (4, "5H"), (0, "3H")):
        m.play(seat, card)
    r = m.s["result"]
    assert (r["made"], r["points"], m.s["scores"]) == (True, 8, [0, 8])


@pytest.mark.parametrize("scores,expected", [([20, 10], 1), ([10, 10], 0), ([5, 20], 0)])
def test_the_deal_passes_right_only_while_the_dealers_team_is_ahead(scores, expected):
    m = playing(contract=5, dealer=0)  # the dealer, seat 0 (team A), plays its 5
    m.s["scores"] = list(scores)
    m.s["scores"][0] -= 5  # the round adds 5 to team A below
    m._finish(made=True)
    assert m.s["result"]["next_dealer"] == expected
    m.next_round()
    assert (m.s["dealer"], m.s["round_no"], m.s["bid_turn"], m.s["phase"]) == (expected, 2, right_of(expected), "bidding")


def test_a_team_wins_when_its_lead_reaches_the_target():
    m = playing(bidder=2, contract=6)  # team A bids 6 and makes it: +6
    m.s["scores"] = [66, 42]
    m._finish(made=True)
    assert (m.s["phase"], m.s["winner_team"], m.s["scores"]) == ("match_over", 0, [72, 42])  # lead 30
    with pytest.raises(GameError):
        m.next_round()


def test_team_b_wins_on_its_lead_too():
    m = playing(bidder=2, contract=6)  # team A fails its 6: team B +12
    m.s["scores"] = [45, 67]
    m._finish(made=False)
    assert (m.s["phase"], m.s["winner_team"], m.s["scores"]) == ("match_over", 1, [45, 79])  # lead 34


@pytest.mark.parametrize("before, made, after", [
    ([24, 12], True, [30, 12]),   # 30 points but a lead of only 18
    ([44, 50], True, [50, 50]),   # equal scores: no lead
    ([54, 31], True, [60, 31]),   # lead 29, one short
])
def test_a_high_score_without_the_target_lead_does_not_end_the_match(before, made, after):
    m = playing(bidder=2, contract=6)
    m.s["scores"] = list(before)
    m._finish(made=made)
    assert (m.s["phase"], m.s["winner_team"], m.s["scores"]) == ("round_over", None, after)


@pytest.mark.parametrize("before, phase", [([69, 22], "round_over"), ([70, 22], "match_over")])
def test_a_target_lead_of_54_needs_a_lead_of_54(before, phase):
    m = playing(bidder=2, contract=6)
    m.s["target"] = 54
    m.s["scores"] = list(before)
    m._finish(made=True)  # +6: leads of 53 and 54
    assert m.s["phase"] == phase


def test_a_forfeit_ends_the_match_for_the_other_team_and_scores_no_unfinished_round():
    m = playing(bidder=2)
    m.forfeit(3)
    assert (m.s["phase"], m.s["winner_team"], m.s["forfeited_by"], m.s["scores"]) == ("match_over", 0, 3, [0, 0])
    assert m.s["rounds"] == []
    refused(m.forfeit, 0)


# ---------------- the automatic trump choice ----------------
def test_the_longest_suit_ties_are_broken_by_the_highest_cards_then_at_random():
    assert longest_suit(["AS", "3S", "KH", "QH", "JH"]) == "H"
    assert longest_suit(["AS", "3S", "KH", "QH"]) == "S"           # equal length: A beats K
    assert longest_suit(["AS", "9S", "AH", "KH"]) == "H"           # A ties A: K beats 9
    picks = {longest_suit(["AS", "AH"], random.Random(seed)) for seed in range(40)}
    assert picks == {"S", "H"}                                      # a full tie: random among them
    assert {longest_suit([], random.Random(seed)) for seed in range(60)} == {"S", "H", "D", "C"}


def test_trick_winner_counts_every_trump_in_the_trick():
    cards = [[3, "5C"], [4, "KS"], [5, "5S"], [0, "AC"]]
    assert trick_winner(cards, None) == 0 and trick_winner(cards, "S") == 4 and trick_winner(cards, "C") == 0


# ---------------- what each seat may see ----------------
def card_strings(view):
    text = json.dumps(view)
    return {card for card in new_deck() if f'"{card}"' in text}


def test_each_seat_sees_only_its_own_hand_and_nobody_sees_another_hand():
    m = Bidding.new(target=30)
    for seat in range(6):
        view = m.view(seat)
        assert set(view["hand"]) == set(m.s["hands"][seat]) and card_strings(view) == set(m.s["hands"][seat])
    spectator = m.view(None)
    assert spectator["hand"] == [] and card_strings(spectator) == set() and spectator["my_seat"] is None
    assert spectator["hand_counts"] == [8] * 6


def test_teammates_sitting_out_of_hath_band_see_their_own_cards_only_and_nobody_sees_theirs():
    m = fresh(dealer=5)
    m.skip(0)
    m.bid(1, 8)
    hidden = set(m.s["hands"][3]) | set(m.s["hands"][5])
    for seat in range(6):
        seen = card_strings(m.view(seat))
        assert seen == set(m.s["hands"][seat])
        if seat not in (3, 5):
            assert not seen & hidden


def test_the_view_lists_only_the_actions_this_seat_may_take():
    m = fresh(dealer=5)
    assert m.view(0)["can_bid"] == [6, 7, 8] and m.view(1)["can_bid"] == []
    m.bid(0, 7)
    assert m.view(1)["can_bid"] == [8]
    m = trump_trick()
    m.play(4, "KS")
    assert m.view(5)["can_call_trump"] and not m.view(0)["can_call_trump"] and not m.view(2)["can_call_trump"]

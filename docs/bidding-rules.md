# Bidding: game rules

**Status:** Approved, version 1.1 (2 December 2026). Implementation: gameplay and table (Phase 3) and coins, XP, medals, stats, achievements and rankings (Phase 4) are implemented, but Bidding is **not open to players**: it can only be tried on a local development server (see `docs/multi-game.md`).

**Changes in version 1.1:** the match target is a **target lead** (the points a team must be ahead of the
other team), not a score to reach. See section 6. Round scoring, dealer rotation and every other rule are
unchanged from version 1.0.

**Sources:** the recovered summary of the original Bidding discussion (28 November 2026) and the rules
confirmed one by one on 1–2 December 2026. Where the two differ, the later confirmations apply.

Bidding is the second game on the Dehla Pakad platform. These are its rules only. Dehla Pakad's rules
(`AGENTS.md`, section 4) do not change. Any change to this document needs explicit approval.

## 1. Players, teams and seats

- 6 players in **two fixed teams of 3**. There is no three-team mode.
- Teams sit alternately: A, B, A, B, A, B. The two players next to you are always opponents.
- "Right" means the next player anti-clockwise. Bidding and play both move anti-clockwise.

## 2. Cards and dealing

- 48 cards: a standard deck **without the four 2s**.
- Card order, highest to lowest: **A, K, Q, J, 10, 9, 8, 7, 6, 5, 4, 3**.
- Every player receives **all 8 cards before bidding starts**.
- There are **no redeals**: every deal stands.
- How the deal is animated (one card at a time or in groups) is a design choice, not a rule.

### Dealer

- The first dealer is **chosen at random**.
- After each round, once its points have been added to the match total:
  - if the dealer's team is **ahead**, the deal passes to the player **to the dealer's right**;
  - if the dealer's team is **behind or tied**, the **same player deals again**.
- The deal depends on the **total match score**, not on who won the round.

## 3. Bidding

- The dealer **automatically holds a bid of 5**.
- Starting with the player to the dealer's right and moving anti-clockwise, each of the other five players
  gets **one turn** to bid or skip. **The dealer has the last turn.**
- A bid must be **higher than the current highest bid**. The only higher bids are **6, 7 and 8**, and a
  player may jump straight to any of them.
- A player may outbid **anyone, including a teammate**.
- On the dealer's turn:
  - if nobody else has bid, the dealer may **keep 5 or raise it to 6, 7 or 8**;
  - if someone has bid, the dealer may **bid higher or skip**. If the dealer skips, the highest bid wins.
- A **confirmed bid of 8 ends bidding immediately**: no one else gets a turn, and Hath Band begins.
- Otherwise bidding ends after the dealer's turn. The player with the highest bid is **the bidder**.
- Every bid and skip needs **confirmation**. A bid or skip counts only if the server receives the
  confirmation before the turn's timer ends. **Anything not confirmed in time is a skip.** If nobody else
  has bid and the dealer does not confirm a raise in time, the dealer's automatic 5 stands.

## 4. Normal rounds (winning bid of 5, 6 or 7)

### Goal and scoring

- The bidder's team must win **at least as many tricks as the bid**, counting all three teammates' tricks
  together.
- The result is checked after every completed trick. The round ends **as soon as** either:
  - the bidding team has won as many tricks as the bid (**bid made**); or
  - the opponents have won **9 − bid** tricks, so the bid can no longer be made (**bid failed**).
- Any cards still in hand are discarded without being played.

| Winning bid | Bid made when the bidding team wins | Bid failed when the opponents win | Bid made: bidding team scores | Bid failed: opponents score |
|---:|---:|---:|---:|---:|
| 5 | 5 tricks | 4 tricks | 5 | 10 |
| 6 | 6 tricks | 3 tricks | 6 | 12 |
| 7 | 7 tricks | 2 tricks | 7 | 14 |

Only one team scores in each round. Extra tricks score nothing, and points are never deducted.

### Card play

1. The player **to the bidder's right** leads the first trick (always an opponent of the bidder).
2. Players take turns anti-clockwise.
3. Players **must follow the suit led** if they can.
4. If no valid trump is in the trick, the **highest card of the suit led** wins.
5. If valid trumps are in the trick, the **highest trump** wins.
6. The **winner of each trick leads the next one**.

### Calling trump

There is **no trump suit at the start** of a round. It can be chosen once, during play:

- On their own turn, a player who **cannot follow the suit led** may **call trump**. Calling is optional.
- **Any player except the bidder** may call trump, including the bidder's teammates.
- When trump is called, **the bidder immediately chooses one of the four suits** (♠ ♥ ♦ ♣), including the
  suit led or a suit the bidder does not hold. Once confirmed, the suit is shown to everyone and stays
  trump for the rest of the round.
- Trump can be called **only once per round**.
- If **nobody calls trump**, the round is played and finishes **without any trump suit**: every trick is won
  by the highest card of the suit led.
- Cards of the trump suit **already played in the current trick** count as trump. Completed tricks never
  change.
- The player who called trump **must play a trump in that trick if they have one**. Otherwise they may play
  any card.
- Everyone else, in that trick and in later tricks (the bidder and the caller included), follows the normal
  rules: follow suit if possible, otherwise play any card. **Playing a trump is never compulsory for them.**

## 5. Hath Band (winning bid of 8)

- The bidder plays **alone against the three opponents**.
- The bidder's two teammates **sit out**: their cards are not played and the turn order skips them. Each
  trick has four cards. They stay at the table, can still chat, and can see **only their own cards** (no
  other hand). No one else, including spectators, can see their cards.
- There is **no trump**: trump cannot be called or chosen. Otherwise the normal card-play rules apply.
- **The bidder leads the first trick.** To stay in the round the bidder must win every trick, so the bidder
  leads every trick.
- The bidder must win **all 8 tricks**. The round ends **as soon as an opponent wins a trick**, and any
  remaining cards are discarded.

| Result | Points |
|---|---:|
| Bidder wins all 8 tricks | Bidder's team **+8** |
| An opponent wins a trick | Opponents **+16** |

## 6. Winning the match

The match target is a **target lead**: the number of points by which a team must be **ahead** of the
other team, not a score to reach.

- Both teams keep adding points with the round scoring above. Scores have **no maximum**.
- **Lead** = the difference between the two teams' scores. When the scores are equal the lead is zero.
- A team wins the match immediately when its **lead reaches or passes the target lead**. No further round
  is played. Only the team that wins a round gains points, so only that team's lead can grow.
- Private rooms: the host chooses the target lead, **any whole number from 30 to 54**.
- Public matches: the target lead is **30**.
- With a target lead of 30: 30–12 continues (lead 18), 50–50 continues (lead 0), 72–42 is won by Team A
  (lead 30) and 45–79 is won by Team B (lead 34).

## 7. Timers and automatic actions

| Action | Time | Extra time | If time runs out |
|---|---|---|---|
| Bidding turn | **15 seconds** | None | Skip (the dealer's automatic 5 stands if nobody bid) |
| Bidder choosing trump | **15 seconds** | None | The server chooses the trump suit (below) |
| Playing a card, private room | Host chooses **15, 20, 30, 45 or 60 s** (default 30) | **+5 seconds** | A random allowed card is played |
| Playing a card, public match | **15 seconds** | **+5 seconds** | A random allowed card is played |

- **First bidding turn:** its timer starts once every human player has finished seeing the deal, **or after
  12 seconds at most**. No one can bid or skip before then.
- **While the bidder chooses trump**, the caller's card timer is stopped. After trump is chosen, the
  caller gets a **full new card timer plus the 5 extra seconds**.
- **Automatic trump choice:** a suit the bidder selected but did not confirm does not count. The server
  chooses the suit with the **most cards left in the bidder's hand**. A tie is broken by the highest card
  of each tied suit, then the next highest, and so on; a remaining tie is broken at random. If the bidder
  has **no cards left** (trump called in the last trick after the bidder has played), the suit is chosen at
  random from all four.
- **Automatic card:** a random card from the cards the player is allowed to play. A caller who has a trump
  must still play a trump. The server **never calls trump automatically**.

## 8. Disconnections and exits

- **Disconnection:** the match continues with the normal timers and automatic actions. The player can
  reconnect and continue from the current point. Automatic actions are not undone. A teammate sitting out
  of Hath Band who disconnects does not stop the round.
- **Exit:** if a player chooses to exit at any time during the match (bidding, play or between rounds),
  **their team forfeits** and the other team wins immediately. This also applies to a teammate sitting out
  of Hath Band. The player is warned before confirming.
- A disconnection is **not** an exit and never causes a forfeit.

## 9. Communication and spectators

- **Voice and text chat are shared by all six players.** Opponents can hear and read everything, including
  what the teammates sitting out of Hath Band say. There is no private team chat.
- Each Bidding voice channel **keeps six places for its players**. Spectators, including admin spectators,
  can only use places above those six. (With the platform's default limit of 6 people per channel,
  spectators cannot join voice; with the maximum of 8, two can.) Dehla Pakad's voice places do not change.
- Spectators and admin spectators can watch Bidding with the platform's existing access rules. They never
  see any player's hand, and they do not receive the players' text chat.

## 10. Coins

Bidding uses Dehla Pakad's four coin tables (same names, entry fees and level requirements), with their own
Bidding queues and matches. Every player pays the entry fee when the match starts.

| Table | Entry | Unlocks at level |
|---|---:|---:|
| Chai | 100 | 1 |
| City | 500 | 3 |
| Royal | 2,500 | 6 |
| Maharaja | 10,000 | 10 |

### Match won by reaching the target lead

The table keeps **10%** of the six entries and the **three winners share the rest equally**. Losers get
nothing back.

| Table | Pot (6 entries) | Table fee | Each winner receives |
|---|---:|---:|---:|
| Chai | 600 | 60 | 180 |
| City | 3,000 | 300 | 900 |
| Royal | 15,000 | 1,500 | 4,500 |
| Maharaja | 60,000 | 6,000 | 18,000 |

### Match won by forfeit

- The player who exits **loses their entry**.
- Their **two teammates get their entries back**.
- Each of the **three winners gets their own entry back plus an equal share of the exiting player's
  entry**, rounded down. There is **no table fee**; the table keeps only what cannot be divided equally.

| Table | Each winner receives | Each teammate receives | Player who exits | Table keeps |
|---|---:|---:|---:|---:|
| Chai | 133 | 100 | 0 | 1 |
| City | 666 | 500 | 0 | 2 |
| Royal | 3,333 | 2,500 | 0 | 1 |
| Maharaja | 13,333 | 10,000 | 0 | 1 |

In every case the coins paid out never exceed what the six players paid.

## 11. XP, medals, stats and rankings

Everything in this section applies only to matches with **six human players**. A match with **any bot** is
**practice only**: it gives no coins, XP or medals and does not count towards stats, streaks, achievements
or leaderboards. It still appears in match history, **clearly labelled as a practice match**. Bots can join
only free, private rooms.

### XP (shared with Dehla Pakad)

| Result | XP |
|---|---:|
| Match completed and lost | 100 |
| Match completed and won | 150 |
| Match won by forfeit | 150 for each winner |
| Match lost by forfeit (both the player who exits and their teammates) | 0 |

The target lead does not change the XP.

### Medals (shared lifetime balance, leagues and overall medal ranking)

Medals are calculated separately from round points, from the **winning bid** of each completed round:

| Winning bid | Each player of the team that wins the round | Each player of the team that loses it |
|---:|---:|---:|
| 5 | +1 | −1 |
| 6 | +2 | −2 |
| 7 | +3 | −3 |
| 8 (Hath Band) | +4 | −4 |

- The same values apply whether the bidding team or the other team wins the round.
- No medals are given for individual tricks.
- In Hath Band all three players of each team are included, also the two teammates sitting out.
- The existing medal rules apply: a balance never goes below zero, and each change is made once, through
  the existing crash-safe settlement.
- A round that is unfinished when a team forfeits changes no medals. Medals from completed rounds stay.

### Stats and achievements (separate from Dehla Pakad)

- Bidding keeps its own matches played, wins, losses and win streaks. They never change Dehla Pakad's,
  and Dehla Pakad never changes them.
- A forfeit counts as a **win for each of the three winners** and a **loss for all three players of the
  forfeiting team**, including the player who exits. Their win streaks end.
- Bidding has its own copy of the eight existing achievements, with the same names and requirements,
  counted from Bidding matches only: First Victory (1 win), Getting Started (10 matches), Experienced
  Player (50 matches), Veteran (100 matches), Winning Streak (5 wins in a row), Unstoppable (10 wins in a
  row), Team Player (25 wins) and Champion (100 wins).

### Rankings

- **Bidding leaderboard:** most Bidding wins first; equal wins are ranked by fewer Bidding matches played.
- **Overall medal ranking (both games):** lifetime medals first; equal medals are ranked by **total wins in
  both games**, then by account.

## 12. Worked examples

Players are named by seat, anti-clockwise: P1 (A), P2 (B), P3 (A), P4 (B), P5 (A), P6 (B).

**Bidding.** P6 deals and holds 5. P1 skips, P2 bids 6, P3 skips, P4 bids 7, P5 skips. On the last turn
the dealer P6 may bid 8 or skip; P6 skips. P4 wins the bidding at 7 for Team B. If P2 had bid 8 instead,
bidding would have ended at once and P2 would play Hath Band.

**Dealer keeps or raises 5.** P6 deals. All five other players skip. P6 may keep 5 or raise to 6, 7 or 8.
If P6's timer runs out before a raise is confirmed, P6 plays at 5.

**Bid made.** P4 (Team B) bids 6. P5, to the bidder's right, leads. After 7 tricks Team B has won 6 and
Team A 1: the bid is made. The last cards are discarded. Team B scores 6. Each Team B player gains 2
medals; each Team A player loses 2.

**Bid failed early.** P1 (Team A) bids 7. Team B wins 2 of the first 3 tricks. Team A can no longer win 7,
so the round ends. Team B scores 14. Each Team B player gains 3 medals; each Team A player loses 3.

**Calling trump.** P3 bids 6, so the bidder is on Team A and no trump has been called. Clubs are led. P5
has no clubs and plays K♠ without calling. P6 has no clubs and calls trump. The bidder P3 chooses spades.
P6 has spades, so must play one and plays 5♠. Nobody else plays a spade. K♠ is a trump in this trick and is
the highest one, so P5 wins the trick. Spades stay trump for the rest of the round.

**Calling trump with the suit led.** Hearts are led with A♥. A player with no hearts calls trump, and the
bidder chooses hearts. The next player follows with 3♥. Every heart in the trick is now trump, so A♥ wins.

**Hath Band won.** P2 (Team B) bids 8; bidding ends. P4 and P6 sit out. P2 leads and wins all 8 tricks
against P1, P3 and P5. Team B scores 8. P2, P4 and P6 each gain 4 medals; P1, P3 and P5 each lose 4.

**Hath Band lost.** The same, but P3 wins the third trick. The round ends at once. Team A scores 16. P1, P3
and P5 each gain 4 medals; P2, P4 and P6 (including the two who sat out) each lose 4.

**Dealer rotation.** Team A trails Team B 18 to 20 and P1 (Team A) is dealing. Team A makes a bid of 5 and
now leads 23 to 20, so the deal passes to P2. Had Team A scored only to 20 (tied) or stayed behind, P1
would deal again.

**Winning the match.** The target lead is 30. Team A has 66 and Team B 42 (lead 24). Team A makes a bid
of 6: Team A has 72, leads by 30 and wins immediately. Had Team B made a bid of 6 instead (66 to 48),
play would continue.

**Forfeit at the Chai Table.** P3 (Team A) exits during the third round. Team B wins the match. P3 receives
0 coins. P1 and P5 receive 100 each. P2, P4 and P6 receive 133 each. The table keeps 1. Total: 600. P2, P4
and P6 gain 150 XP and a win; P1, P3 and P5 gain no XP and a loss. Medals from rounds 1 and 2 stay; the
unfinished third round changes no medals.

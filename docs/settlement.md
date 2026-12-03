# Match settlement

Settlement is everything that happens because a match ended: coins, round wins, medals, match history,
profile totals and the room. It is designed so that a crash, a database error, a repeated attempt or two
processes working at once can never pay, count or award anything twice, and can never lose it.

Code: `backend/settlement.py` (plans and recovery), `backend/wallet.py` (coins), `backend/medals.py`,
`backend/progression.py`, `backend/game_service.py` (storing results) and `backend/server.py` (stake starts,
required indexes and the recovery worker).

## How it works

1. **One stored result.** The final state and `games.settlement` (the plan: who gets what) are stored in one
   update. It only succeeds while the stored match is active, has no plan and is at the expected move. Nothing
   is paid, counted or awarded before that. The plan's outcome, players and amounts never change, and payouts
   use the amounts saved when the match started, not today's table prices.
2. **Steps that can be repeated.** Coins, round wins, medals, history, profiles and the room. Each change to a
   player is one update of their user document. The same update leaves a receipt and only applies while that
   receipt is missing. A player has one shared `coin` receipt per match, so they can never get both a win and a
   refund. Losers pay only their entry, when the match starts.
3. **Verification.** Everything is read back. Only then does the settlement become `complete`. It is never
   opened again.

**A history row does not mean that a match is settled.** Only `settlement.status == "complete"` does.

| Status | Meaning |
| --- | --- |
| `pending` | Not finished. Retried after 5 s, 15 s, 1 min, 5 min, then every 15 min, and after a restart. |
| `needs_review` | It cannot be decided safely. Never paid or retried automatically. `review` says why. |
| `complete` | Carried out and verified. |

Outcomes are `winner`, `draw_refund`, `exit_refund` (everybody except the player who exited) and
`start_refund` (a stake table that never started).

Every plan names its game (`game_type`; a plan without one is Dehla Pakad) and writes out its coins in
`coins`: the number of players, the entry, the pot, what is paid out and what the table keeps. A Bidding forfeit
(`forfeit: true`, outcome `winner`) pays each player their own amount: the player who exits nothing, their two
teammates their entry back (`refund`), each of the three winners their entry plus an equal share of the
exiting player's entry, rounded down (`win`); there is no table fee. Before anybody is paid, every planned amount
is checked against what its outcome allows and the total against the pot; a plan that does not add up is held
for review (`invalid_amounts`). A Bidding match with a bot is a practice match (`practice: true`): no coins, XP,
medals, statistics or rankings. Bidding's totals are kept apart from Dehla Pakad's (`game_stats.bidding`); XP,
medals, leagues and coins are shared. Plans stored before these fields existed settle exactly as before.

Review reasons: `entry_not_proven`, `conflicting_outcome`, `invalid_stake`, `invalid_players`, `invalid_amounts`,
`account_missing`, `medals_not_applied`, `history_mismatch`, `ledger_missing`, `ledger_mismatch` and
`older_match_not_proven`. Deciding and repairing a reviewed match needs a person and separate approval; there
is no automatic repair.

### Results that could not be saved

A round or match result that could not be stored never happened. The match is loaded again from the database
before anybody can continue, so the card may have to be played again. Round wins and medals are stored with the
round's result and applied afterwards; if that fails, the match goes on and they are caught up later.

### Coins and coin history

Every balance change is a compare-and-set on the balance. The same update stores the complete coin-history
entry in `users.wallet_outbox`. It is then copied to `coin_ledger` and removed from the outbox. If the process
stops in between, the same entry, with its original balance, is copied later. An entry that contradicts an
existing one stays in the outbox, is logged and needs a review. Before any change, the short key list, the
receipts and the permanent coin history are all checked, so a very late retry is refused too.

### Starting a stake table

The game's id is chosen first and stored on the room (`stake_hold`) before anybody is charged. If anything goes
wrong, the server tries to store a small `void` record with a refund plan under the same id. The unique index
allows only one of the two: the match is played, or the entries go back. While neither can be decided, the room
keeps its hold, stays `starting` and is tried again.

### Profiles

Totals, XP, streaks and achievements change in one update. `users.profile_rev` stops two updates from
overwriting each other. `matches.profile_pending` lists players whose totals do not include the match yet, so
opening a profile meanwhile cannot count it too. A match waits, for up to five attempts, for its players'
earlier matches. After that it is put in its place later: current streaks are worked out again in the order the
matches finished, a best streak is never lowered, and achievement dates never change.

### Receipts

`users.settlement_receipts.<game id>` is kept while the match is `pending` or `needs_review`, and for at least
seven days after it is `complete`. Never remove receipts by hand.

## Database requirements

* Results, balances, coin history and settlement progress use journaled majority writes, and majority reads
  from the primary, whatever the connection string says (`backend/durable.py`). A write that timed out may
  still have been stored: it is read back or safely repeated.
* MongoDB transactions are not used or needed.
* These unique indexes must exist: `users(env, user_id)`, `games(env, id)`, `matches(env, game_id)`,
  `coin_ledger(env, user_id, key)`, `medal_awards(env, user_id, key)` and `progression_events(env, user_id, id)`.
  They are created at startup. **Until all of them are confirmed, nothing is settled and stake tables do not
  start;** results are still stored and free tables are not affected. The server log names the collections.
* This does **not** make it safe to run several backends or workers, or to deploy while matches are active.

## Matches from older versions

| Match | What happens |
| --- | --- |
| Active at the upgrade | Continues, and is settled with a plan when it ends. Its saved rounds were already counted and are not counted again. If an entry cannot be proven, its coins need a review. |
| Finished, with a history row | Never changed or paid. |
| Finished, without one | Older versions stored the row before paying or counting anything, so the history row and totals are added. Coins are paid only if all four entries are proven, there is no payout or refund, and every player's key list holds fewer than 200 keys (so none was dropped). Otherwise they need a review. |
| Cancelled | Never refunded automatically. |

Round wins that older versions may have counted twice cannot be recognised from the stored data.

## Audit (read-only)

```bash
python settlement_audit.py <path to backend.env>
```

It only reads, and prints totals only. **Running it on production, looking at single matches and repairing
anything each need separate approval.** Exit code 0: nothing is pending, waiting or in review. Exit code 3:
something is, so do not roll back. Exit code 2: it could not be completed, which is not a pass.

## Rollback

An older version ignores plans and receipts, so it can repeat or lose work that is not finished. Roll back only
when there are **no active matches** and the audit exits with code **0**. This is in addition to the warnings in
[deploy/README.md](../deploy/README.md), section 10. `deploy.sh` and `rollback.sh` do **not** check settlements,
and the automatic rollback in `deploy.sh` does not check them either.

After going forward again, matches that ended under the older version are treated as in the table above.

## Backups

Restore `games`, `users`, `matches`, `coin_ledger`, `medal_awards`, `progression_events` and `rooms` from the
**same point in time**. Restoring only `games` can open completed settlements again, and restoring only `users`
can undo payouts. A `mongodump` made while players are active is not from one point in time: use a cluster
snapshot, or a dump made while the backend is stopped.

## Tests

```bash
python -m pytest tests/test_settlement.py tests/test_settlement_audit.py
```

The in-memory tests stop before and after every write of the final card, a round result, an exit and a stake
start. They cannot prove real indexes, write concerns, separate processes or a change of the primary.
**`tests/test_settlement_mongo.py` must pass on a real replica set before a release.** It is skipped without
`SETTLEMENT_TEST_MONGO_URL`, refuses any member that is not on the same computer, and only deletes the
databases it created. The step-down test also needs `SETTLEMENT_TEST_STEP_DOWN=1` and a replica set that exists
only for these tests. **`tests/test_bidding_mongo.py`** (same variable and safeguards) does the same for
Bidding: six entries taken once, normal and forfeit settlement with coins conserved, a process killed at
every write, the leaderboards and the audit. **`tests/test_admin_cancel_mongo.py`** (v1.2.0, same variable and
safeguards) covers administrative cancellation of both games (a process killed before and after every write,
and processes racing the cancellation against the last card and an exit) and stake rooms starting while
another client stores maintenance.

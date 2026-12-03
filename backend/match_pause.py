"""Persistent match pause and resume (v1.2.0 Phase 2B). Pure helpers; GameService applies them.

A paused match keeps ``status: "active"`` and gets one more field, stored with it in MongoDB:

    pause: {
        holds: {"admin": {...}, "maintenance": {...}},  # the match stays frozen while ANY hold exists
        paused_at: iso,                                  # when the clock stopped
        frozen: {turn_phase, turn_ms, grace_ms, deal_ms, next_round_ms},   # remaining time, captured once
        resume_at: iso | None,                           # the last hold was removed: play restarts then
        rev: int,                                        # compare-and-set for every pause change
    }

While the field exists the match is frozen: every stored deadline (turn, grace, deal, next round) is null and
nothing moves it, neither a player, a timer, a bot nor the next round. The remaining time is captured only
when the clock stops (the first hold), so another hold, a repeated request or a restart never changes it.
Removing the last hold starts a short server-controlled countdown (``resume_at``); when it ends the deadlines
are rebuilt from the remaining time, so neither the pause nor any downtime is ever counted.

The two hold kinds are independent: reopening maintenance removes only ``maintenance``; an administrator's
individual pause (``admin``) stays until it is resumed individually, and the other way round.

Startup recovery (never stored): a match loaded when the backend starts is held in memory with
``game["recovery"] = {since, frozen}`` until the stored maintenance state has been read and applied. Until then
it is frozen like a paused match (no action, timer, bot or next round), so a restart can never let a match play
before the server knows whether maintenance wants it paused. ``frozen`` is the clock captured at load (only
when no stored pause holds it). The field lives only in memory: no write ever includes it.
"""
import copy

from datetime import datetime, timezone

HOLD_KINDS = ("admin", "maintenance")
RESUME_COUNTDOWN_SECONDS = 3
REASON_MIN, REASON_MAX = 10, 300
PAUSED_MESSAGE = "The match is paused. Play continues when it resumes."
RESUMING_MESSAGE = "The match is resuming. Play continues in a moment."
RECOVERY_MESSAGE = "The server restarted. Play continues as soon as it has finished starting up."
TIMING_FIELDS = ("turn_deadline", "turn_grace_deadline", "deal_deadline", "next_round_at")


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _stamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def frozen(game):
    """True while the match must not move (paused, counting down to resume, or startup recovery)."""
    return bool((game or {}).get("pause")) or bool((game or {}).get("recovery"))


def recovering(game):
    return bool((game or {}).get("recovery"))


def holds(game):
    return dict((((game or {}).get("pause") or {}).get("holds")) or {})


def resuming(game):
    """Counting down to resume. Never during startup recovery: the countdown starts again after it."""
    pause = (game or {}).get("pause") or {}
    return (bool(pause) and not pause.get("holds") and bool(pause.get("resume_at"))
            and not recovering(game))


def capture(game, now):
    """The remaining time of every running clock, in milliseconds (never negative)."""
    def remaining(field):
        stamp = _stamp(game.get(field))
        return None if stamp is None else max(0, int(round((stamp - now) * 1000)))

    return {"turn_phase": game.get("turn_phase"), "turn_ms": remaining("turn_deadline"),
            "grace_ms": remaining("turn_grace_deadline"), "deal_ms": remaining("deal_deadline"),
            "next_round_ms": remaining("next_round_at")}


def restored_timing(frozen_clock, now, grace_seconds):
    """The deadlines again, ``now`` + exactly the remaining time captured when the clock stopped."""
    f = frozen_clock or {}

    def at(ms):
        return None if ms is None else _iso(now + ms / 1000)

    fields = {"turn_deadline": at(f.get("turn_ms")), "turn_grace_deadline": at(f.get("grace_ms")),
              "deal_deadline": at(f.get("deal_ms")), "next_round_at": at(f.get("next_round_ms"))}
    if f.get("turn_phase") == "grace" and f.get("grace_ms") is not None:
        # The grace window is measured from the normal deadline (game_service repairs it that way).
        fields["turn_deadline"] = _iso(now + f["grace_ms"] / 1000 - grace_seconds)
    return fields


def with_hold(pause, kind, hold, *, game, now):
    """The pause after adding ``kind``. The clock is captured only if it is still running."""
    if kind not in HOLD_KINDS:
        raise ValueError("unknown pause kind")
    new = copy.deepcopy(pause) if pause else {"holds": {}, "paused_at": _iso(now), "frozen": capture(game, now),
                                              "resume_at": None, "rev": 0}
    new["holds"] = {**(new.get("holds") or {}), kind: {**hold, "at": _iso(now)}}
    new["resume_at"] = None  # a new hold during the countdown keeps the match paused
    new["rev"] = int(new.get("rev") or 0) + 1
    return new


def without_hold(pause, kind, *, now):
    """The pause after removing ``kind``; the last hold starts the resume countdown."""
    new = copy.deepcopy(pause)
    new["holds"] = {k: v for k, v in (new.get("holds") or {}).items() if k != kind}
    if not new["holds"]:
        new["resume_at"] = _iso(now + RESUME_COUNTDOWN_SECONDS)
    new["rev"] = int(new.get("rev") or 0) + 1
    return new


def restarted_countdown(pause, now):
    """After a restart during the countdown, everybody gets the whole countdown again."""
    new = copy.deepcopy(pause)
    new["resume_at"] = _iso(now + RESUME_COUNTDOWN_SECONDS)
    new["rev"] = int(new.get("rev") or 0) + 1
    return new


def _remaining_seconds(f):
    phase = f.get("turn_phase")
    if phase == "grace":
        ms = f.get("grace_ms")
    elif phase == "dealing":
        ms = None  # the deal animation's safety limit is not a player's timer
    else:
        ms = f.get("turn_ms")
    if ms is None and f.get("next_round_ms") is not None:
        ms = f.get("next_round_ms")
    return None if ms is None else round(ms / 1000, 1)


def recovery_view(game):
    rec = game["recovery"]
    wait = rec.get("wait") or {}
    message = RECOVERY_MESSAGE
    if wait:
        names = " or ".join(n for n in wait.get("names") or [] if n) if wait.get("mode") != "all" else "every player"
        message = (f"The server restarted. Waiting for {names or 'the player'} to reconnect; play continues with a "
                   "3-second countdown (at the latest 30 seconds after the restart).")
    return {"source": "server", "sources": [], "reason": None, "since": rec.get("since"), "resuming": False,
            "resume_at": None, "frozen_turn_phase": (rec.get("frozen") or {}).get("turn_phase"),
            "remaining_seconds": _remaining_seconds(rec.get("frozen") or {}), "message": message,
            "waiting_for_players": bool(wait), "waiting_until": wait.get("until_iso")}


def public_view(game):
    """What players and spectators see. A reason and a source, never an administrator's name, never a card."""
    pause = (game or {}).get("pause")
    if not pause or (recovering(game) and not pause.get("holds")):
        return recovery_view(game) if recovering(game) else None
    hold = pause.get("holds") or {}
    admin, maint = hold.get("admin"), hold.get("maintenance")
    source = "administrator" if admin else ("maintenance" if maint else None)
    reason = (admin or {}).get("reason") or (maint or {}).get("reason")
    is_resuming = not hold and bool(pause.get("resume_at")) and not recovering(game)
    return {"source": source, "sources": sorted(hold), "reason": reason, "since": pause.get("paused_at"),
            "resuming": is_resuming, "resume_at": pause.get("resume_at") if is_resuming else None,
            "frozen_turn_phase": (pause.get("frozen") or {}).get("turn_phase"),
            "remaining_seconds": _remaining_seconds(pause.get("frozen") or {}),
            "message": RESUMING_MESSAGE if is_resuming else PAUSED_MESSAGE}


def admin_view(game):
    """For Admin > Live matches and the inspection page: who holds the match and why."""
    view = public_view(game)
    if view is None:
        return None
    hold = (game.get("pause") or {}).get("holds") or {}
    view["recovering"] = recovering(game)
    view["holds"] = {kind: {"reason": h.get("reason"), "at": h.get("at"),
                            "by": (h.get("by") or {}).get("username")} for kind, h in hold.items()}
    return view


def clean_reason(reason):
    text = " ".join(str(reason or "").split())
    if len(text) < REASON_MIN:
        raise ValueError(f"Give a reason of at least {REASON_MIN} characters (players see it)")
    if len(text) > REASON_MAX:
        raise ValueError(f"The reason can have at most {REASON_MAX} characters")
    return text



"""The tick loop.

Wakes on a fixed interval, refetches on a slower one, and asks the pure scheduler what
is owed. Everything decidable lives in schedule.py and render.py; this module only
wires the impure edges together, which is why it has one test per wiring decision
rather than a test per rule.
"""

import argparse
import datetime
import logging
import pathlib
import random
import re
import signal
import sys
import time
from collections.abc import Callable, Iterable, Sequence

import httpx

from notifier.ai_banter import (
    HOURLY_LIMIT,
    BanterError,
    ai_allowed,
    build_blame,
    build_messages,
    candidates,
    choose_target,
    facts,
    find_target,
    generate_line,
    pick_move,
    squad_facts,
)
from notifier.banter import next_banter

# `config` is imported as a module, not unpacked with `from ... import`, and the
# difference is load-bearing. tests/notifier/test_config.py reloads notifier.config to
# prove the module reads the environment when called rather than at import. A reload
# rebinds every name in that module to *new* objects, including the ConfigError class --
# so a copy of ConfigError taken at import time stops matching the exception
# load_config actually raises, and `except ConfigError` silently stops catching. It
# fails only when both test modules run together, which is the worst way to find out.
# Resolving through the module object looks the name up at call time instead.
from notifier import config, history, league, sources
from notifier.history import Banter
from notifier.render import format_explain, format_intro, format_message, format_next
from notifier.schedule import Alert, due_alerts
from notifier.sources import Moment
from notifier.state import (
    KEEP_PENDING_FOR,
    KEEP_SENT_FOR,
    State,
    decode_pending_greeting,
    encode_pending_greeting,
    load_state,
    prune_pending_greetings,
    prune_sent,
    save_state,
)
from notifier.telegram import TelegramError, send_message
from notifier.updates import Command, PermanentPollError, fetch_updates

log = logging.getLogger("notifier")

GAMES = ("fpl", "draft")

# A permanent TelegramError is not always about the chat it was sent to. 400 (chat
# not found) and 403 (bot blocked or kicked) genuinely are, and giving up on that one
# chat is correct. 401 (bad token) and 404 (unknown bot) are about the *token* --
# every pending chat gets the same status in the same tick, and dropping them all as
# chat-permanent would mean none of them is ever greeted, even after the operator
# fixes the token and restarts: Telegram will not redeliver a my_chat_member update
# once the offset has moved past it. So these two are excluded from the drop
# decision below and left pending instead, to retry once the token is good again.
_BOT_LEVEL_STATUSES = {401, 404}


def _should_refresh(
    last_refresh: datetime.datetime | None,
    now: datetime.datetime,
    refresh_seconds: float,
) -> bool:
    """Whether this tick refetches. Pure, so the cadence is testable without a loop.

    Inline in `main` this was the one branch no test could reach, and a regression to
    "every tick" would have gone unnoticed at 2880 requests a day instead of 48.
    """
    return last_refresh is None or (now - last_refresh).total_seconds() >= refresh_seconds


def _log_reschedules(game: str, before: list[Moment], after: list[Moment]) -> None:
    """Report a moment whose instant has changed since the last refresh.

    Alerts are keyed by gameweek, so a moved deadline deliberately does not re-send --
    which means nothing else would ever mention that it moved.
    """
    was = {(m.kind, m.gw): m.when for m in before}
    for moment in after:
        previous = was.get((moment.kind, moment.gw))
        if previous is not None and previous != moment.when:
            log.info(
                "%s %s GW%d moved: %s -> %s",
                game, moment.kind, moment.gw, previous.isoformat(), moment.when.isoformat(),
            )


def _refresh(client: httpx.Client, state: State) -> None:
    """Refetch each source, keeping the previous copy of anything that fails.

    Per source rather than all-or-nothing: a Draft outage must not suppress an FPL
    deadline. A source that fails with nothing cached simply contributes nothing, which
    is correct -- there is no such thing as a missed alert for a deadline never seen.
    """
    for game in GAMES:
        try:
            fetched = sources.fetch_source(client, game)
        except Exception as exc:
            # Deliberately broad. `fetch_source` documents httpx.HTTPError, but it also
            # parses: a 200 maintenance page raises JSONDecodeError, a malformed
            # deadline_time raises ValueError out of fromisoformat, a renamed field
            # raises KeyError. None of those is an HTTPError, so a narrow clause here
            # lets them past `run_once` and out of the `while True` in main -- and then
            # an FPL outage takes down the Draft alert that has nothing to do with it,
            # which is the exact coupling this function exists to prevent.
            held = len(state.cached.get(game, []))
            log.warning("refresh failed for %s (%s); holding %d cached moments", game, exc, held)
        else:
            _log_reschedules(game, state.cached.get(game, []), fetched)
            state.cached[game] = fetched


def _record(state: State, alerts: Iterable[Alert]) -> None:
    """Mark every game's key for these alerts, stamped with the moment's instant.

    The stamp is what `load_state` prunes on. Gameweek ids restart at 1 each season, so
    an unpruned store would let this season's keys suppress all of next season's, with
    no message and nothing in the log to notice it by.
    """
    for alert in alerts:
        stamp = alert.moment.when.isoformat()
        for key in alert.keys:
            state.sent[key] = stamp


def _history_path(cfg: config.Config) -> pathlib.Path:
    # Beside the state file because that is the one directory every deployment has already
    # made writable and durable.
    return cfg.state_path.with_name("messages.db")


def _remember(
    cfg: config.Config, now: datetime.datetime, chat_id: str, text: str, banter: Banter | None = None
) -> None:
    """Record a message that was delivered. Never raises: it has already gone out, and a
    full disk must not stop the tick that still has to mark it as sent."""
    try:
        history.record(_history_path(cfg), now, chat_id, text, banter)
    except Exception as exc:
        log.error("could not record a sent message: %s", exc)


def _explain_last(cfg: config.Config, chat_id: str) -> str:
    try:
        last = history.last_banter(_history_path(cfg), chat_id)
    except Exception as exc:
        log.error("could not read the message history: %s", exc)
        return "I can't read my notes right now. Try again later."
    return format_explain(last)


def _ai_banter(
    cfg: config.Config,
    client: httpx.Client,
    state: State,
    now: datetime.datetime,
    rand: Callable[[int], int],
) -> Banter | None:
    """An AI line written from live league data, or None to fall back to the static
    lines. Never raises.

    Three ways to get None before any network happens: the AI variant is not configured
    (`ai_banter_ready` -- no key, no league id, or switched off), the cooldown has not
    elapsed, or neither league answered. None of those is an error: they are all "use
    the twenty lines instead", which is the behaviour this service shipped with.

    `state` is only mutated once a line exists. A snapshot fetch or a model call that
    dies leaves the cooldown stamp and the last target untouched, so the next alert
    tries again rather than skipping its turn -- the same discipline `_append_banter`
    applies to the static picker's cycle position.
    """
    if not cfg.ai_banter_ready:
        return None
    if not ai_allowed(state.banter_ai_last_at, now):
        log.info("AI banter skipped: within the cooldown since %s", state.banter_ai_last_at)
        return None
    try:
        snapshots = league.fetch_snapshots(client, cfg.fpl_league_id, cfg.draft_league_id)
        if not snapshots:
            log.warning("AI banter skipped: no league snapshot came back")
            return None
        target = choose_target(snapshots, cfg.roster, state.banter_last_target, rand, cfg.aliases)
        if target is None:
            log.warning("AI banter skipped: no league row worth targeting")
            return None
        path = _history_path(cfg)
        key, move = pick_move(snapshots, target, history.used_moves(path)) or (None, None)
        text = generate_line(
            client, cfg.openrouter_key, cfg.openrouter_model,
            build_messages(snapshots, target, now, move, history.earlier_lines(path)),
        )
        banter = Banter(text, target.label, key, facts(snapshots, target, move))
    except Exception as exc:
        # Broad on purpose, and for the same reason as `_append_banter`'s: this is
        # decoration on a message that must go out. A new failure mode in OpenRouter,
        # in either league API, or in this module costs a punchline and a log line.
        log.error("AI banter failed, falling back to the static lines: %s", exc)
        return None
    log.info("AI banter about %s, move: %s", target.label, key)
    state.banter_ai_last_at = now
    state.banter_last_target = target.key
    return banter


def _blame(
    cfg: config.Config,
    client: httpx.Client,
    command: Command,
    now: datetime.datetime,
    rand: Callable[[int], int] = random.randrange,
) -> tuple[str, Banter | None] | None:
    """The reply to `/blame [someone]`, or None to say nothing at all. Never raises.

    Silent when the argument (or, with none, the sender) is nobody in these leagues. Also
    silent for a stranger in a chat of their own: each line costs the operator money, so
    outside the configured chat only somebody on the roster is answered.
    """
    if not cfg.ai_banter_ready:
        return None
    sender = (command.sender or "").lower()
    if str(command.chat_id) != cfg.chat_id and sender not in {m.handle.lower() for m in cfg.roster}:
        log.info("/blame ignored: chat %s is not ours", command.chat_id)
        return None
    try:
        snapshots = league.fetch_snapshots(client, cfg.fpl_league_id, cfg.draft_league_id)
        if not snapshots:
            raise BanterError("no league snapshot came back")
        target = find_target(
            candidates(snapshots, cfg.roster, cfg.aliases), command.args or command.sender or ""
        )
        if target is None or not target.entries:
            log.info("/blame ignored: nobody in the leagues matches the request")
            return None
        path = _history_path(cfg)
        if history.ai_lines_since(path, now - datetime.timedelta(hours=1)) >= HOURLY_LIMIT:
            return "That's enough blame for one hour.", None
        game, entry = target.entries[rand(len(target.entries))]
        squad = league.fetch_squad(client, game, entry)
        text = generate_line(
            client, cfg.openrouter_key, cfg.openrouter_model,
            build_blame(target, squad, history.earlier_lines(path, target.label)),
        )
    except Exception as exc:
        log.error("/blame failed: %s", exc)
        return "I can't get to the evidence right now. Try again in a minute.", None
    log.info("/blame about %s (%s)", target.label, game)
    return text, Banter(text, target.label, None, squad_facts(squad))


def _append_banter(
    cfg: config.Config,
    state: State,
    rand: Callable[[int], int] = random.randrange,
    client: httpx.Client | None = None,
    now: datetime.datetime | None = None,
) -> Banter | None:
    """One rendered banter line to append, or None if there is nothing to append --
    banter is off, or picking one failed. `rand` defaults to real randomness in
    production; tests inject a deterministic stand-in, the same pattern `now` uses
    everywhere else in this module.

    `client`/`now` are optional and only enable the AI line: given both, a line written
    from live league data is tried first and the static picker below is the fallback.
    They are keyword-defaulted rather than required so every existing call site -- and
    every existing test -- keeps working and keeps getting exactly the static lines.

    This is the only place `next_banter` is called, and the whole body sits behind
    one broad except: banter is decoration on a message that must go out regardless,
    and the caller (`run_once`/`_poll_and_greet`) has no try of its own around the
    couple of lines that call this -- an alert must never be lost to a bug in a
    joke. A picker that fails leaves `state` untouched (the exception is raised
    before either return value is assigned), so a bad pick costs nothing more than
    a missing punchline this one time; the next call tries again from the same
    cycle position.
    """
    if not cfg.banter_enabled:
        return None
    if client is not None and now is not None:
        banter = _ai_banter(cfg, client, state, now, rand)
        if banter:
            return banter
    try:
        text, used, target = next_banter(state.banter_used, state.banter_last_target, cfg.roster, rand)
    except Exception as exc:
        log.error("banter picker failed and was skipped: %s", exc)
        return None
    state.banter_used = used
    state.banter_last_target = target
    return Banter(text)


def _next_deadline(moments: Sequence[Moment], now: datetime.datetime) -> Moment | None:
    upcoming = [m for m in moments if m.kind == "deadline" and m.when > now]
    return min(upcoming, key=lambda m: m.when, default=None)


def _next_moment(moments: Sequence[Moment], now: datetime.datetime) -> Moment | None:
    """The earliest still-future moment of *either* kind, for /nextdeadline.

    Deliberately not `_next_deadline`: that one only ever offers a gameweek deadline,
    which is right for the one-time intro (a waiver window closing sooner would be a
    strange thing to greet someone with), but wrong for someone asking "what's next" --
    a Draft waiver window closing in two hours is more next than a deadline four days
    away, and the reply should say so.

    `Sequence`, not `Iterable`: both this and `_next_deadline` get called more than
    once per tick against the same `moments` -- once for the intro, once per command
    in `_poll_and_greet`'s reply loop -- and a one-shot iterator would silently answer
    "Nothing on the horizon" for every call after the first.
    """
    upcoming = [m for m in moments if m.when > now]
    return min(upcoming, key=lambda m: m.when, default=None)


def _greet(
    cfg: config.Config,
    client: httpx.Client,
    state: State,
    moments: Sequence[Moment],
    now: datetime.datetime,
    refresh: bool,
) -> bool:
    """Poll once for chats that just added the bot, and send each a one-time intro.

    The whole body sits behind one broad except, not just the fetch: nothing
    realistic raises out of `format_intro` or a chat's send today, but this is called
    from a `while True` in `main` with no try of its own, and this is still a
    convenience bolted beside the thing that matters. An exception already applied to
    `state` before it escaped stays applied -- an advanced offset, a chat moved into
    `pending_greetings` -- only the save on *this* tick is skipped, and it catches up
    next time something else changes.
    """
    try:
        return _poll_and_greet(cfg, client, state, moments, now, refresh)
    except Exception as exc:
        log.error("the greeting step failed unexpectedly and was skipped: %s", exc)
        return False


def _poll_and_greet(
    cfg: config.Config,
    client: httpx.Client,
    state: State,
    moments: Sequence[Moment],
    now: datetime.datetime,
    refresh: bool,
) -> bool:
    """The actual poll-and-greet work, unwrapped from `_greet`'s safety net.

    Polling runs on every tick rather than only on a refreshing one: `_refresh`'s
    hourly cadence exists to be polite to two APIs this service does not control, but
    getUpdates is Telegram's own endpoint and the whole reason it was chosen over a
    webhook was to stay responsive without a second thread. Gating discovery on the
    hourly refresh would mean an intro arriving up to an hour after someone adds the
    bot.

    Polling and sending are deliberately independent state: the offset only ever
    means "Telegram has confirmed I've seen up to here", and advancing it is safe
    regardless of whether a send later fails. Who still needs greeting lives in
    `state.pending_greetings` instead, added to on the way in and removed only once a
    send actually succeeds -- so a failed send is retried later no matter what the
    offset has moved on to.

    Retrying, unlike discovering, is *not* latency-sensitive: the first attempt at a
    newly-added chat already happens this same tick, on every tick, regardless of
    `refresh`. A chat already in `pending_greetings` from an earlier tick is only
    retried when `refresh` is true. Retried on every tick, a chat that is transiently
    failing (rate limits, a Telegram-side blip) would cost three attempts with 1s/4s
    backoff every 60 seconds, forever, for something nobody is waiting on with the
    same urgency as a brand-new add.

    `/nextdeadline` replies live in this same function, sharing its poll rather than
    running their own: nothing about answering a command writes to `state`, so unlike
    a greeting there is nothing to retry and no reason to gate a reply on `refresh` --
    it is always attempted the tick the command arrives in. A failed reply is only
    logged, never allowed to raise past this function; see the loop below.
    """
    changed = False
    just_added: set[str] = set()
    commands: list[Command] = []

    if state.polling_disabled:
        # Already given up this process's lifetime -- see `PermanentPollError` and
        # `State.polling_disabled`. Chats already pending still deserve their retry
        # below; only the network poll itself is skipped.
        pass
    else:
        try:
            added, commands, highest = fetch_updates(client, cfg.bot_token, state.update_offset)
        except PermanentPollError as exc:
            # Logged once, here, and never again this process: the cause needs a
            # restart to clear, so repeating the warning every tick would just be
            # noise for a service meant to run a whole season.
            log.error("polling for chat updates disabled: %s", exc)
            state.polling_disabled = True
        except Exception as exc:
            log.warning("polling for chat updates failed (%s); will retry next tick", exc)
        else:
            if highest is not None:
                # +1, not `highest` itself: Telegram treats the offset as "give me
                # updates after this id", so sending `highest` back would redeliver it
                # forever. Get this wrong the other way (highest + 2) and an update
                # silently never arrives.
                state.update_offset = highest + 1
                changed = True
            for chat in added:
                key = str(chat.chat_id)
                if key in state.greeted or key in state.pending_greetings:
                    continue
                # Private chats are included on purpose, not an oversight -- but they
                # fire far more rarely than they look like they should. The API says
                # "for private chats, this update is received only when the bot is
                # blocked or unblocked by the user", so /start produces nothing: a DM
                # is greeted only on an unblock. Channels and groups are the real case,
                # where being added is exactly this transition. Do not read a silent
                # DM as a bug and go looking for the fault in here.
                #
                # The `greeted`/`pending_greetings` dedupe above bounds it to one
                # message per chat regardless.
                state.pending_greetings[key] = encode_pending_greeting(now, chat.title or "")
                just_added.add(key)
                changed = True

    next_deadline = _next_deadline(moments, now)
    for key, value in list(state.pending_greetings.items()):
        if key not in just_added and not refresh:
            # A retry, not a fresh discovery -- the latency budget that justifies
            # polling every tick does not apply here. See the docstring above.
            continue

        try:
            chat_id = int(key)
        except ValueError:
            chat_id = None
        decoded = decode_pending_greeting(value)
        if chat_id is None or decoded is None:
            # `load_state` already keeps a malformed row from ever reaching here, but
            # a `State` built directly (as tests do, and as a future caller might)
            # skips that check. Dropping the one bad entry here, rather than letting
            # `int()` or `format_intro`'s annotation raise, is what stops it from
            # taking every *other* pending chat down through `_greet`'s broad except.
            log.error("dropping an unreadable pending greeting for chat %r", key)
            del state.pending_greetings[key]
            changed = True
            continue

        _first_seen, title = decoded
        text = format_intro(title or None, next_deadline, cfg.tz)
        try:
            send_message(client, cfg.bot_token, key, text)
        except TelegramError as exc:
            if exc.permanent and exc.status_code not in _BOT_LEVEL_STATUSES:
                # Telegram has said, unambiguously, that *this chat* will not go
                # through -- blocked, kicked, or gone. Retrying is not patience, it
                # is the exact pathology `PermanentPollError` was just introduced to
                # remove from the poll side, reappearing on the send side: one
                # request and one log line every tick, forever, for a chat that will
                # never accept the message.
                log.error("giving up on chat %s: %s", key, exc)
                del state.pending_greetings[key]
                changed = True
            else:
                # Left in `pending_greetings`, so a later tick retries -- the same
                # asymmetry `run_once` already uses for alerts: a chat that never
                # sees the intro is worse than one that sees it twice. Also where a
                # 401/404 lands: those are about the token, not this chat, and
                # dropping the entry would mean it is never greeted even after the
                # token is fixed, since Telegram will not redeliver the add event.
                log.error("intro to chat %s failed, will retry later: %s", key, exc)
            continue
        # The chat id used to be spelled out in the message itself (see
        # `format_intro`'s docstring) so the operator could copy it into `.env`. Now
        # that it is not, this line is the only place it is still recorded -- in
        # `docker logs`, where the operator actually reads, rather than in a shared
        # chat full of people who have no use for it.
        log.info("greeted chat %s (title=%r)", key, title or None)
        _remember(cfg, now, key, text)
        state.greeted.add(key)
        del state.pending_greetings[key]
        changed = True

    for command in commands:
        if command.name not in ("nextdeadline", "explainlast", "blame"):
            # An unrecognised command is
            # silently ignored rather than replied to with an error -- Telegram's own
            # privacy-mode filtering already means *some* command traffic reaches here
            # (this bot's own commands plus, in a group, any other bot's), and this is
            # not the place to start maintaining a list of every command that exists
            # elsewhere just to say "not mine."
            continue
        # Replies go to whichever chat asked, not to `cfg.chat_id` -- deliberately;
        # see this function's own docstring. That is safe rather than a missing
        # allowlist because a deadline is public information, published on the FPL
        # and Draft sites themselves, and the reply names nothing about this
        # deployment beyond what `/nextdeadline` itself already reveals (that the bot
        # is present and listening) -- there is no private data this could leak.
        # /explainlast is held to the same standard by only ever reading back what was
        # already said in the chat that is asking.
        banter = None
        if command.name == "explainlast":
            text = _explain_last(cfg, str(command.chat_id))
        elif command.name == "blame":
            reply = _blame(cfg, client, command, now)
            if reply is None:
                continue
            text, banter = reply
        else:
            text = format_next(_next_moment(moments, now), now, cfg.tz)
            # Same separator as the scheduled alert, and the same reasoning: the answer
            # to "what's next" stays scannable at the top, the banter underneath it.
            banter = _append_banter(cfg, state, client=client, now=now)
            if banter:
                text = f"{text}\n\n{banter.text}"
        try:
            send_message(client, cfg.bot_token, str(command.chat_id), text)
        except TelegramError as exc:
            # Logged and dropped, not retried: unlike a greeting, there is no
            # `state` record of "this chat is owed a reply" for a later tick to act
            # on, and there should not be one -- the asker is still there and can
            # just ask again. Never allowed to escape this loop: one failed reply
            # must not stop the next command in the same batch from being answered,
            # matching the per-chat isolation the greeting loop above already has.
            log.error("reply to /%s for chat %s failed: %s", command.name, command.chat_id, exc)
        else:
            log.info("replied to /%s for chat %s", command.name, command.chat_id)
            _remember(cfg, now, str(command.chat_id), text, banter)
    return changed


def run_once(
    cfg: config.Config,
    client: httpx.Client,
    state: State,
    now: datetime.datetime,
    refresh: bool,
) -> None:
    """One tick: maybe refetch, work out what is owed, send it, record it."""
    if refresh:
        _refresh(client, state)
        # Pruning belongs to the tick, not only to startup. `load_state` prunes what it
        # reads, but this is a service meant to still be running next year: a process
        # that stays up across the June season boundary would otherwise keep last
        # season's keys forever, and gameweek ids restart at 1 -- so the new season's
        # GW1 alert would be suppressed with no message and nothing in the log. Hourly,
        # alongside the refetch, is far more often than a 30-day window needs.
        kept = prune_sent(state.sent, now)
        if len(kept) != len(state.sent):
            log.info(
                "forgot %d sent key(s) whose moment is more than %s past",
                len(state.sent) - len(kept),
                KEEP_SENT_FOR,
            )
        state.sent = kept

        # Same fix as `sent`'s, for the same reason. `load_state` prunes
        # `pending_greetings` too, but a process that never restarts would otherwise
        # never re-check a stale entry's age -- exactly the gap a whole-branch review
        # once found in `sent`'s load-only pruning, on a process that stayed up across
        # the June boundary. Only touched when something is actually dropped, so a
        # tick that prunes nothing does not rewrite `state` for no reason.
        kept_pending = prune_pending_greetings(state.pending_greetings, now)
        if len(kept_pending) != len(state.pending_greetings):
            log.info(
                "forgot %d pending greeting(s) whose first-seen stamp is more than "
                "%s past",
                len(state.pending_greetings) - len(kept_pending),
                KEEP_PENDING_FOR,
            )
            state.pending_greetings = kept_pending

    moments = sources.merge(*state.cached.values())
    to_send, to_retire = due_alerts(moments, state.sent, now)

    for alert in to_retire:
        log.info("retiring %s", ", ".join(sorted(alert.keys)))
    # Retirements are recorded whether or not a send follows, so a restart after a
    # long outage settles in one tick instead of re-evaluating every time.
    _record(state, to_retire)

    if to_send:
        text = format_message(to_send, cfg.tz)
        # A blank line, not a plain newline, so the deadline content -- the part
        # someone glancing at a notification actually needs -- stays visually
        # separate from the punchline underneath it rather than reading as one more
        # line of it.
        banter = _append_banter(cfg, state, client=client, now=now)
        if banter:
            text = f"{text}\n\n{banter.text}"
        try:
            send_message(client, cfg.bot_token, cfg.chat_id, text)
        except TelegramError as exc:
            # Deliberately not recorded. The next tick retries, and keeps retrying
            # until it succeeds or the moment passes and retirement takes over.
            log.error("send failed, will retry next tick: %s", exc)
        else:
            log.info("sent %s", ", ".join(sorted(k for a in to_send for k in a.keys)))
            _remember(cfg, now, cfg.chat_id, text, banter)
            # Every game the alert covered, so a later divergence between the two does
            # not re-fire the half whose key was never written.
            _record(state, to_send)

    greeted = _greet(cfg, client, state, moments, now, refresh)

    if to_send or to_retire or refresh or greeted:
        try:
            save_state(cfg.state_path, state)
        except OSError as exc:
            # A full disk or a permission change on data/ must not take down a service
            # whose whole job is to still be running next Friday. The in-memory state
            # is still correct, so nothing is lost until the process restarts.
            log.error("could not write %s: %s", cfg.state_path, exc)


# `/bot` followed by the token shape Telegram issues -- digits, a colon, then
# alphanumerics/underscores/hyphens -- and nothing past it, so `/getUpdates` or
# `/sendMessage` right after the token is left alone. Matched by shape rather than by
# the configured token itself: a filter keyed on one known value stops redacting the
# moment any *other* token-shaped string reaches the logs (a retry against a second
# bot, a copy-pasted example in an error body), with no signal that it has stopped.
_TOKEN_IN_PATH = re.compile(r"(?<=/bot)\d+:[\w-]+")


def _redact(value: object) -> object:
    """Redact a token from one value, or return it unchanged if there is nothing to do.

    httpx passes the request URL as a `URL` object, not a `str` -- the token only
    shows up once it is stringified, so conversion is not optional here. Values that
    do not stringify to something containing a token (an int status code, a plain
    log message) come back exactly as given, not as a stringified copy: `%d` in
    httpx's own format string needs the status code to still be an int, not `str(200)`.
    """
    try:
        text = value if isinstance(value, str) else str(value)
        if _TOKEN_IN_PATH.search(text):
            return _TOKEN_IN_PATH.sub("REDACTED", text)
    except Exception:
        # Must never raise -- see _TokenRedactingFilter. Worst case here is a value
        # that fails to stringify passes through un-redacted, same as it would have
        # gone in unfiltered.
        pass
    return value


class _TokenRedactingFilter(logging.Filter):
    """Strip Telegram bot tokens out of every record before it reaches a handler.

    httpx logs the request URL as a lazy `%s` argument -- `logger.info('HTTP Request:
    %s %s "%s %d %s"', method, url, ...)` -- so the token lives in `record.args`, not
    in `record.msg`. A filter that only rewrote `msg` would look correct, pass a test
    built around a pre-formatted string, and redact nothing once httpx actually logs a
    request. `args` can be a tuple (the httpx case) or, for a caller using
    `%(name)s`-style formatting, a dict -- both are handled; anything else is left
    alone rather than guessed at.

    `filter()` always returns True: a filter that raises takes its record out and,
    depending on the handler, possibly more than that. This runs on every request the
    service makes for the life of the process, so a bug here must degrade to "did not
    redact", never to "broke logging".
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = _redact(record.msg)
            if isinstance(record.args, dict):
                record.args = {k: _redact(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(_redact(v) for v in record.args)
        except Exception:
            pass
        return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="notifier", description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one tick and exit")
    args = parser.parse_args(argv)

    # The filter is attached to the handler directly, rather than added to the root
    # logger after the fact, so there is no window -- and no second call site to keep
    # in sync -- where a handler exists without it. httpx logs at INFO with the token
    # in the request path (see api_url's comment); without this, that line reaches
    # docker logs / journald in plaintext on the very first poll.
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(_TokenRedactingFilter())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[handler],
    )

    try:
        cfg = config.load_config()
    except config.ConfigError as exc:
        # Loud and named. A notifier that starts and silently never sends is worse than
        # one that refuses to start.
        print(f"notifier: {exc}", file=sys.stderr)
        return 1

    state = load_state(cfg.state_path, datetime.datetime.now(datetime.UTC))
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        log.info("signal %s received, stopping after this tick", signum)

    if not args.once:
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)

    with httpx.Client() as client:
        last_refresh = None
        while True:
            now = datetime.datetime.now(datetime.UTC)
            due = _should_refresh(last_refresh, now, cfg.refresh_seconds)
            run_once(cfg, client, state, now, refresh=due)
            if due:
                last_refresh = now
            if args.once or stopping:
                return 0
            time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())

# Deadline notifier — design

**Date:** 2026-08-22
**Status:** approved, ready for an implementation plan

## Why

Missing a deadline costs a whole gameweek. The dashboard only helps someone who remembers to open
it, and the week it matters most is the week you are busy. Nothing in the app pushes; every page
waits to be visited.

The two games have separate clocks and one of them has a second, earlier clock. Classic FPL has a
gameweek deadline. Draft has the same gameweek deadline plus a waiver window that shuts a full day
before it — the one most easily forgotten, because nothing on the Draft site reminds you either.

This adds a small always-on process that sends a Telegram message a day before and two hours
before each of those moments.

## Scope

**In:** a standalone `notifier/` service that polls both official APIs, works out which deadlines
are approaching, and pushes merged Telegram alerts at 24h and 2h.

**Out:**

- Interactive bot commands. No `getUpdates` loop, no `/next`, no `/status`. Push only.
- Multiple users. One chat id from the environment. No subscriber table, no `/subscribe`.
- Draft `trades_time`. The Draft payload carries it and the design accommodates it, but it was not
  asked for. Adding it later is one entry in a list of kinds.
- Any content beyond the deadline itself. No squad summary, no transfer advice, no AI prose. The
  alert says what is due and when.
- Reading or writing `data/fpl.sqlite3`. The notifier shares no state with the dashboard.

## Independence

The notifier is a sibling of `app/`, not a part of it. It imports nothing from `app/` — not
`config`, not `fpl_client`, despite the overlap in what they fetch.

That duplication is deliberate. The dashboard's `fpl_client` exists to feed a sync into SQLite and
will change shape as the dashboard does; the notifier needs two fields out of two endpoints and
must keep working while nobody is touching it. Coupling them would mean a refactor for a Streamlit
page could silently stop the alerts, and the failure would be invisible until a deadline was
missed. Roughly thirty lines of overlap is a fair price for a service that cannot be broken from
elsewhere.

The two processes run independently. The dashboard can be down, mid-deploy, or uninstalled and the
notifier keeps sending.

## Architecture

```
notifier/
  __init__.py
  __main__.py      entrypoint: the tick loop, signal handling, wiring
  config.py        environment: token, chat id, timezone, intervals, paths
  sources.py       both APIs -> list[Moment]
  schedule.py      (moments, sent_keys, now) -> alerts to send, alerts to retire   PURE
  render.py        list[Alert] + tz -> the message text                             PURE
  state.py         one JSON file: sent keys + the last-good per-source moments
  telegram.py      sendMessage over httpx, with retries
```

| Piece | Purity | Tested with |
|---|---|---|
| `schedule.py` | pure | plain values, an injected `now` |
| `render.py` | pure | plain values, a fixed timezone |
| `sources.py` | network in, values out | `respx` against captured payloads |
| `telegram.py` | network out | `respx` |
| `state.py` | filesystem | `tmp_path` |
| `__main__.py` | wiring | one smoke test, one tick |

`schedule.py` holds every rule worth arguing about — which offsets fire, what merges, what is too
stale to send. It takes `now` as an argument and returns a list. No clock, no network, no disk. All
the interesting tests live there and none of them need mocking.

## Data

### `Moment`

```python
@dataclass(frozen=True)
class Moment:
    kind: str          # "deadline" | "waivers"
    gw: int
    when: datetime     # timezone-aware, UTC
    games: frozenset   # {"fpl"}, {"draft"}, or {"fpl", "draft"}
```

### Sources

| Game | Endpoint | Fields |
|---|---|---|
| Classic | `https://fantasy.premierleague.com/api/bootstrap-static/` | `events[].id`, `events[].deadline_time` |
| Draft | `https://draft.premierleague.com/api/bootstrap-static` | `events.data[].id`, `.deadline_time`, `.waivers_time` |

Both were called live on 2026-08-22 and both answered unauthenticated. Neither needs a team id, a
league id, or a cookie — deadlines are properties of the game, not of an entry. That is what keeps
the waiver alert cheap: no login to maintain.

Note the shape difference. Classic returns `events` as a list; Draft returns it as a dict with
`current`, `next`, and `data`, where `data` is the list. Each source function normalises to
`Moment` so nothing downstream knows the difference.

### Merging sources

Two moments with the same `kind` and the same UTC instant become one, with `games` unioned.

Live check on 2026-08-22: GW2 is `2026-08-28T17:30:00Z` in both games, and so are GW1 and GW3. In
practice, every gameweek deadline produces one merged moment rather than two. The code does not
assume that — the games have diverged before and a merge on exact equality handles either case
without a special branch.

Draft waivers produce their own moment, since `waivers_time` is a different instant and belongs to
Draft alone.

Each source's moments are written to the state file separately after a successful fetch, and read
back at startup. Per-source rather than merged, because the fallback below has to use a fresh half
alongside a cached half, and splitting a merged list back apart means guessing which game
contributed what. Merging happens on read, every tick, from whichever halves are current.

One file holds both the sent keys and this cache: they are written on the same schedule, and a
half-restored pair would be worse than either alone.

## Alerts

Two offsets per moment: **24 hours** and **2 hours**.

```python
@dataclass(frozen=True)
class Alert:
    moment: Moment
    offset_hours: int
```

An alert's state identity is one key **per game** it covers:
`{kind}:{gw}:{game}:{offset_hours}` — for example `waivers:2:draft:24`. A merged FPL+Draft deadline
alert therefore carries two keys, and writes both when it is sent.

Per game rather than one key per alert, because `merge` deliberately keeps the two games as separate
moments whenever they publish different instants for the same gameweek. Under a single
`{kind}:{gw}:{offset}` key those two moments would collide: whichever fired first would write the
key, and the other would find it already there and never send — losing exactly the divergence the
merge went to trouble to preserve. Per-game keys also make the reverse case safe, where the games
diverge *after* a merged alert has gone out: both keys are already spent, so neither half re-fires.

An alert is owed while **any** of its keys is unsent. Keys are written only after a successful
send, and keyed by gameweek rather than by instant, so a deadline the Premier League moves by an
hour is not mistaken for a new alert.

### What a normal gameweek actually looks like

Draft's `waivers_before_deadline_hours` is `24`, confirmed in the live `settings.transactions`
payload, and the GW2 numbers bear it out: waivers `2026-08-27T17:30:00Z`, deadline
`2026-08-28T17:30:00Z`.

Given a waiver moment always sits 24 hours before its deadline moment, the four alert times per
gameweek land at `D-48h`, `D-26h`, `D-24h` and `D-2h` — four distinct instants. For GW2, in London
time:

| When | Message |
|---|---|
| Wed 26 Aug, 18:30 | GW2 waiver window closes in 24 hours |
| Thu 27 Aug, 16:30 | GW2 waiver window closes in 2 hours |
| Thu 27 Aug, 18:30 | GW2 deadline in 24 hours |
| Fri 28 Aug, 16:30 | GW2 deadline in 2 hours |

Four pings a gameweek, none of them redundant. Note the third: the 24-hour deadline warning fires
at the exact instant the waiver window shuts, which is the schedule doing its job rather than a
collision to resolve.

### Rule: alerts due in the same tick merge into one message

The table above holds only while the published schedule holds. FPL reschedules deadlines — for
international breaks, for postponements, for TV. A moved deadline can put two alerts in the same
minute, and sending them as separate messages would mean two notifications a second apart.

So the renderer takes a list of alerts, not one alert, and emits a single message with one line
each. On an ordinary week that list has exactly one element. This is a defensive path, not the
common one, and it is cheap: the alternative is a special case that only ever runs on the week
something has already gone unusual.

### Rule: only the most urgent alert for a moment is sent

Both offsets for one moment can come due in the same tick — on a first run, or on a restart after
an outage longer than 22 hours. The 24-hour trigger passed while the process was down, its moment
is still ahead, so the late-send rule below would fire it. Sent as written, it says "GW2 deadline
in 24 hours" about a deadline two hours away.

So when several offsets for the same moment are due at once, the smallest is sent and the larger
ones are retired. A message is then never wrong about how much time is left, which is the one thing
this service exists to be right about.

This does not touch a genuinely late alert that arrives alone. Down for three hours across the
24-hour trigger, back up with 21 hours to spare, and the 24-hour alert still goes — "in 24 hours"
is approximately true and the information is still useful. Only a *superseded* alert is dropped.

### Rule: a trigger whose moment has passed is suppressed

If the process is down when a trigger time passes, the alert is sent on restart **only if the
moment itself is still in the future**. A 2-hour warning for a deadline that passed yesterday is
noise, and a restart after a long outage would otherwise deliver a burst of them at once.

Suppressed alerts are still written to state, so a second restart does not re-evaluate them.

### Rendering

Times render in `Europe/London` by default, overridable with `NOTIFIER_TZ`. London is the right
default because it is the timezone the official sites quote deadlines in, so the message matches
what you see when you click through.

Single alert:

```
⏰ GW2 deadline in 2 hours
FPL + Draft · Fri 28 Aug, 18:30 BST
```

Two alerts in one tick, which happens only when a deadline has been moved:

```
⏰ Two reminders

GW2 waiver window closes in 2 hours
Draft · Thu 27 Aug, 18:30 BST

GW2 deadline in 24 hours
FPL + Draft · Fri 28 Aug, 18:30 BST
```

The `games` line names the games the moment belongs to, so a divergence between FPL and Draft is
visible in the message rather than hidden by the merge.

## The tick loop

```
every POLL_SECONDS (default 60):
    if deadlines older than REFRESH_SECONDS (default 3600):
        refetch both sources; on success, write the disk cache
    due = schedule.due_alerts(moments, state.sent_keys(), now())
    if due:
        send one merged message
        on success: state.mark(due)
```

A minute of granularity against a two-hour warning is fine, and the loop body is a no-op when
nothing is due. Refetching hourly rather than per tick keeps the load on the official APIs at 48
requests a day while still noticing a moved deadline well before any alert for it.

## Failure handling

| Failure | Behaviour |
|---|---|
| Either API fetch fails | Keep the last-good moments from the disk cache, log, retry on the next refresh. A dead API does not stop pending alerts from firing. |
| No disk cache and the first fetch fails | Log and retry. Nothing to send yet; no alert is lost, because none was computable. |
| One API succeeds, the other fails | Use the fresh half and the cached half. A Draft outage must not suppress an FPL deadline. |
| Telegram send fails | Three attempts, exponential backoff (1s, 4s, 16s). State is **not** written, so the next tick retries. |
| Telegram fails all retries | Log. The alert is retried every tick until it succeeds or its moment passes and stale suppression retires it. |
| Deadline moved after its alert was sent | Not resent — the key is per gameweek, not per timestamp. Logged when a cached instant changes. Accepted: the alternative resends on every cosmetic reschedule. |
| State file missing or corrupt | Treat as empty. Stale suppression then retires everything already past, so a lost state file costs at most the alerts still genuinely pending. |

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Required. From BotFather. |
| `TELEGRAM_CHAT_ID` | — | Required. Your own chat with the bot. |
| `NOTIFIER_TZ` | `Europe/London` | Timezone the messages render in. |
| `NOTIFIER_POLL_SECONDS` | `60` | Tick interval. |
| `NOTIFIER_REFRESH_SECONDS` | `3600` | How often the APIs are refetched. |
| `NOTIFIER_STATE_PATH` | `data/notifier_state.json` | Sent keys and the moments cache. |

Startup fails loudly with a named variable if the token or chat id is missing. A notifier that
silently does nothing is worse than one that refuses to start.

Both new variables go in `.env.example` with the BotFather steps written out. `.gitignore` already
covers `.env` and every variant. It does **not** cover the new state file — `data/` is only
ignored for `*.sqlite3` and `*.db` — so `data/notifier_state.json` is added to it. The file holds
nothing secret, but it is machine-local and would conflict on every pull.

## Running it

Foreground, for development:

    .venv/bin/python -m notifier

For the always-on box, a unit file is committed as a template rather than installed:
`notifier/deploy/fpl-notifier.service` for systemd, with `Restart=always`. Restarting freely is
safe precisely because state is on disk and stale suppression exists.

## Testing

`pytest` and `respx`, both already dev dependencies. Payload fixtures are trimmed captures of the
real responses taken on 2026-08-22, kept under `tests/notifier/fixtures/`.

Cases that must be covered:

- Classic and Draft deadlines at the same instant merge to one moment with both games.
- Classic and Draft deadlines at different instants stay two moments.
- Draft's `events.data` shape parses; classic's `events` list shape parses.
- Two alerts falling in one tick, after a moved deadline, render as one message.
- A cold start two hours before a deadline sends only the two-hour alert, not both.
- A superseded alert is retired, so it cannot fire later on its own.
- Two games diverged on one gameweek keep separate keys, so both alerts still fire.
- A merged alert writes both games' keys, so the pair does not re-fire on the next tick.
- On an unmoved schedule, the four alerts for a gameweek fire at four distinct times.
- An alert already in state is not resent.
- A trigger whose moment has passed is suppressed and marked.
- A trigger whose moment is still ahead is sent late after a restart.
- A failed Telegram send leaves state unwritten; the next tick retries.
- Telegram retries back off and give up after three attempts.
- One source failing falls back to cache for that source only.
- A corrupt state file is treated as empty without raising.
- A deadline in the BST/GMT changeover week renders with the right offset and abbreviation.

## Known limitations

Recorded during review and deliberately left as they are. None is reachable in normal operation;
they are here so the next reader does not have to rediscover them.

- **A deadline moved by more than a month can produce a second alert.** Sent keys are stamped with
  their moment's instant and forgotten 30 days after it. If the Premier League postponed a
  gameweek by more than that, the key would already be gone and the alert would fire again. This
  is a deviation from "keyed by gameweek, so a rescheduled deadline is not resent" above, in the
  one case where the reschedule outlives the memory of it. A duplicate reminder is the harmless
  direction to fail in.
- **Upgrading from a state file written before pruning costs at most one duplicate.** Those files
  store `sent` as a list rather than a map, which the loader cannot date and so discards. On the
  first tick after upgrading, an alert already delivered for a still-future moment may be sent
  once more. Bounded to that one tick.
- **A `Moment` with an empty `games` set would never alert.** It would yield no keys, and an alert
  with no keys reads as already sent. Unreachable: both parsers construct `games` non-empty, `merge`
  only unions non-empty sets, and the state loader rejects a cached moment whose `games` is not a
  non-empty list. Worth remembering before adding a third game.
- **`render` raises on an unrecognised `kind`.** `_WHAT[kind]` is a bare lookup, which is
  inconsistent with that module's "return empty rather than raise" contract elsewhere. Unreachable:
  `kind` comes from a two-entry literal in `sources`.
- **Shutdown can take one more tick.** `time.sleep` resumes after a signal handler returns (PEP
  475), so a `SIGTERM` mid-sleep waits out the remaining `poll_seconds` and runs a final tick before
  exiting. A tick is idempotent and this is well inside systemd's default `TimeoutStopSec`.
- **A basic group that migrates to a supergroup stops receiving alerts, silently.** Migration
  changes the chat id from `-123…` to `-100…`, and a send to the dead id answers 400, which
  `telegram.py` classifies as permanent — so it logs once, gives up, and no further alert for that
  gameweek is attempted. Telegram's response carries the new id in `parameters.migrate_to_chat_id`,
  so following it automatically is possible and was deliberately not built: the deployment this was
  written for uses a basic group nobody is changing. If alerts ever stop for no visible reason,
  check whether the group was upgraded and update `TELEGRAM_CHAT_ID`.

## Addendum: AI banter from live league state (2026-08-27)

The banter above is twenty fixed lines. This adds a second source for the same one-line
slot: a line written per alert from the mini-league's actual state.

**Data.** `league.py` fetches, by league id, from endpoints all confirmed answering
unauthenticated on 2026-08-27:

| Endpoint | Gives |
|---|---|
| `/api/leagues-classic/{id}/standings/` | classic table |
| `/api/entry/{id}/transfers/` | one manager's transfers, all season |
| `/api/league/{id}/details` | draft table, entries, H2H record |
| `/api/draft/league/{id}/transactions` | every waiver and free-agent move in the league |

The draft *per-entry* transactions endpoint answers 403 without a session cookie; the
league-level one carries the same moves for everybody and needs no login, which is why
it is the one used. Classic publishes transfers per entry, so a table of N costs N
requests — capped at `MAX_TRANSFER_FETCHES = 12`, since a mini-league of mates is far
under it and a pasted overall-leaderboard id would otherwise be hundreds of requests.
Ten most recent moves survive per league.

**Rejected waiver claims are kept deliberately.** Being outbid on a waiver is the most
mockable thing either API publishes, and the prompt marks them `REJECTED` explicitly —
a model given only the move cannot tell it failed.

**Aliases.** A handle is linked to its league row by a configured name, which comes
either from `NOTIFIER_ROSTER`'s third field (`handle:fpl_name:team`) or from
`NOTIFIER_BANTER_ALIASES`; where both name one handle the alias wins, since a variable
whose only job is to override has to override. `NOTIFIER_BANTER_ALIASES` is
comma-separated `@handle=Manager Name`
(equals rather than colon: a colon inside a football-website display name is likelier
than an equals sign). Linked in two passes — exact on the normalised full name, then a
single shared word of four letters or more — so a configured "Tomas Harington" still
finds the API's "Tomas Harrington", while two mates sharing a first name resolve to
whoever spelled the surname the API's way. A configured alias always beats a letter-match
guess.

**Target.** `ai_banter.choose_target` picks one manager at random from the live table,
never the same one twice running, deduplicated across the two games so whoever plays
both is not twice as likely to be picked. A roster handle is used to address them when
`link_roster` can match it to their manager or team name (so the mention notifies them);
otherwise their API name is used. Matching is on letters only and conservative on
purpose: a wrong link aims a personal joke at the wrong person and tags them in it.
There is deliberately no config mapping handles to entry ids.

**Two id spaces, one person.** The games issue a manager a *different* entry id, and
each keys its moves by its own. `Target.entries` therefore holds one `(game, entry)` pair
per game and `describe` resolves per snapshot. Getting this wrong is not cosmetic: with a
single id, a real league's target had their own rejected waiver printed under "other
managers' moves" while the prompt asserted they had made no moves at all.

**Draft PL scores two ways.** `league.scoring` is `"h"` (head-to-head) or `"c"`
(classic). The standings key `total` means league points in the first and accumulated
score in the second, and the H2H keys (`matches_won`, `points_for`) are simply absent
from a classic-scoring league, and real ones are out there. `parse_draft_table` branches on the
payload's own `scoring`, and `describe` labels the league accordingly, so a model is
never invited to be rude about a fixture that was never played.

**Failure handling.** Every path degrades to the twenty fixed lines: no key, no league
id, `NOTIFIER_BANTER_AI=off`, a league API down, no usable table, OpenRouter refusing or
out of credit, a reply in an unexpected shape, an empty completion. `__main__._ai_banter`
holds one broad `except` for the same reason `_append_banter` does — an alert must never
be lost to a joke — and mutates `state` only once a line exists, so a failure costs a
punchline and not the cooldown or the target rotation.

**Cost.** `ai_banter.COOLDOWN` is 15 minutes, persisted as `banter_ai_last_at` so a
deploy's restart cannot reset the budget. Four alerts a gameweek would not need it;
`/nextdeadline` would, since anyone in the chat can type it and the operator pays.

**Model choice.** `NOTIFIER_BANTER_MODEL` overrides the shared `OPENROUTER_MODEL` so
the banter and the dashboard's prose can differ. Every request carries
`reasoning: {enabled: false}`; measured on 2026-08-27 against
`deepseek/deepseek-v4-pro-0813`:

| | reasoning tokens | cost per line |
|---|---|---|
| default | 349–784 | $0.0015–$0.0027 |
| `reasoning: {enabled: false}` | 0 | ~$0.0002 |

The key was `anthropic/claude-sonnet-5` and `openai/gpt-4o-mini` both answering 200 with
the same flag set — OpenRouter drops it for models with no such mode, so it is sent
unconditionally rather than per-model. `MAX_TOKENS = 300` for the same reason a
reasoning model needs it: thinking bills against the budget before the line is written,
and at 200 that model returned `content: null` having spent all of it.

### Known limitations of this part

- **Nobody's transfers are visible before their first one.** Classic publishes transfers
  per entry and returns `[]` until a move is made, so the first alert of a season has
  only the table to work from. The prompt says so explicitly rather than leaving the
  model to guess.
- **The classic table is page one only.** `standings.results` is paginated at 50 and the
  next page is not fetched. A mini-league is well under that; a large league is roasted
  about its top 50.
- **An unmapped handle with no textual relation to its owner's name still cannot be
  linked.** `NOTIFIER_BANTER_ALIASES` closes this for anyone configured; without an entry
  the guess is whole-string then per-word against manager and team name, which catches
  `@rexmarlow`/"Rex Marlow" but not `@nine_iron`/"Ada Lovelace". Unmapped and
  unmatched, they are still roasted — by API name, with no mention.
- **An alias maps to a name, not an id, so a rename breaks it.** A manager who changes
  the name on their FPL account silently loses their mention until the variable is
  updated. Taken deliberately: the name is on the page the operator is already reading,
  while the entry id has to be dug out of an API response.
- **A reasoning model can still return nothing.** `reasoning: {enabled: false}` is a
  request, not a guarantee, and a model that ignores it can spend `MAX_TOKENS` thinking
  and answer `content: null`. That path raises `BanterError` carrying the finish reason
  and usage, falls back to the fixed lines, and is not retried — the fix is a setting,
  not another call.
- **The model can still misread its own facts.** Observed in testing: an out-player
  named as the winner of a waiver the target lost. The prompt bans invented facts, and
  nothing verifies the joke against the data it was given. Since 2026-12-28 the move and
  its verdict are fixed in code, but the model still embellished one line in a dozen.

### Facts, history and /explainlast (2026-12-28)

First feedback from the group: a joke mocked a swap that had just earned six points, and
called a voided backup claim a lost waiver. Nobody wanted an explanation so much as for
it to stop being wrong, so the facts came first and the command second.

- **Verdicts are computed, not written.** `league.py` reads each finished gameweek's
  points and `ai_banter.pick_move` chooses the costliest move not yet joked about. The
  points are the player's in that one gameweek, bench or not, before any transfer hit.
- **`result: "do"` is not a loss.** It marks a backup claim voided by the manager's own
  better one. Those are dropped; only `di`, where a rival got the player, is a loss.
- **History is SQLite, not Postgres.** It ships with Python, sits on the volume that
  already exists, and holds a handful of rows a week. Postgres would add a driver, a
  network and credentials for the same thing.
- **`/explainlast` involves no model.** An explanation that could itself be invented
  would not answer the complaint. It only reads back the chat that is asking.

### /blame (2026-12-28)

- **Nobody recognised means silence**, not a fallback to the sender: a typo should not
  turn the joke on whoever made it.
- **The last finished gameweek, not the live one.** Mid-match, a player yet to kick off
  looks the same as one who scored nothing.
- **No cooldown, an hourly cap.** Piling on is the point of the command, so the alerts'
  15-minute cooldown is neither consulted nor reset. The cap bounds the bill instead.
- **Dark about the squad, never about people.** The prompt rules out real deaths,
  disasters, crime, war and self-harm. That is an instruction to a model, not a filter.

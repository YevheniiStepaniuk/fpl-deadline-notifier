"""Live mini-league state from both official APIs, normalised for the banter prompt.

`sources.py` fetches deadlines, which are properties of the *game* -- no league, no
entry, no cookie. This module is the opposite: everything here is keyed by a league id
the operator supplies, and it exists only to give the AI banter something true to be
rude about. Kept separate from `sources.py` for that reason -- a failure here costs a
punchline, a failure there costs an alert.

All endpoints below were called unauthenticated on 2026-08-27 and answered:

    /api/leagues-classic/{id}/standings/     classic table
    /api/entry/{id}/transfers/               one classic manager's transfers, all season
    /api/league/{id}/details                 draft table, entries, H2H matches
    /api/draft/league/{id}/transactions      every waiver and free-agent move in the league
    /api/event/{gw}/live                     every player's points in one gameweek, both games

Draft's *per-entry* transaction endpoint (`/api/draft/entry/{id}/transactions`) answers
403 without a session cookie, which is why the league-level one is used instead: it
carries the same moves for everybody at once and needs no login.
"""

import dataclasses
import logging
from collections.abc import Sequence

import httpx

FPL_API = "https://fantasy.premierleague.com/api"
DRAFT_API = "https://draft.premierleague.com/api"

TIMEOUT = 15.0

# How many managers' classic transfer histories to pull. Classic publishes transfers
# per entry, so a table of N costs N requests; a mini-league of mates is far under this
# and a leaderboard someone pasted the id of by mistake is not worth 500 requests.
MAX_TRANSFER_FETCHES = 12

# How many moves survive per manager, all from the last gameweek they moved in. Per
# manager because a league-wide cap lets one busy waiver round push somebody else's moves
# out entirely, and the prompt then describes them as having made none.
RECENT_MOVES = 10

log = logging.getLogger("notifier")


@dataclasses.dataclass(frozen=True)
class Standing:
    """One row of a league table, in whichever terms that game keeps score.

    `gw_points`/`total_points` are the classic currency; `record` ("2-1-0") and
    `league_points` are draft's. Both games fill `manager`/`team_name`, and neither is
    guaranteed non-empty -- a manager who never renamed their team still has a name,
    but the field is other people's data and not worth crashing a joke over.
    """

    entry: int | None
    manager: str
    team_name: str
    rank: int | None
    gw_points: int | None = None
    total_points: int | None = None
    record: str | None = None
    league_points: int | None = None
    points_for: int | None = None


@dataclasses.dataclass(frozen=True)
class Move:
    """One transfer (classic) or waiver/free-agent claim (draft).

    `accepted` is only ever False on the draft side: a waiver claim can lose to a
    higher priority and be rejected, which is funnier than a successful one and the
    single best reason to bother fetching moves at all.
    """

    entry: int | None
    gw: int | None
    player_in: str
    player_out: str
    kind: str  # "transfer" | "waiver" | "free agent"
    accepted: bool = True
    when: str | None = None  # ISO8601 as published
    element_in: int | None = None
    element_out: int | None = None
    # What each player scored in `gw`. None until that gameweek has finished: a half
    # -played one would call a move bad before the player had kicked a ball.
    points_in: int | None = None
    points_out: int | None = None

    @property
    def gain(self) -> int | None:
        """Points the swap was worth, or would have been worth for a lost claim."""
        if self.points_in is None or self.points_out is None:
            return None
        return self.points_in - self.points_out


@dataclasses.dataclass(frozen=True)
class LeagueSnapshot:
    game: str  # "fpl" | "draft"
    league_id: int
    league_name: str
    table: tuple[Standing, ...]
    moves: tuple[Move, ...]  # newest first, at most RECENT_MOVES per manager
    # How the league keeps score: "h2h" or "classic". Only ever meaningful for draft --
    # a Draft PL league can be either, and the two publish *different standings fields*
    # (see parse_draft_table). Classic FPL leagues are always "classic". Defaulted so
    # existing construction of this dataclass keeps working.
    scoring: str = "classic"


def _get(client: httpx.Client, url: str) -> dict | list:
    response = client.get(url, timeout=TIMEOUT)
    response.raise_for_status()
    return response.json()


def element_names(bootstrap: dict) -> dict[int, str]:
    """Player id -> short display name, for either game's bootstrap.

    Both games publish `elements` with a `web_name`, so one function serves both. A
    missing name is skipped rather than defaulted: `_name` below renders an unknown id
    as "someone", which reads better in a joke than "None" or a bare number.
    """
    elements = bootstrap.get("elements")
    if not isinstance(elements, list):
        return {}
    return {
        element["id"]: element.get("web_name") or ""
        for element in elements
        if isinstance(element, dict) and element.get("id") is not None
    }


def _name(names: dict[int, str], element_id: object) -> str:
    if not isinstance(element_id, int):
        return "someone"
    return names.get(element_id) or "someone"


def latest_round(moves: Sequence[Move]) -> tuple[Move, ...]:
    """Each manager's moves from the last gameweek they moved in, order preserved."""
    last_gw: dict[int | None, int] = {}
    for move in moves:
        last_gw[move.entry] = max(last_gw.get(move.entry, 0), move.gw or 0)
    kept: list[Move] = []
    count: dict[int | None, int] = {}
    for move in moves:
        if (move.gw or 0) == last_gw[move.entry] and count.get(move.entry, 0) < RECENT_MOVES:
            count[move.entry] = count.get(move.entry, 0) + 1
            kept.append(move)
    return tuple(kept)


def finished_gameweeks(bootstrap: dict) -> set[int]:
    """Gameweeks whose points are final. FPL publishes `events` as a list, Draft as
    `{"data": [...]}`."""
    events = bootstrap.get("events")
    if isinstance(events, dict):
        events = events.get("data")
    if not isinstance(events, list):
        return set()
    return {e["id"] for e in events if isinstance(e, dict) and e.get("finished") and "id" in e}


def parse_points(payload: dict) -> dict[int, int]:
    """One gameweek's live payload -> player id -> points. FPL publishes `elements` as a
    list of rows, Draft as a dict keyed by the id as a string."""
    elements = payload.get("elements")
    if isinstance(elements, dict):
        rows = list(elements.items())
    elif isinstance(elements, list):
        rows = [(row["id"], row) for row in elements]
    else:
        return {}
    return {int(element): row["stats"]["total_points"] for element, row in rows}


def _with_points(
    client: httpx.Client, live_url: str, moves: Sequence[Move], finished: set[int]
) -> tuple[Move, ...]:
    """Fill in what both players of each move scored. One request per finished gameweek.

    Best-effort: a gameweek that cannot be fetched leaves its moves without points, which
    the prompt reports as "result not known yet" rather than guessing at.
    """
    points: dict[int, dict[int, int]] = {}
    for gw in {m.gw for m in moves if m.gw in finished}:
        try:
            points[gw] = parse_points(_get(client, live_url.format(gw=gw)))
        except Exception as exc:
            log.warning("points for GW%s skipped: %s", gw, exc)
    return tuple(
        dataclasses.replace(
            move,
            points_in=points.get(move.gw, {}).get(move.element_in),
            points_out=points.get(move.gw, {}).get(move.element_out),
        )
        for move in moves
    )


# ------------------------------------------------------------------ classic (FPL)


def parse_classic_table(payload: dict) -> tuple[str, tuple[Standing, ...]]:
    """The classic standings payload -> league name and rows.

    Raises on a payload with no rows, for the same reason `sources.parse_fpl` does: an
    empty table is indistinguishable from a maintenance page returned with a 200, and
    the caller's fallback (the static banter lines) is a better answer than a prompt
    describing a league of nobody.
    """
    results = payload.get("standings", {}).get("results") if isinstance(payload.get("standings"), dict) else None
    if not isinstance(results, list) or not results:
        raise ValueError("classic standings payload has no usable `standings.results` list")
    rows = tuple(
        Standing(
            entry=row.get("entry"),
            manager=(row.get("player_name") or "").strip(),
            team_name=(row.get("entry_name") or "").strip(),
            rank=row.get("rank"),
            gw_points=row.get("event_total"),
            total_points=row.get("total"),
        )
        for row in results
        if isinstance(row, dict)
    )
    name = (payload.get("league", {}) or {}).get("name") or f"league {payload.get('league', {}).get('id')}"
    return name, rows


def parse_classic_transfers(payload: object, names: dict[int, str], entry: int | None) -> tuple[Move, ...]:
    """One entry's transfer list -> moves, newest first.

    The endpoint returns a bare list, newest first already, and an empty list is
    normal rather than suspect: before the first deadline of the season nobody has
    transferred anybody.
    """
    if not isinstance(payload, list):
        return ()
    return tuple(
        Move(
            entry=entry,
            gw=row.get("event"),
            player_in=_name(names, row.get("element_in")),
            player_out=_name(names, row.get("element_out")),
            kind="transfer",
            when=row.get("time"),
            element_in=row.get("element_in"),
            element_out=row.get("element_out"),
        )
        for row in payload
        if isinstance(row, dict)
    )


def fetch_classic(client: httpx.Client, league_id: int) -> LeagueSnapshot:
    """Classic table plus each manager's recent transfers. Raises if the table fails.

    Transfers are best-effort per manager: one entry answering 404 (a deleted team) or
    timing out costs that manager's moves, not the snapshot. The table is what the
    prompt cannot do without.
    """
    league_name, table = parse_classic_table(_get(client, f"{FPL_API}/leagues-classic/{league_id}/standings/"))
    bootstrap = _get(client, f"{FPL_API}/bootstrap-static/")
    names = element_names(bootstrap)

    moves: list[Move] = []
    for row in table[:MAX_TRANSFER_FETCHES]:
        if row.entry is None:
            continue
        try:
            payload = _get(client, f"{FPL_API}/entry/{row.entry}/transfers/")
        except Exception as exc:
            log.info("classic transfers for entry %s skipped: %s", row.entry, exc)
            continue
        moves.extend(parse_classic_transfers(payload, names, row.entry))

    # Sorted across managers, newest first. `when` is an ISO8601 string in UTC for
    # every row the API publishes, so a lexical sort is a chronological one; a row
    # missing it sinks to the bottom rather than raising on a None comparison.
    moves.sort(key=lambda m: (m.when or "", m.gw or 0), reverse=True)
    recent = _with_points(
        client, FPL_API + "/event/{gw}/live/", latest_round(moves), finished_gameweeks(bootstrap)
    )
    return LeagueSnapshot("fpl", league_id, league_name, table, recent)


# ------------------------------------------------------------------------- draft


def parse_draft_table(payload: dict) -> tuple[str, tuple[Standing, ...], dict[int, int], str]:
    """The draft league details payload -> name, rows, league_entry -> entry_id, scoring.

    Draft keeps two ids per manager: `league_entry` (their row in *this* league) and
    `entry_id` (their team, league-independent). Standings and matches reference the
    former, transactions the latter, so the mapping between them has to come back out
    of here or the moves cannot be attributed to anybody.
    """
    entries = payload.get("league_entries")
    standings = payload.get("standings")
    if not isinstance(entries, list) or not isinstance(standings, list) or not standings:
        raise ValueError("draft details payload has no usable `standings`/`league_entries`")

    by_league_entry = {e.get("id"): e for e in entries if isinstance(e, dict)}
    rows = []
    for row in standings:
        if not isinstance(row, dict):
            continue
        entry = by_league_entry.get(row.get("league_entry")) or {}
        manager = " ".join(
            part for part in (entry.get("player_first_name"), entry.get("player_last_name")) if part
        ).strip()
        won, drawn, lost = row.get("matches_won"), row.get("matches_drawn"), row.get("matches_lost")
        h2h = None not in (won, drawn, lost)
        # The same `total` key means two different things depending on the mode: league
        # points from won/drawn matches in a head-to-head league, and plain accumulated
        # score in a classic-scoring one. Reading it as the wrong one puts "53 league
        # pts" next to a league that plays no matches -- a number the model would then
        # be rude about having invented.
        rows.append(
            Standing(
                entry=entry.get("entry_id"),
                manager=manager,
                team_name=(entry.get("entry_name") or "").strip(),
                rank=row.get("rank"),
                gw_points=None if h2h else row.get("event_total"),
                total_points=None if h2h else row.get("total"),
                record=f"{won}-{drawn}-{lost}" if h2h else None,
                league_points=row.get("total") if h2h else None,
                points_for=row.get("points_for") if h2h else None,
            )
        )
    name = (payload.get("league", {}) or {}).get("name") or f"league {payload.get('league', {}).get('id')}"
    # `scoring` is Draft's own single letter: "h" for head-to-head, "c" for classic.
    # Taken from the payload rather than inferred from the rows, so an empty table at
    # the very start of a season still labels the league correctly.
    scoring = "h2h" if (payload.get("league", {}) or {}).get("scoring") == "h" else "classic"
    return name, tuple(rows), {
        e.get("id"): e.get("entry_id") for e in entries if isinstance(e, dict) and e.get("entry_id")
    }, scoring


# Draft's own single letters, spelled out for the prompt. Anything unrecognised keeps
# the raw code rather than being dropped -- a new kind appearing is worth seeing in a
# log or a joke, not silently becoming "transfer".
_DRAFT_KINDS = {"w": "waiver", "f": "free agent", "t": "trade"}


def parse_draft_transactions(payload: dict, names: dict[int, str]) -> tuple[Move, ...]:
    """Every waiver and free-agent move in the league -> moves, newest first.

    `result` is one of three codes, checked against a full half-season of a real league:

        a    accepted
        di   denied, player *in*: a rival's claim took him first. A genuine loss, and
             kept deliberately -- it is the most mockable thing in the payload.
        do   denied, player *out*: a backup claim, voided because the same manager's
             higher-priority claim had already used that squad slot. Nobody lost
             anything, so it is dropped. It used to be reported as a lost waiver.

    An unrecognised code is dropped too: there is no true sentence to write about it.
    """
    rows = payload.get("transactions")
    if not isinstance(rows, list):
        return ()
    moves = [
        Move(
            entry=row.get("entry"),
            gw=row.get("event"),
            player_in=_name(names, row.get("element_in")),
            player_out=_name(names, row.get("element_out")),
            kind=_DRAFT_KINDS.get(row.get("kind"), str(row.get("kind"))),
            accepted=row.get("result") == "a",
            when=row.get("added"),
            element_in=row.get("element_in"),
            element_out=row.get("element_out"),
        )
        for row in rows
        if isinstance(row, dict) and row.get("result") in ("a", "di")
    ]
    moves.sort(key=lambda m: (m.when or "", m.gw or 0), reverse=True)
    return tuple(moves)


def fetch_draft(client: httpx.Client, league_id: int) -> LeagueSnapshot:
    """Draft table plus the league's recent waiver traffic. Raises if the table fails."""
    league_name, table, _, scoring = parse_draft_table(
        _get(client, f"{DRAFT_API}/league/{league_id}/details")
    )
    bootstrap = _get(client, f"{DRAFT_API}/bootstrap-static")
    names = element_names(bootstrap)

    moves: tuple[Move, ...] = ()
    try:
        moves = parse_draft_transactions(_get(client, f"{DRAFT_API}/draft/league/{league_id}/transactions"), names)
    except Exception as exc:
        log.info("draft transactions for league %s skipped: %s", league_id, exc)

    recent = _with_points(
        client, DRAFT_API + "/event/{gw}/live", latest_round(moves), finished_gameweeks(bootstrap)
    )
    return LeagueSnapshot("draft", league_id, league_name, table, recent, scoring)


def fetch_snapshots(
    client: httpx.Client,
    fpl_league_id: int | None,
    draft_league_id: int | None,
) -> tuple[LeagueSnapshot, ...]:
    """Whichever leagues are configured and answering.

    Never raises: one game 500ing must not cost the other's joke, and no league at all
    returns () so the caller falls back to the static lines rather than prompting a
    model with nothing.
    """
    snapshots = []
    for league_id, fetch in ((fpl_league_id, fetch_classic), (draft_league_id, fetch_draft)):
        if not league_id:
            continue
        try:
            snapshots.append(fetch(client, league_id))
        except Exception as exc:
            log.warning("league snapshot via %s failed: %s", fetch.__name__, exc)
    return tuple(snapshots)


# ------------------------------------------------------------------------- squads


@dataclasses.dataclass(frozen=True)
class SquadPlayer:
    name: str
    position: str
    points: int  # his own, before any captain multiplier
    season_points: int
    counted: bool  # False: left on the bench, so the points were wasted
    multiplier: int  # 2 for a captain, 3 for a triple captain


@dataclasses.dataclass(frozen=True)
class Squad:
    """One manager's team in the last finished gameweek, and how their season has gone."""

    game: str  # "fpl" | "draft"
    gw: int
    points: int | None
    players: tuple[SquadPlayer, ...]
    weeks: tuple[tuple[int, int], ...]  # (gameweek, points), finished ones only
    past_seasons: tuple[tuple[str, int], ...] = ()  # FPL only


_POSITIONS = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}


def parse_squad(
    game: str, gw: int, bootstrap: dict, live: dict, picks: dict, history: dict
) -> Squad:
    """Both games' payloads -> one shape.

    They differ in two places. FPL marks a benched player with `multiplier: 0` (and a
    bench-boosted one with 1), while Draft gives everybody 1 and says it by position. And
    FPL calls the list of gameweeks `current` where Draft calls it `history`.
    """
    elements = {e["id"]: e for e in bootstrap["elements"]}
    points = parse_points(live)
    finished = finished_gameweeks(bootstrap)
    players = []
    for pick in picks["picks"]:
        element = elements[pick["element"]]
        players.append(
            SquadPlayer(
                name=element.get("web_name") or "someone",
                position=_POSITIONS.get(element.get("element_type"), "?"),
                points=points.get(pick["element"], 0),
                season_points=element.get("total_points") or 0,
                counted=pick["multiplier"] > 0 if game == "fpl" else pick["position"] <= 11,
                multiplier=pick["multiplier"],
            )
        )
    weeks = tuple(
        (row["event"], row["points"])
        for row in history.get("current" if game == "fpl" else "history") or []
        if row.get("event") in finished
    )
    past = tuple((row["season_name"], row["total_points"]) for row in history.get("past") or [])
    return Squad(game, gw, dict(weeks).get(gw), tuple(players), weeks, past)


def fetch_squad(client: httpx.Client, game: str, entry: int) -> Squad:
    """One manager's squad. Raises on any failure: unlike an alert, somebody asked for
    this one and gets told it did not work.

    The last *finished* gameweek, not the live one: mid-match, a player who has not kicked
    off yet is indistinguishable from one who scored nothing.
    """
    api, slash = (FPL_API, "/") if game == "fpl" else (DRAFT_API, "")
    bootstrap = _get(client, f"{api}/bootstrap-static{slash}")
    finished = finished_gameweeks(bootstrap)
    if not finished:
        raise ValueError("no gameweek has finished yet")
    gw = max(finished)
    picks = f"{api}/entry/{entry}/event/{gw}" + ("/picks/" if game == "fpl" else "")
    return parse_squad(
        game,
        gw,
        bootstrap,
        _get(client, f"{api}/event/{gw}/live{slash}"),
        _get(client, picks),
        _get(client, f"{api}/entry/{entry}/history{slash}"),
    )

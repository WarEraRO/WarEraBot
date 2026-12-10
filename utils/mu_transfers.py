"""mu_transfers: the pure part of a military unit's fight/eco transfer board.

A unit whose ``military_units[]`` entry has ``threadIds.battleManagementId`` gets one board in that thread. It
lists the players who will switch to fight (join the unit) and the players who will switch to eco (join a
collaborator unit), each with the day they must move. The collaborator units are the other configured units
that share the unit's ``channelId``. A player may come from the board's unit, from a collaborator unit or
from outside (another unit or none); only the first two free a place.

This module makes no API or Discord calls. It holds the board state, its encoding in the board's title link
(so the state survives a restart without the database), the free-place arithmetic and the embed.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from urllib.parse import unquote

import discord

from config import config

CUSTOM_ID_PREFIX = "mu_transfers"
THREAD_KEY = "battleManagementId"
MU_URL = "https://app.warera.io/mu/"
STATE_PARAM = "mt"
STATE_VERSION = "1"
FIGHT = "f"
ECO = "e"
LISTS = (FIGHT, ECO)
# one board lists at most this many players (the Remove form's menu holds 25 options)
MAX_ENTRIES = 25
# days offered in the Add form's date menu, today included (Discord's menu limit)
DATE_CHOICES = 25
DATE_FORMAT = "%Y%m%d"
# the user's cap for one embed (Discord allows 6000); field values are capped at 1024, fields at 25
EMBED_LIMIT = 4000
FIELD_LIMIT = 1024
MAX_FIELDS = 25
EMBED_COLOR = discord.Color.dark_teal()
# a zero-width space: the name of a field that continues the previous one
CONTINUED = "​"

_ID = r"[a-f\d]{24}"
_UNIT_PATTERN = re.compile(rf"({_ID})\.(\d+|-)\.(\d+|-)")
# the list letter is upper case for a crossed-out entry
_ENTRY_PATTERN = re.compile(rf"({_ID})\.([fFeE])\.(\d{{8}})\.(\d+|-)\.(\d+|-)")


@dataclass
class UnitCount:
    """A unit's members and capacity at the last refresh; None when unknown."""

    members: int | None = None
    capacity: int | None = None


@dataclass
class Entry:
    """One planned move.

    Attributes:
        player: WarEra user id.
        kind: FIGHT (the player joins the board's unit) or ECO (the player joins a collaborator unit).
        day: The day the player must move (local calendar day).
        source: The unit the player leaves when it is the board's unit or a collaborator unit (it then gets a
            free place); None for a player from outside.
        dest: ECO: the collaborator unit the player joins. Unused (None) for FIGHT.
        crossed: The player missed their day; shown crossed out, left out of the free places and removed at
            the next refresh.
    """

    player: str
    kind: str
    day: date
    source: str | None = None
    dest: str | None = None
    crossed: bool = False


@dataclass
class BoardState:
    """Everything a board shows, also written in its title link.

    Attributes:
        main_id: The board's unit.
        counts: Members and capacity per unit at the last refresh, the board's unit first.
        entries: The planned moves, in the order they were added.
        refreshed_at: When the counts were read, in epoch seconds.
    """

    main_id: str
    counts: dict[str, UnitCount] = field(default_factory=dict)
    entries: list[Entry] = field(default_factory=list)
    refreshed_at: int = 0


# ----------------------------------------------------------------------
# configuration
# ----------------------------------------------------------------------

def board_units() -> list[dict]:
    """The configured units that have a board thread (``threadIds.battleManagementId``)."""
    return [
        unit for unit in config.get("military_units", [])
        if unit.get("id") and (unit.get("threadIds") or {}).get(THREAD_KEY)
    ]


def collaborator_ids(unit: dict) -> list[str]:
    """The unit's collaborator units: every other configured unit with the same ``channelId``, in config order."""
    channel_id = unit.get("channelId")
    if not channel_id:
        return []
    ids = [
        str(other["id"]) for other in config.get("military_units", [])
        if other.get("id") and other.get("channelId") == channel_id and str(other["id"]) != str(unit["id"])
    ]
    return list(dict.fromkeys(ids))


def unit_capacity(mu: dict, game_config: dict | None) -> int | None:
    """The unit's member cap: the ``members`` stat of its active dormitories level, or None when unknown."""
    levels = (((game_config or {}).get("upgradesConfig") or {}).get("dormitories") or {}).get("levels") or {}
    level = (mu.get("activeUpgradeLevels") or {}).get("dormitories")
    capacity = ((levels.get(str(level)) or {}).get("stats") or {}).get("members")
    return capacity if isinstance(capacity, int) else None


# ----------------------------------------------------------------------
# the state in the board's link
# ----------------------------------------------------------------------

def _number(value: int | None) -> str:
    """``value`` for the link: the number, or ``-`` when unknown."""
    return "-" if value is None else str(int(value))


def _parse_number(text: str) -> int | None:
    """The number `_number` wrote, or None for ``-``."""
    return None if text == "-" else int(text)


def encode_state(state: BoardState) -> str:
    """The state as URL-safe text.

    ``1~<epoch>~<unit>.<members>.<capacity>_…~<player>.<list>.<YYYYMMDD>.<source>.<dest>_…``: the list letter
    is ``f``/``e`` (``F``/``E`` when crossed out) and an entry names its units by their position in the unit
    list, which gets every unit an entry names. About 1,300 characters for 25 entries and 6 units, well
    under Discord's 2,048 for a link.
    """
    unit_ids = list(state.counts)
    for entry in state.entries:
        for mu_id in (entry.source, entry.dest):
            if mu_id and mu_id not in unit_ids:
                unit_ids.append(mu_id)

    def index(mu_id: str | None) -> str:
        return str(unit_ids.index(mu_id)) if mu_id in unit_ids else "-"

    units = "_".join(
        f"{unit_id}.{_number(count.members)}.{_number(count.capacity)}"
        for unit_id in unit_ids
        for count in [state.counts.get(unit_id) or UnitCount()]
    )
    entries = "_".join(
        f"{entry.player}.{entry.kind.upper() if entry.crossed else entry.kind}.{entry.day.strftime(DATE_FORMAT)}."
        f"{index(entry.source)}.{index(entry.dest)}"
        for entry in state.entries
    )
    return "~".join((STATE_VERSION, str(int(state.refreshed_at)), units, entries))


def board_url(state: BoardState) -> str:
    """The board's title link: the unit's page, with the state in the ``mt`` query parameter."""
    return f"{MU_URL}{state.main_id}?{STATE_PARAM}={encode_state(state)}"


def decode_state(url: str | None, main_id: str) -> BoardState | None:
    """The state a board link of unit ``main_id`` carries, or None when ``url`` isn't one."""
    prefix = f"{MU_URL}{main_id}?{STATE_PARAM}="
    if not url or not url.startswith(prefix):
        return None
    parts = unquote(url[len(prefix):]).split("~")
    if len(parts) != 4 or parts[0] != STATE_VERSION or not parts[1].isdigit():
        return None
    state = BoardState(main_id=main_id, refreshed_at=int(parts[1]))
    unit_ids = []
    for text in filter(None, parts[2].split("_")):
        match = _UNIT_PATTERN.fullmatch(text)
        if match is None:
            return None
        unit_ids.append(match[1])
        state.counts[match[1]] = UnitCount(_parse_number(match[2]), _parse_number(match[3]))
    for text in filter(None, parts[3].split("_")):
        match = _ENTRY_PATTERN.fullmatch(text)
        if match is None:
            return None
        day = parse_day(match[3])
        source, dest = _parse_number(match[4]), _parse_number(match[5])
        if day is None or any(index is not None and index >= len(unit_ids) for index in (source, dest)):
            return None
        state.entries.append(Entry(
            match[1], match[2].lower(), day,
            unit_ids[source] if source is not None else None,
            unit_ids[dest] if dest is not None else None,
            crossed=match[2].isupper(),
        ))
    return state


def is_id(text: str) -> bool:
    """Whether ``text`` is a WarEra id (24 hex characters), the only player ids the board's link can hold."""
    return bool(re.fullmatch(_ID, text or ""))


def parse_day(text: str) -> date | None:
    """A ``YYYYMMDD`` menu value as a date, or None."""
    try:
        return datetime.strptime(text, DATE_FORMAT).date()
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------
# free places
# ----------------------------------------------------------------------

def destination(entry: Entry, main_id: str) -> str | None:
    """The unit the player joins: the board's unit for FIGHT, a collaborator unit for ECO."""
    return main_id if entry.kind == FIGHT else entry.dest


def free_now(count: UnitCount | None) -> int | None:
    """Capacity minus members at the last refresh; None when either is unknown."""
    if count is None or count.members is None or count.capacity is None:
        return None
    return count.capacity - count.members


def free_after(state: BoardState, mu_id: str) -> int | None:
    """The unit's free places once every listed move is done (negative when too many want in); None when unknown.

    Crossed-out entries don't count: those players missed their day.
    """
    now = free_now(state.counts.get(mu_id))
    if now is None:
        return None
    active = [entry for entry in state.entries if not entry.crossed]
    joins = sum(1 for entry in active if destination(entry, state.main_id) == mu_id)
    leaves = sum(1 for entry in active if entry.source == mu_id)
    return now - joins + leaves


def place_status(state: BoardState) -> dict[int, bool | None]:
    """Whether each entry (by its index in ``state.entries``) gets a place in the unit it joins.

    Places are given in order of day, then of when the entry was added. A player gets a place when the unit's
    free places at the last refresh, plus the players who leave it on that day or earlier, exceed the players
    ahead of them in the queue. None when the unit's count is unknown. Crossed-out entries get no status and
    don't count.
    """
    status: dict[int, bool | None] = {}
    active = [(index, entry) for index, entry in enumerate(state.entries) if not entry.crossed]
    for mu_id in {destination(entry, state.main_id) for _, entry in active}:
        now = free_now(state.counts.get(mu_id))
        joins = sorted((entry.day, index) for index, entry in active if destination(entry, state.main_id) == mu_id)
        leave_days = [entry.day for _, entry in active if entry.source == mu_id]
        for ahead, (day, index) in enumerate(joins):
            if now is None:
                status[index] = None
            else:
                status[index] = now + sum(1 for leave_day in leave_days if leave_day <= day) - ahead > 0
    return status


def date_choices(today: date) -> list[date]:
    """The days the Add form offers: today and the next DATE_CHOICES - 1 days."""
    return [date.fromordinal(today.toordinal() + offset) for offset in range(DATE_CHOICES)]


# ----------------------------------------------------------------------
# the embed
# ----------------------------------------------------------------------

def link_text(name: str) -> str:
    """``name`` safe as markdown link text: markdown escaped and brackets removed."""
    return discord.utils.escape_markdown(str(name)).replace("[", "(").replace("]", ")")


def day_label(tr, day: date) -> str:
    """The day in the server language, e.g. "Fri 12 Dec"."""
    return tr.strftime(datetime(day.year, day.month, day.day), tr("mu_transfers.date_format"))


def count_text(count: UnitCount | None) -> str:
    """``members/capacity``, with ``?`` for an unknown part."""
    count = count or UnitCount()
    members = "?" if count.members is None else count.members
    capacity = "?" if count.capacity is None else count.capacity
    return f"{members}/{capacity}"


def signed(value: int | None) -> str:
    """A free-place count for display: ``?`` when unknown, the number otherwise (negative keeps its sign)."""
    return "?" if value is None else str(value)


def _unit_link(mu_id: str, mu_names: dict[str, str], linked: bool = True) -> str:
    """The unit's name, as a link to its page unless ``linked`` is False."""
    name = link_text(mu_names.get(mu_id) or mu_id)
    return f"[{name}]({MU_URL}{mu_id})" if linked else name


def _pack(name: str, lines: list[str]) -> list[tuple[str, str]]:
    """Whole lines packed into ``(field name, value)`` pairs of at most FIELD_LIMIT characters.

    The first pair carries ``name``; the ones that continue it are named CONTINUED.
    """
    fields: list[tuple[str, str]] = []
    value = ""
    for line in lines:
        line = line[:FIELD_LIMIT]
        if value and len(value) + 1 + len(line) > FIELD_LIMIT:
            fields.append((CONTINUED if fields else name, value))
            value = line
        else:
            value = f"{value}\n{line}" if value else line
    fields.append((CONTINUED if fields else name, value))
    return fields


def entry_line(tr, state: BoardState, number: int, entry: Entry, fits: bool | None, player_names: dict[str, str],
               mu_names: dict[str, str], today: date, linked: bool = True) -> str:
    """One player's line: number, name, day and units, struck through when crossed out.

    A fight line names the unit the player leaves ("from outside" for a player from another unit or none);
    an eco line names the collaborator unit they join, with its members, and where they come from unless it
    is the board's unit. A player without a place yet gets ⏳, a past day ⚠️ and a crossed-out entry ❌.
    """
    name = discord.utils.escape_markdown(player_names.get(entry.player) or entry.player)
    day = day_label(tr, entry.day)
    if entry.day < today and not entry.crossed:
        day = f"⚠️ {day}"
    source = _unit_link(entry.source, mu_names, linked=False) if entry.source else tr("mu_transfers.outside")
    if entry.kind == FIGHT:
        line = tr("mu_transfers.fight_line", number=number, player=name, day=day, unit=source)
    else:
        unit = _unit_link(entry.dest, mu_names, linked and not entry.crossed) if entry.dest else "?"
        line = tr("mu_transfers.eco_line", number=number, player=name, day=day, unit=unit,
                  count=count_text(state.counts.get(entry.dest)))
        if entry.source != state.main_id:
            line += tr("mu_transfers.from_suffix", unit=source)
    if entry.crossed:
        return f"~~{line}~~{tr('mu_transfers.missed')}"
    if fits is False:
        line += tr("mu_transfers.no_place")
    return line


def build_embed(tr, state: BoardState, collaborators: list[str], player_names: dict[str, str],
                mu_names: dict[str, str], today: date) -> discord.Embed:
    """The board embed.

    Args:
        tr: Translator of the server language.
        state: The board state (also written in the title link).
        collaborators: The unit's collaborator units, in config order.
        player_names: WarEra user id -> username; ids missing from it are shown as they are.
        mu_names: Unit id -> in-game name; ids missing from it are shown as they are.
        today: The local calendar day; earlier move days get a ⚠️.

    Returns:
        An embed of at most EMBED_LIMIT characters. With many players the eco lines drop their unit links
        to stay under it.
    """
    for linked in (True, False):
        embed = _build_embed(tr, state, collaborators, player_names, mu_names, today, linked)
        if len(embed) <= EMBED_LIMIT:
            break
    return embed


def _build_embed(tr, state: BoardState, collaborators: list[str], player_names: dict[str, str],
                 mu_names: dict[str, str], today: date, linked: bool) -> discord.Embed:
    """`build_embed` with or without unit links in the eco lines."""
    main_id = state.main_id
    main_name = mu_names.get(main_id) or main_id
    description = "\n".join((
        tr("mu_transfers.members", count=count_text(state.counts.get(main_id))),
        tr("mu_transfers.places_after", unit=link_text(main_name), count=signed(free_after(state, main_id))),
        tr("mu_transfers.refreshed", time=f"<t:{int(state.refreshed_at)}:R>"),
    ))
    embed = discord.Embed(title=f"🪖 {main_name}"[:256], url=board_url(state), description=description,
                          color=EMBED_COLOR)
    status = place_status(state)
    ordered = sorted(range(len(state.entries)), key=lambda index: (state.entries[index].day, index))
    fields: list[tuple[str, str]] = []
    for kind, title_key in ((FIGHT, "mu_transfers.fight_title"), (ECO, "mu_transfers.eco_title")):
        indexes = [index for index in ordered if state.entries[index].kind == kind]
        lines = [
            entry_line(tr, state, number, state.entries[index], status.get(index), player_names, mu_names, today,
                       linked)
            for number, index in enumerate(indexes, start=1)
        ] or [tr("mu_transfers.empty")]
        fields += _pack(tr(title_key, count=len(indexes)), lines)
    unit_lines = [
        tr("mu_transfers.collaborator_line", unit=_unit_link(mu_id, mu_names),
           count=count_text(state.counts.get(mu_id)), free=signed(free_after(state, mu_id)))
        for mu_id in collaborators
    ] or [tr("mu_transfers.no_collaborators")]
    fields += _pack(tr("mu_transfers.collaborators_title"), unit_lines)
    for name, value in fields[:MAX_FIELDS]:
        embed.add_field(name=name, value=value, inline=False)
    embed.set_footer(text=tr("mu_transfers.footer"))
    return embed

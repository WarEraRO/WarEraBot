"""battle_board: the battle board's embed and menu, and reading its state back from a posted board.

The board is one message in ``channels.battle-orders`` (see ``cogs/tasks/battle-order_monitor.py``). Nothing is
stored in the database, so the board message itself carries everything that must survive a restart:

- the menu (a select) lists the battles in priority order; each option's value is ``<battle id>:<flags>``
  (``s`` skipped, ``m`` added by hand without an in-game order) and its description is the note (prefixed with
  `NOTE_PREFIX`) or, without a note, the region. The option marked ``default`` is the selected battle;
- the "recent priority changes" field keeps its rendered lines, and the "last manual update" field the member's
  mention and a Discord timestamp.

The functions here never call Discord or the API, so they can be tested offline.
"""

import re
from dataclasses import dataclass, field

import discord

from utils.common import country_flag, country_with_flag
from utils.i18n import Translator

CUSTOM_ID_PREFIX = "battle_board"
SELECT_CUSTOM_ID = f"{CUSTOM_ID_PREFIX}:select"
# the buttons, in board order: two rows of four
ACTIONS = ("top", "up", "down", "bottom", "deselect", "note", "skip", "refresh")
MOVE_ACTIONS = ("top", "up", "down", "bottom")
# option value of the single disabled option shown when there are no battles
EMPTY_VALUE = "none"

# Discord limits: options in a select, option label/description/value, embed description, field value
MAX_OPTIONS = 25
OPTION_TEXT_LIMIT = 100
DESCRIPTION_LIMIT = 4000
FIELD_VALUE_LIMIT = 1024
# the whole embed stays under the project's 4000-character cap (Discord allows 6000)
EMBED_LIMIT = 4000
# a note must fit an option description with its prefix
NOTE_PREFIX = "📝 "
NOTE_LIMIT = OPTION_TEXT_LIMIT - len(NOTE_PREFIX)
# recent priority changes kept on the board
CHANGES_SHOWN = 5

CHANGES_MARK = "📋"
LAST_UPDATE_MARK = "🕒"
SKIP_MARK = "🚫"
MANUAL_MARK = "📌"
COLOR = discord.Color.red()

_FLAG_SKIPPED = "s"
_FLAG_MANUAL = "m"
_BATTLE_ID = re.compile(r"[A-Za-z0-9]+")
_MENTION = re.compile(r"<@!?(\d+)>")
_TIMESTAMP = re.compile(r"<t:(\d+)(?::[a-zA-Z])?>")


@dataclass
class StoredBattle:
    """One battle as the board stored it: position comes from the list order."""

    battle_id: str
    skipped: bool = False
    manual: bool = False
    note: str = ""


@dataclass
class StoredBoard:
    """The state read back from a posted board (see `stored_board`)."""

    battles: list[StoredBattle] = field(default_factory=list)
    selected: str | None = None
    changes: list[str] = field(default_factory=list)
    # (member id, unix time) of the last manual update; None when the board shows none
    last_update: tuple[int, int] | None = None


# ----------------------------------------------------------------------
# state in the menu
# ----------------------------------------------------------------------

def option_value(battle_id: str, skipped: bool, manual: bool) -> str:
    """The menu option value that carries a battle's id and its skipped/manual flags."""
    flags = (_FLAG_SKIPPED if skipped else "") + (_FLAG_MANUAL if manual else "")
    return f"{battle_id}:{flags}"


def parse_option_value(value: str | None) -> tuple[str, bool, bool] | None:
    """``(battle id, skipped, manual)`` from an option value; None when it isn't a battle's (the empty menu)."""
    battle_id, separator, flags = str(value or "").partition(":")
    if not separator or not _BATTLE_ID.fullmatch(battle_id):
        return None
    return battle_id, _FLAG_SKIPPED in flags, _FLAG_MANUAL in flags


def clean_note(text: str | None) -> str:
    """A note as stored: one line, trimmed, at most NOTE_LIMIT characters (cut ones end with "…")."""
    note = " ".join(str(text or "").split())
    if len(note) > NOTE_LIMIT:
        note = note[: NOTE_LIMIT - 1].rstrip() + "…"
    return note


def is_board_message(message: discord.Message, bot_user_id: int) -> bool:
    """Whether ``message`` is a battle board the bot posted (its menu has the board's custom id)."""
    if message.author.id != bot_user_id:
        return False
    return any(getattr(item, "custom_id", None) == SELECT_CUSTOM_ID for item in _components(message.components))


def _components(components) -> list:
    """Every component of a message, action rows flattened."""
    items = []
    for component in components or []:
        children = getattr(component, "children", None)
        if children is not None:
            items.extend(_components(children))
        else:
            items.append(component)
    return items


def stored_board(message: discord.Message) -> StoredBoard:
    """Read a posted board back: battle order, flags, notes, selection, recent changes and the last update."""
    state = StoredBoard()
    select = next(
        (item for item in _components(message.components) if getattr(item, "custom_id", None) == SELECT_CUSTOM_ID),
        None,
    )
    for option in getattr(select, "options", None) or []:
        parsed = parse_option_value(option.value)
        if parsed is None:
            continue
        battle_id, skipped, manual = parsed
        description = option.description or ""
        note = description[len(NOTE_PREFIX):] if description.startswith(NOTE_PREFIX) else ""
        state.battles.append(StoredBattle(battle_id, skipped, manual, note))
        if option.default:
            state.selected = battle_id
    embed = message.embeds[0] if message.embeds else None
    for embed_field in getattr(embed, "fields", None) or []:
        name = embed_field.name or ""
        value = embed_field.value or ""
        if name.startswith(CHANGES_MARK):
            state.changes = [line for line in value.split("\n") if line.strip()][:CHANGES_SHOWN]
        elif value.startswith(LAST_UPDATE_MARK):
            member = _MENTION.search(value)
            when = _TIMESTAMP.search(value)
            if member and when:
                state.last_update = (int(member.group(1)), int(when.group(1)))
    return state


# ----------------------------------------------------------------------
# moves
# ----------------------------------------------------------------------

def move_target(index: int, count: int, action: str) -> int:
    """The new position (0-based) of the battle at ``index`` among ``count`` after a move button."""
    if action == "top":
        return 0
    if action == "up":
        return max(0, index - 1)
    if action == "down":
        return min(count - 1, index + 1)
    if action == "bottom":
        return count - 1
    raise ValueError(f"not a move: {action}")


# ----------------------------------------------------------------------
# rendering
# ----------------------------------------------------------------------

def _sides(entry: dict) -> tuple[str, str]:
    """The attacker and defender text of a battle line, the side Romania fights for in bold."""
    unknown = "?"
    if entry.get("is_tournament"):
        ordered = ", ".join(country_flag(name) or name or unknown for name in entry.get("side_team_names") or []) or unknown
        other = ", ".join(country_flag(name) or name or unknown for name in entry.get("opponent_team_names") or []) or unknown
    else:
        ordered = country_with_flag(entry.get("side_country_name"), left=True, unknown=unknown)
        other = country_with_flag(entry.get("opponent_country_name"), left=True, unknown=unknown)
    ordered = f"**{ordered}**"
    if entry.get("side_name") == "defender":
        return other, ordered
    return ordered, other


def battle_name(entry: dict) -> str:
    """A battle's plain name for menus and change lines ("Zambia vs DR Congo"), attacker first, no flags."""
    if entry.get("is_tournament"):
        name = entry.get("tournament_name") or "?"
        return f"🏆 {name}"
    side = entry.get("side_country_name") or "?"
    other = entry.get("opponent_country_name") or "?"
    if entry.get("side_name") == "defender":
        return f"{other} vs {side}"
    return f"{side} vs {other}"


def score_text(tr: Translator, score: tuple[int, int, int] | None, side_name: str | None) -> str:
    """A battle's progress: the round being fought, the rounds score and how many rounds Romania still needs.

    Reads like "(R3 · 1–1 · 1 more to win)", the score attacker first like the battle line. Once one side has
    won the rounds it needs, only the score is shown ("(2–1)").

    Args:
        tr: The server's translator.
        score: ``(attacker rounds won, defender rounds won, rounds to win)``, or None when unknown ("?").
        side_name: ``"attacker"`` or ``"defender"``, the side Romania fights for.
    """
    if score is None:
        return "?"
    attacker, defender, to_win = score
    rounds = f"{attacker}–{defender}"
    if max(attacker, defender) >= to_win:
        return f"({rounds})"
    ours = defender if side_name == "defender" else attacker
    return tr("battle_board.score", round=attacker + defender + 1, score=rounds, left=to_win - ours)


def battle_lines(tr: Translator, number: int, entry: dict, score: tuple[int, int, int] | None) -> list[str]:
    """The board lines of one battle: the battle itself and, when it has one, its note.

    Args:
        tr: The server's translator.
        number: The battle's priority, from 1.
        entry: A priority entry of the battle order monitor, with ``skipped`` and ``description`` (the note).
        score: ``(attacker rounds won, defender rounds won, rounds to win)``, or None when unknown.
    """
    attacker, defender = _sides(entry)
    if entry.get("is_tournament"):
        place = discord.utils.escape_markdown(entry.get("tournament_name") or tr("battle_orders.tournament"))
    else:
        place = discord.utils.escape_markdown(entry.get("region_name") or tr("battle_orders.unknown_region"))
    battle = f"{attacker} ⚔️ {defender} · *{place}*"
    marks = ""
    if entry.get("source") == "manual":
        marks += f"{MANUAL_MARK} "
    if entry.get("skipped"):
        marks += f"{SKIP_MARK} "
        battle = f"~~{battle}~~"
    # the whole battle is the link to it (bold, italics and strikethrough render inside link text)
    link = entry.get("battle_link")
    if link:
        battle = f"[{battle}]({link})"
    lines = [f"`{number}.` {marks}{battle} · {score_text(tr, score, entry.get('side_name'))}"]
    note = entry.get("description")
    if note:
        lines.append(f" ↳ {NOTE_PREFIX}{discord.utils.escape_markdown(note)}")
    return lines


def change_line(text: str, member_id: int, when: int) -> str:
    """One "recent priority changes" line: what changed, who, and when (a relative Discord timestamp)."""
    return f"• {text} · <@{member_id}> · <t:{when}:R>"


def build_embed(
    tr: Translator,
    entries: list[dict],
    scores: dict[str, tuple[int, int, int]],
    changes: list[str],
    last_update: tuple[int, int] | None,
) -> discord.Embed:
    """The board embed.

    Battles are listed in priority order in the description. When they don't fit in what the other parts
    leave of EMBED_LIMIT, the last ones are summed up in one "and N more" line (the menu still lists the
    first MAX_OPTIONS).

    Args:
        tr: The server's translator.
        entries: The priority entries, in priority order.
        scores: Battle id -> ``(attacker rounds won, defender rounds won, rounds to win)``.
        changes: Rendered recent change lines (see `change_line`), newest first.
        last_update: ``(member id, unix time)`` of the last manual update, or None.
    """
    embed = discord.Embed(title=tr("battle_board.title"), color=COLOR)
    shown = []
    for line in changes[:CHANGES_SHOWN]:
        if sum(len(item) + 1 for item in shown) + len(line) > FIELD_VALUE_LIMIT:
            break
        shown.append(line)
    if shown:
        embed.add_field(name=f"{CHANGES_MARK} {tr('battle_board.changes_title')}", value="\n".join(shown), inline=False)
    if last_update is not None:
        member_id, when = last_update
        text = tr("battle_board.last_update", member=f"<@{member_id}>", date=f"<t:{when}:f>", relative=f"<t:{when}:R>")
        embed.add_field(name="​", value=f"{LAST_UPDATE_MARK} {text}", inline=False)
    embed.set_footer(text=tr("battle_board.footer"))
    if not entries:
        embed.description = tr("battle_board.empty")
        return embed
    # the battles get whatever room the title, fields and footer leave under EMBED_LIMIT
    budget = min(DESCRIPTION_LIMIT, EMBED_LIMIT - len(embed))
    lines: list[str] = []
    length = 0
    for index, entry in enumerate(entries):
        block = battle_lines(tr, index + 1, entry, scores.get(str(entry.get("battle_id"))))
        more = tr("battle_board.more", count=len(entries) - index)
        # keep room for the "and N more" line in case a later battle doesn't fit
        reserve = 0 if index == len(entries) - 1 else len(more) + 1
        added = sum(len(line) + 1 for line in block)
        if length + added + reserve > budget:
            lines.append(more)
            break
        lines.extend(block)
        length += added
    embed.description = "\n".join(lines)
    return embed


def select_options(tr: Translator, entries: list[dict], selected: str | None) -> list[discord.SelectOption]:
    """The menu options: the first MAX_OPTIONS battles in priority order, carrying the board's state.

    With no battles, one placeholder option (value `EMPTY_VALUE`); the menu is then shown disabled.
    """
    if not entries:
        return [discord.SelectOption(label=tr("battle_board.no_battles_option"), value=EMPTY_VALUE)]
    options = []
    seen: set[str] = set()
    for index, entry in enumerate(entries[:MAX_OPTIONS]):
        battle_id = str(entry.get("battle_id"))
        # Discord rejects a menu with two options of the same value
        if battle_id in seen:
            continue
        seen.add(battle_id)
        note = entry.get("description") or ""
        if note:
            description = NOTE_PREFIX + clean_note(note)
        elif entry.get("is_tournament"):
            description = tr("battle_orders.tournament")
        else:
            description = entry.get("region_name") or tr("battle_orders.unknown_region")
        emoji = SKIP_MARK if entry.get("skipped") else (MANUAL_MARK if entry.get("source") == "manual" else None)
        options.append(
            discord.SelectOption(
                label=f"{index + 1}. {battle_name(entry)}"[:OPTION_TEXT_LIMIT],
                value=option_value(battle_id, bool(entry.get("skipped")), entry.get("source") == "manual"),
                description=description[:OPTION_TEXT_LIMIT],
                emoji=emoji,
                default=battle_id == selected,
            )
        )
    return options


def signature(embed: discord.Embed, options: list[discord.SelectOption]) -> str:
    """The board's content without its timestamp, to tell whether an edit would change anything."""
    data = embed.to_dict()
    data.pop("timestamp", None)
    return repr((data, [option.to_dict() for option in options]))

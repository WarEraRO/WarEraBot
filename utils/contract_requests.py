"""Pure helpers of the contract request board (``cogs/tasks/contract_requests.py``).

MU commanders queue mercenary contract requests for Romania's active battles and the government decides on
them. This module holds the parts that need no Discord connection or API call: reading the amounts typed in
the forms, the game's price rules, the request records and the embeds built from them.

Nothing is stored in the database. A request record lives in the job's memory and is also written, as
compact JSON, into the title link of its government message (`state_url`), so after a restart the job reads
the records back from those messages (`decode_state`). The board's link carries the rate caps the same way
(`board_url`, `decode_board`).

A request record is a plain dict:

- ``id``: 12 hex characters, also used in the custom ids of the record's buttons.
- ``battle_id``, ``battle_label``: the battle and its name when the request was made (kept for messages
  sent after the battle ended).
- ``mu_id``, ``mu_name``: the unit, with its in-game name.
- ``requester_id`` (Discord id), ``requester_api_id`` and ``requester_name`` (the member's WarEra player id
  and name): who asked for the contract (for a record made from an auction, who asked to cancel it).
- ``damage`` (int), ``price`` (asked per 1M damage), ``final_price`` (the government's price, or None).
- ``reputation`` (the unit's mercenary reputation when asked, or None), ``pro`` (whether that is enough for a
  professionals-only auction).
- ``status``: one of OPEN_STATUSES. Refused, declined, cancelled and closed requests are dropped from memory;
  their messages keep STATUS_CLOSED in their link, so they are not read back.
- ``cancel_requested`` (bool), ``cancel_by`` (Discord id of the member who asked to cancel).
- ``source``: ``"request"`` (made on the board) or ``"auction"`` (made when a unit asked to cancel a contract
  that it won in the game without a request).
- ``auction_id``: the won in-game auction that matches the record, once seen.
- ``created_at`` (ISO, UTC), ``decided_by`` (Discord id of the last government member who decided).
- ``gov_message_id``, ``cancel_message_id``: the messages in the government channel (not written in the
  link: they are the messages the state is read from).
"""

import base64
import json
import re
import secrets
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import discord

from utils.common import country_with_flag
from utils.i18n import Translator

STATUS_PENDING = "pending"
STATUS_OFFERED = "offered"
STATUS_APPROVED = "approved"
# a unit with a record in one of these statuses can't ask for another contract
OPEN_STATUSES = (STATUS_PENDING, STATUS_OFFERED, STATUS_APPROVED)
# written in the link of a settled request's messages (refused, declined, cancelled, battle ended)
STATUS_CLOSED = "closed"
# kinds of government message whose link carries a record: the request itself, or a cancellation
KIND_REQUEST = "r"
KIND_CANCEL = "c"
SOURCE_REQUEST = "request"
SOURCE_AUCTION = "auction"
# key of the cap that applies to every battle without its own (settings["caps"])
ALL_BATTLES = "all"

# gameConfig mercenaryContract values on 2026-12-09, used only when gameConfig can't be read
DEFAULT_MAX_DAMAGE = 30_000_000
DEFAULT_MIN_PER_K = 0.01
DEFAULT_BID_STEP = 0.01
DEFAULT_PRO_THRESHOLD = 5
DEFAULT_CANCEL_PENALTY = 10

BATTLE_URL = "https://app.warera.io/battle/{}"
MU_URL = "https://app.warera.io/mu/{}"
USER_URL = "https://app.warera.io/user/{}"
BOARD_URL = "https://app.warera.io/"
# query parameters of the links that carry a record (government messages) or the rate caps (board)
STATE_PARAM = "cr"
BOARD_PARAM = "crb"
# Discord's limit for an embed's URL is 2048; a link longer than this drops the battle name
URL_LIMIT = 2000
# the record fields written in a message's link (the message ids are the messages themselves)
STATE_KEYS = (
    "id", "battle_id", "battle_label", "mu_id", "mu_name", "requester_id", "requester_api_id", "requester_name",
    "damage", "price",
    "final_price", "reputation", "pro", "status", "cancel_requested", "cancel_by", "source", "auction_id",
    "created_at", "decided_by",
)
_REQUEST_ID = re.compile(r"[a-f\d]{12}")

# Discord limits for embeds
EMBED_TOTAL_LIMIT = 6000
FIELD_VALUE_LIMIT = 1024
FIELD_NAME_LIMIT = 256
MAX_FIELDS = 25
# room kept free in the board for its title, footer and the "more battles" line
BOARD_RESERVE = 400

COLOR_BOARD = discord.Color.from_rgb(52, 152, 219)
STATUS_COLORS = {
    STATUS_PENDING: discord.Color.orange(),
    STATUS_OFFERED: discord.Color.gold(),
    STATUS_APPROVED: discord.Color.green(),
}
COLOR_CLOSED = discord.Color.dark_grey()
COLOR_REFUSED = discord.Color.red()

_SUFFIXES = {"": 1, "k": 1_000, "m": 1_000_000, "mil": 1_000_000}
# "2,000,000" or "2.000.000": separators between groups of three digits
_GROUPED = re.compile(r"\d{1,3}(?:([.,])\d{3})(?:\1\d{3})*")
_AMOUNT = re.compile(r"(\d+(?:[.,]\d+)?)(k|m|mil)?")
_PRICE = re.compile(r"\d+(?:[.,]\d+)?")
# tolerance for float comparisons of prices
_EPSILON = 1e-9


def _b64encode(data: dict) -> str:
    """``data`` as compact JSON in URL-safe base64, without padding."""
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> dict | None:
    """The dict `_b64encode` wrote, or None when ``text`` isn't one."""
    try:
        data = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _query_value(url: str | None, param: str) -> str | None:
    """The value of ``param`` in ``url``'s query, or None."""
    if not url:
        return None
    try:
        values = parse_qs(urlsplit(str(url)).query).get(param)
    except ValueError:
        return None
    return values[0] if values else None


def state_url(record: dict, kind: str, closed: bool = False) -> str:
    """The link of a government message: the unit's page, with the record in its query.

    Args:
        record: The request record.
        kind: KIND_REQUEST (the request message) or KIND_CANCEL (a cancellation message).
        closed: Write STATUS_CLOSED instead of the record's status (a settled request, not read back).

    Returns:
        A link of at most URL_LIMIT characters; a long one leaves the battle name out (`decode_state`
        then shows the battle id).
    """
    state = {key: record.get(key) for key in STATE_KEYS}
    state["k"] = kind
    if closed:
        state["status"] = STATUS_CLOSED
    url = f"{MU_URL.format(record['mu_id'])}?{STATE_PARAM}={_b64encode(state)}"
    if len(url) > URL_LIMIT:
        state["battle_label"] = None
        url = f"{MU_URL.format(record['mu_id'])}?{STATE_PARAM}={_b64encode(state)}"
    return url


def decode_state(url: str | None) -> tuple[str, dict] | None:
    """The record written in a government message's link by `state_url`.

    Returns:
        ``(kind, record)``, the record without its message ids; None when the link holds no valid record.
    """
    value = _query_value(url, STATE_PARAM)
    state = _b64decode(value) if value else None
    if not state or not _REQUEST_ID.fullmatch(str(state.get("id") or "")):
        return None
    kind = state.pop("k", None)
    if kind not in (KIND_REQUEST, KIND_CANCEL):
        return None
    try:
        record = {key: state.get(key) for key in STATE_KEYS}
        record["battle_id"] = str(record["battle_id"])
        record["mu_id"] = str(record["mu_id"])
        record["requester_id"] = int(record["requester_id"])
        record["damage"] = int(record["damage"])
        record["price"] = float(record["price"])
    except (TypeError, ValueError, KeyError):
        return None
    record["battle_label"] = record.get("battle_label") or record["battle_id"]
    record["gov_message_id"] = None
    record["cancel_message_id"] = None
    return kind, record


def records_from_messages(entries: list[tuple[int, str | None]]) -> dict[str, dict]:
    """Rebuild the open requests from the government messages' links after a restart.

    A request's own message (KIND_REQUEST) is edited at every change, so it holds the request's current
    state. A record made from an auction has no such message; its newest cancellation message holds it.

    Args:
        entries: ``(message id, embed link)`` of the bot's messages in the government channel, newest first.

    Returns:
        Request id -> record (with ``gov_message_id`` and ``cancel_message_id``) for the requests still open.
    """
    requests: dict[str, tuple[int, dict]] = {}
    cancels: dict[str, tuple[int, dict]] = {}
    for message_id, url in entries:
        decoded = decode_state(url)
        if decoded is None:
            continue
        kind, record = decoded
        # newest first: the first message seen of a kind is the latest
        (requests if kind == KIND_REQUEST else cancels).setdefault(record["id"], (message_id, record))
    records: dict[str, dict] = {}
    for request_id, (message_id, record) in requests.items():
        if record.get("status") in OPEN_STATUSES:
            record["gov_message_id"] = message_id
            records[request_id] = record
    for request_id, (message_id, record) in cancels.items():
        if request_id in requests:
            if request_id in records and records[request_id].get("cancel_requested"):
                records[request_id]["cancel_message_id"] = message_id
        elif record.get("status") in OPEN_STATUSES:
            record["cancel_message_id"] = message_id
            records[request_id] = record
    return records


def board_url(caps: dict) -> str:
    """The board's link: the game's home page, with the rate caps in its query."""
    return f"{BOARD_URL}?{BOARD_PARAM}={_b64encode({'caps': caps or {}})}"


def decode_board(url: str | None) -> dict | None:
    """The rate caps written in a board's link by `board_url`; None when the link isn't a board's."""
    value = _query_value(url, BOARD_PARAM)
    data = _b64decode(value) if value else None
    if data is None or not isinstance(data.get("caps"), dict):
        return None
    return {
        str(key): float(cap) for key, cap in data["caps"].items()
        if isinstance(cap, (int, float)) and not isinstance(cap, bool)
    }


def new_request_id() -> str:
    """A random request id: 12 lowercase hex characters."""
    return secrets.token_hex(6)


def utc_now_iso() -> str:
    """The current time as an ISO string in UTC."""
    return datetime.now(timezone.utc).isoformat()


def _positive(value, default):
    """``value`` when it is a positive number (bools excluded), else ``default``."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return value
    return default


def contract_limits(game_config: dict | None) -> dict:
    """The game's contract limits from gameConfig, with the 2026-12-09 values for anything missing.

    Args:
        game_config: ``gameConfig.getGameConfig`` (``warera.game.get_config()``), or None when unreadable.

    Returns:
        ``{"max_damage": int, "min_per_k": float, "step_per_k": float, "pro_threshold": float,
        "cancel_penalty": float}``: the most damage one contract can ask, the lowest price and the price
        step per 1k damage, the reputation a professionals-only auction needs and the cancellation penalty
        in percent.
    """
    contract = (game_config or {}).get("mercenaryContract") or {}
    auction = contract.get("auction") or {}
    reputation = contract.get("reputation") or {}
    return {
        "max_damage": int(_positive(auction.get("maxDamagePerContract"), DEFAULT_MAX_DAMAGE)),
        "min_per_k": float(_positive(auction.get("minPerK"), DEFAULT_MIN_PER_K)),
        "step_per_k": float(_positive(auction.get("bidStep"), DEFAULT_BID_STEP)),
        "pro_threshold": float(_positive(reputation.get("professionalsOnlyThreshold"), DEFAULT_PRO_THRESHOLD)),
        "cancel_penalty": float(_positive(contract.get("cancellationPenaltyPercent"), DEFAULT_CANCEL_PENALTY)),
    }


def parse_damage(text: str | None) -> int | None:
    """Damage typed by a member: "2M", "500k", "1.5m", "2,000,000" or "2000000".

    Returns:
        The damage as a whole number, or None when the text isn't an amount above zero.
    """
    cleaned = re.sub(r"[\s_]", "", str(text or "")).lower()
    if _GROUPED.fullmatch(cleaned):
        cleaned = re.sub(r"[.,]", "", cleaned)
    match = _AMOUNT.fullmatch(cleaned)
    if not match:
        return None
    value = round(float(match[1].replace(",", ".")) * _SUFFIXES[match[2] or ""])
    return value if value > 0 else None


def parse_price(text: str | None) -> float | None:
    """A price per 1M damage typed by a member ("50", "12.5" or "12,5"); None when it isn't a number."""
    cleaned = re.sub(r"\s", "", str(text or ""))
    if not _PRICE.fullmatch(cleaned):
        return None
    return float(cleaned.replace(",", "."))


def per_k(price: float) -> float:
    """A price per 1M damage as the game's price per 1k damage."""
    return price / 1000


def budget(damage: int, price: float) -> float:
    """What the country pays for ``damage`` at ``price`` per 1M damage, rounded to cents."""
    return round(damage / 1_000_000 * price, 2)


def validate_damage(damage: int | None, limits: dict) -> tuple[str, dict] | None:
    """Check a parsed damage against the game's limit.

    Returns:
        None when it is valid, else ``(locale key, placeholders)`` of the message to show.
    """
    if damage is None:
        return "contract_requests.reply.damage_invalid", {}
    if damage > limits["max_damage"]:
        return "contract_requests.reply.damage_max", {"max": format_damage(limits["max_damage"])}
    return None


def validate_price(price: float | None, limits: dict, cap: float | None = None) -> tuple[str, dict] | None:
    """Check a price per 1M damage against the game's lowest price and step, and the rate cap.

    The game prices contracts per 1k damage in steps of ``step_per_k``, so a price per 1M must be a multiple
    of ``step_per_k * 1000`` (10 with the 2026-12-09 config) and at least ``min_per_k * 1000``.

    Args:
        price: The parsed price, or None when it couldn't be read.
        limits: `contract_limits`.
        cap: The battle's rate cap per 1M damage, or None when there is none (the government's own prices
            are checked without it).

    Returns:
        None when it is valid, else ``(locale key, placeholders)`` of the message to show.
    """
    if price is None:
        return "contract_requests.reply.price_invalid", {}
    lowest = limits["min_per_k"] * 1000
    if price < lowest - _EPSILON:
        return "contract_requests.reply.price_min", {"min": format_number(lowest)}
    step = limits["step_per_k"] * 1000
    if abs(price / step - round(price / step)) > 1e-6:
        return "contract_requests.reply.price_step", {
            "step": format_number(step), "step_k": format_number(limits["step_per_k"]),
        }
    if cap is not None and price > cap + _EPSILON:
        return "contract_requests.reply.price_cap", {"cap": format_number(cap)}
    return None


def cap_for(caps: dict | None, battle_id: str | None) -> float | None:
    """The rate cap per 1M damage of a battle: its own cap, else the cap for all battles, else None."""
    caps = caps or {}
    value = caps.get(str(battle_id)) if battle_id else None
    if value is None:
        value = caps.get(ALL_BATTLES)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def mu_reputation(mu: dict | None) -> float | None:
    """A unit's mercenary reputation from ``mu.getById``, or None when the payload has none."""
    mu = mu or {}
    value = mu.get("mercenaryReputation")
    if value is None:
        value = ((mu.get("rankings") or {}).get("muReputation") or {}).get("value")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def is_unit_commander(mu: dict | None, api_id: str) -> bool:
    """Whether the WarEra user ``api_id`` owns the unit or is one of its commanders."""
    mu = mu or {}
    commanders = [str(user_id) for user_id in (mu.get("roles") or {}).get("commanders") or []]
    return str(mu.get("user") or "") == str(api_id) or str(api_id) in commanders


def effective_price(record: dict) -> float:
    """The price the request stands at: the government's price when it set one, else the asked price."""
    final = record.get("final_price")
    return float(final if final is not None else record["price"])


def open_record_for_mu(records, mu_id: str) -> dict | None:
    """The unit's open request (pending, offered or approved), or None."""
    return next(
        (record for record in records if record.get("mu_id") == str(mu_id) and record.get("status") in OPEN_STATUSES),
        None,
    )


def offered_record_for_member(records, discord_id: int) -> dict | None:
    """A request the member made that waits for their answer to a new price, or None."""
    return next(
        (record for record in records
         if record.get("requester_id") == discord_id and record.get("status") == STATUS_OFFERED),
        None,
    )


def battle_queue(records, battle_id: str) -> list[dict]:
    """A battle's open requests, first come first served."""
    queue = [
        record for record in records
        if record.get("battle_id") == str(battle_id) and record.get("status") in OPEN_STATUSES
    ]
    return sorted(queue, key=lambda record: (record.get("created_at") or "", record.get("id") or ""))


def romania_side(battle: dict, country_id: str) -> str | None:
    """"attacker" or "defender" when ``country_id`` fights in the battle itself, else None."""
    for side in ("attacker", "defender"):
        if str((battle.get(side) or {}).get("country") or "") == str(country_id):
            return side
    return None


def battle_label(battle: dict, country_names: dict[str, str], region_names: dict[str, str], unknown: str,
                 flags: bool = True) -> str:
    """A battle's name: the region fought over, then "attacker vs defender".

    Args:
        battle: A ``battle.getBattles`` item.
        country_names: Country id -> name.
        region_names: Region id -> name.
        unknown: Text for a country or region whose name isn't known.
        flags: Add the countries' flags. They are Discord shortcodes (":flag_ro:"), which embeds and messages
            render but select menus show as text, so menus pass False.

    Returns:
        For example "⚔️ Kinshasa · :flag_ro: Romania vs Congo :flag_cd:"; at most 100 characters (a select
        option's label).
    """
    attacker = country_names.get(str((battle.get("attacker") or {}).get("country") or ""))
    defender = country_names.get(str((battle.get("defender") or {}).get("country") or ""))
    region = region_names.get(str((battle.get("defender") or {}).get("region") or "")) or unknown
    if flags:
        sides = (f"{country_with_flag(attacker, left=True, unknown=unknown)} vs "
                 f"{country_with_flag(defender, left=False, unknown=unknown)}")
    else:
        sides = f"{attacker or unknown} vs {defender or unknown}"
    return f"⚔️ {region} · {sides}"[:100]


def _trim(text: str) -> str:
    """A fixed-point number without trailing zeros ("50.00" -> "50", "0.050" -> "0.05")."""
    return text.rstrip("0").rstrip(".") if "." in text else text


def format_number(value: float) -> str:
    """A price as short text: whole numbers without decimals, else up to 4 decimals ("50", "0.05")."""
    return _trim(f"{value:.4f}")


def format_money(value: float) -> str:
    """An amount of money with thousands separators and at most 2 decimals ("1,250.5")."""
    return _trim(f"{value:,.2f}")


def format_damage(damage: int) -> str:
    """Damage in short form: "2M", "1.5M", "500k", "800"."""
    if damage >= 1_000_000:
        return _trim(f"{damage / 1_000_000:.2f}") + "M"
    if damage >= 1_000:
        return _trim(f"{damage / 1_000:.2f}") + "k"
    return str(damage)


def price_text(tr: Translator, record: dict) -> str:
    """The request's price per 1M and per 1k; a changed price shows the asked one struck through."""
    price = effective_price(record)
    if record.get("final_price") is not None and abs(float(record["final_price"]) - float(record["price"])) > _EPSILON:
        return tr("contract_requests.embed.price_changed", old=format_number(float(record["price"])),
                  new=format_number(price), per_k=format_number(per_k(price)))
    return tr("contract_requests.embed.price_value", price=format_number(price), per_k=format_number(per_k(price)))


def pro_text(tr: Translator, record: dict, limits: dict) -> str:
    """Whether the unit can take a professionals-only auction, with its reputation."""
    reputation = record.get("reputation")
    if reputation is None:
        return tr("contract_requests.embed.pro_unknown")
    key = "contract_requests.embed.pro_yes" if record.get("pro") else "contract_requests.embed.pro_no"
    return tr(key, rep=format_number(round(float(reputation), 2)), min=format_number(limits["pro_threshold"]))


def battle_link(label: str, battle_id: str) -> str:
    """A battle's name as a link to its page."""
    return f"[{label}](<{BATTLE_URL.format(battle_id)}>)"


def _link_text(text: str) -> str:
    """Escape a name for the text of a masked link, brackets included (escape_markdown leaves them)."""
    return discord.utils.escape_markdown(text).replace("[", "\\[").replace("]", "\\]")


def unit_link(record: dict) -> str:
    """The unit's in-game name as a link to its page."""
    name = _link_text(str(record.get("mu_name") or record.get("mu_id")))
    return f"[{name}](<{MU_URL.format(record['mu_id'])}>)"


def player_link(record: dict) -> str | None:
    """The requester's WarEra player name as a link to their profile; None when it isn't known."""
    name = record.get("requester_name")
    if not name or not record.get("requester_api_id"):
        return None
    return f"[{_link_text(str(name))}](<{USER_URL.format(record['requester_api_id'])}>)"


def requester_text(record: dict) -> str:
    """Who asked: the WarEra player (linked) and the Discord member, or only the member when the player isn't known."""
    player = player_link(record)
    mention = f"<@{record['requester_id']}>"
    return f"{player} · {mention}" if player else mention


def build_request_embed(tr: Translator, record: dict, limits: dict, title: str, status_line: str | None = None,
                        note: str | None = None, color: discord.Color | None = None,
                        url: str | None = None) -> discord.Embed:
    """One request as an embed: unit, battle, damage, price, budget, pro eligibility, requester and status.

    Used for the confirm step, the government's messages and the requester's DMs.

    Args:
        tr: Translator of the server language.
        record: The request record (a draft before it is saved).
        limits: `contract_limits` (for the reputation threshold).
        title: The embed's title.
        status_line: The status field's text; left out when None.
        note: Text shown under the fields (the embed's description); left out when None.
        color: The embed colour; defaults to the colour of the record's status.
        url: The title's link; the government's messages pass `state_url`, which carries the record.

    Returns:
        The embed.
    """
    embed = discord.Embed(
        title=title,
        description=note,
        color=color or STATUS_COLORS.get(record.get("status"), COLOR_BOARD),
        url=url,
    )
    embed.add_field(name=tr("contract_requests.embed.unit"), value=unit_link(record), inline=True)
    embed.add_field(name=tr("contract_requests.embed.battle"),
                    value=battle_link(record.get("battle_label") or record["battle_id"], record["battle_id"]),
                    inline=True)
    embed.add_field(name=tr("contract_requests.embed.damage"), value=f"**{format_damage(int(record['damage']))}**",
                    inline=True)
    embed.add_field(name=tr("contract_requests.embed.price"), value=price_text(tr, record), inline=True)
    embed.add_field(name=tr("contract_requests.embed.budget"),
                    value=f"💰 **{format_money(budget(int(record['damage']), effective_price(record)))}**", inline=True)
    embed.add_field(name=tr("contract_requests.embed.pro"), value=pro_text(tr, record, limits), inline=True)
    embed.add_field(name=tr("contract_requests.embed.requester"), value=requester_text(record), inline=True)
    if status_line:
        embed.add_field(name=tr("contract_requests.embed.status"), value=status_line[:FIELD_VALUE_LIMIT], inline=False)
    return embed


def queue_line(tr: Translator, number: int, record: dict, auction_won: bool) -> str:
    """One request in a battle's queue on the board.

    Args:
        tr: Translator of the server language.
        number: Its place in the queue (1-based).
        record: The request record.
        auction_won: Whether the unit already won the matching auction in the game.

    Returns:
        For example "`1.` **[Unit](<url>)** · 2M · 50/1M (0.05/1k) · 💰 100 · ⏳ waiting · 👤 requested by
        [player](<url>)" (the Discord member's mention when the player isn't known; mentions in an embed
        don't notify).
    """
    price = effective_price(record)
    if auction_won:
        status = tr("contract_requests.board.status_auction")
    elif record.get("status") == STATUS_OFFERED:
        status = tr("contract_requests.board.status_offered", price=format_number(price))
    else:
        status = tr(f"contract_requests.board.status_{record.get('status')}")
    line = tr(
        "contract_requests.board.queue_line",
        n=number,
        unit=unit_link(record),
        damage=format_damage(int(record["damage"])),
        price=format_number(float(record["price"])),
        per_k=format_number(per_k(float(record["price"]))),
        budget=format_money(budget(int(record["damage"]), price)),
        status=status,
    )
    if record.get("pro"):
        line += tr("contract_requests.board.pro_tag")
    if record.get("cancel_requested"):
        line += tr("contract_requests.board.cancel_tag")
    line += tr("contract_requests.board.requested_by",
               player=player_link(record) or f"<@{record['requester_id']}>")
    return line


def _join_limited(lines: list[str], tr: Translator, limit: int) -> str:
    """``lines`` joined by newlines, cut so the text fits ``limit`` with an "and N more" line."""
    kept: list[str] = []
    for index, line in enumerate(lines):
        rest = len(lines) - index
        more = "\n" + tr("contract_requests.board.more", count=rest) if rest > 1 else ""
        if len("\n".join(kept + [line])) + len(more) > limit:
            kept.append(tr("contract_requests.board.more", count=rest))
            break
        kept.append(line)
    return "\n".join(kept)


def build_board_embed(tr: Translator, battles: list[dict], labels: dict[str, str], records: list[dict],
                      caps: dict, contracts: dict[str, dict], limits: dict, now: datetime) -> discord.Embed:
    """The request board: how it works, then one field per active Romanian battle with its cap and queue.

    Args:
        tr: Translator of the server language.
        battles: Romania's active battles, in display order.
        labels: Battle id -> `battle_label`.
        records: Every request record.
        caps: The rate caps (battle id or ALL_BATTLES -> price per 1M).
        contracts: Unit id -> the won Romanian auction that still binds it (marks requests whose auction was won).
        limits: `contract_limits`.
        now: The time shown in the footer.

    Returns:
        An embed within Discord's limits: a battle field holds at most FIELD_VALUE_LIMIT characters (extra
        requests become "and N more") and battles that don't fit the embed are counted on a last line.
    """
    embed = discord.Embed(
        title=tr("contract_requests.board.title"),
        description=tr(
            "contract_requests.board.howto",
            max_damage=format_damage(limits["max_damage"]),
            min=format_number(limits["min_per_k"] * 1000),
            step=format_number(limits["step_per_k"] * 1000),
        ),
        color=COLOR_BOARD,
        timestamp=now,
        url=board_url(caps),
    )
    embed.set_footer(text=tr("contract_requests.board.footer"))
    if not battles:
        embed.add_field(name=tr("contract_requests.board.battles_title"),
                        value=tr("contract_requests.board.no_battles"), inline=False)
        return embed
    used = len(embed.title or "") + len(embed.description or "") + len(embed.footer.text or "") + BOARD_RESERVE
    shown = 0
    for battle in battles:
        battle_id = str(battle["_id"])
        cap = cap_for(caps, battle_id)
        header = (tr("contract_requests.board.cap", cap=format_number(cap), per_k=format_number(per_k(cap)))
                  if cap is not None else tr("contract_requests.board.no_cap"))
        queue = battle_queue(records, battle_id)
        lines = [
            queue_line(tr, number, record, _auction_won(record, contracts))
            for number, record in enumerate(queue, start=1)
        ] or [tr("contract_requests.board.queue_empty")]
        name = labels.get(battle_id, battle_id)[:FIELD_NAME_LIMIT]
        value = _join_limited([f"{header} · [{tr('contract_requests.board.open_battle')}](<{BATTLE_URL.format(battle_id)}>)", *lines],
                              tr, FIELD_VALUE_LIMIT)
        if used + len(name) + len(value) > EMBED_TOTAL_LIMIT or len(embed.fields) >= MAX_FIELDS - 1:
            break
        embed.add_field(name=name, value=value, inline=False)
        used += len(name) + len(value)
        shown += 1
    if shown < len(battles):
        embed.add_field(name="​", value=tr("contract_requests.board.more_battles", count=len(battles) - shown),
                        inline=False)
    return embed


def _auction_won(record: dict, contracts: dict[str, dict]) -> bool:
    """Whether the unit holds a won Romanian auction in the record's battle."""
    auction = contracts.get(record.get("mu_id"))
    return bool(auction) and str(auction.get("battle") or "") == record.get("battle_id")


def board_signature(embed: discord.Embed) -> str:
    """The board's content without its timestamp, to tell whether a redraw would change anything."""
    data = embed.to_dict()
    data.pop("timestamp", None)
    return repr(data)

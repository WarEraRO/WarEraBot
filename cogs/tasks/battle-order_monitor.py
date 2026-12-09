"""battle_order_monitor: Romania's battle orders, kept in priority order on one live board.

Every run (``task_intervals.battle_order_monitor``) reads the active battles and keeps ``priority_cache``: one
entry per battle where Romania has a country order, plus battles the government added by hand (``/priority
add``). The list is shown on the battle board, one embed in ``channels.battle-orders`` (see
`utils.battle_board`): the battles in priority order with their rounds score, the recent priority changes and
the last manual update. A new Romanian order posts the board again (new message, old one deleted) so members
get an unread mark; every other change edits it in place.

Under the board, a menu of the battles and the buttons Top, Up, Down, Bottom, Deselect, Note, Skip (strike the
battle through as dropped although its order is still up and move it to the bottom, where it can't be moved;
pressing it again restores it where it is) and Refresh. Only
government members (``roles.government``) may use them. The selected battle is shared: the menu shows it to
everyone and the buttons act on it.

Nothing is stored in the database: the board carries the order, the notes, the skipped and hand-added battles,
the selection and the recent changes, and the first run after a restart reads them back from the newest board
in the channel's last BOARD_HISTORY_LIMIT messages (older boards are deleted). A battle missing from the
listing is re-checked with ``battle.getById`` and dropped only once it ended (or after MISSING_CHECKS_LIMIT
failed checks), so a partial listing doesn't lose its place or note.
"""

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

from config import config, task_interval
from utils import battle_board as bb
from utils.api import warera
from utils.common import country_flag, country_with_flag, is_government
from utils.i18n import Translator, get_translator


logger = logging.getLogger(__name__)

# messages read after a restart to find the newest board (others may have posted after it)
BOARD_HISTORY_LIMIT = 500
# runs in a row a battle may be missing from the listing with a failed re-check before it is dropped
MISSING_CHECKS_LIMIT = 3
# board edits that may fail in a row (other than "message deleted") before a new board is posted
EDIT_FAILURE_LIMIT = 3
BOARD_CHANNEL_KEY = "battle-orders"

ROMANIA_NAME = "Romania"
BATTLE_LINK_RE = re.compile(r"https?://app\.warera\.io/battle/([A-Za-z0-9]+)")
REGION_CACHE_TTL_SECONDS = 60 * 60
TOURNAMENT_CACHE_TTL_SECONDS = 60 * 60
# battle.type of tournament battles; they have no region or side country, only a tournamentTeam per side
TOURNAMENT_BATTLE_TYPE = "tournament"
# tournament.type of country tournaments ("mu" tournaments are not reported)
COUNTRY_TOURNAMENT_TYPE = "country"

BUTTON_EMOJIS = {
    "top": "⏫",
    "up": "🔼",
    "down": "🔽",
    "bottom": "⏬",
    "deselect": "✖️",
    "note": "📝",
    "skip": "🚫",
    "refresh": "🔄",
}


async def _route(interaction: discord.Interaction, handler: str, *args):
    """Pass a board interaction to the monitor's ``handler`` method; answer "not ready" when it isn't loaded."""
    job = interaction.client.get_cog(BattleOrderMonitorJob.__cog_name__)
    if job is None:
        tr = await get_translator(interaction.guild)
        await interaction.response.send_message(tr("battle_board.reply.not_ready"), ephemeral=True)
        return
    await getattr(job, handler)(interaction, *args)


class BoardSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"battle_board:select"):
    """The board's battle menu; its options also carry the board's state (see `utils.battle_board`)."""

    def __init__(self, options: list[discord.SelectOption], placeholder: str | None = None, disabled: bool = False):
        """Build the menu with ``options`` (at least one); ``disabled`` when there are no battles."""
        super().__init__(
            discord.ui.Select(
                custom_id=bb.SELECT_CUSTOM_ID, options=options, placeholder=placeholder, disabled=disabled,
                min_values=1, max_values=1, row=0,
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        """Rebuild the menu from the pressed message (works for boards posted before a restart)."""
        return cls(list(item.options), item.placeholder, item.disabled)

    async def callback(self, interaction: discord.Interaction):
        """Hand the picked battle to the monitor."""
        await _route(interaction, "handle_select", list(self.item.values))


class BoardButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"battle_board:(?P<action>top|up|down|bottom|deselect|note|skip|refresh)",
):
    """A board button (one of `utils.battle_board.ACTIONS`)."""

    def __init__(self, action: str, label: str | None = None):
        """Build the ``action`` button with its translated ``label``: moves on row 1, the rest on row 2."""
        row = 1 if action in bb.MOVE_ACTIONS else 2
        super().__init__(
            discord.ui.Button(
                custom_id=f"{bb.CUSTOM_ID_PREFIX}:{action}", label=label, emoji=BUTTON_EMOJIS[action],
                style=discord.ButtonStyle.secondary, row=row,
            )
        )
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        """Rebuild the button from a pressed component's custom id."""
        return cls(match["action"])

    async def callback(self, interaction: discord.Interaction):
        """Hand the press to the monitor."""
        await _route(interaction, "handle_button", self.action)


def board_view(tr: Translator, options: list[discord.SelectOption], has_battles: bool) -> discord.ui.View:
    """The board's menu and buttons; presses are routed by custom id, so the view needs no timeout.

    Never ``stop()`` it: discord.py would unregister the DynamicItem patterns of every board.
    """
    view = discord.ui.View(timeout=None)
    view.add_item(BoardSelect(options, tr("battle_board.placeholder"), disabled=not has_battles))
    for action in bb.ACTIONS:
        view.add_item(BoardButton(action, tr(f"battle_board.button.{action}")))
    return view


class NoteModal(discord.ui.Modal):
    """The note form of one battle; the battle is fixed when the form opens, so a new selection can't move it."""

    def __init__(self, job: "BattleOrderMonitorJob", tr: Translator, battle_id: str, current: str):
        """Build the form for ``battle_id``, filled with its ``current`` note."""
        super().__init__(title=tr("battle_board.note_modal.title")[:45], timeout=600)
        self.job = job
        self.battle_id = battle_id
        self.note = discord.ui.TextInput(
            label=tr("battle_board.note_modal.label")[:45],
            placeholder=tr("battle_board.note_modal.placeholder")[:100],
            default=current or None,
            required=False,
            max_length=bb.NOTE_LIMIT,
        )
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction):
        """Hand the note to the monitor."""
        await self.job.handle_note(interaction, self.battle_id, self.note.value)


class BattleOrderMonitorJob(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.priority_cache: list[dict] = []
        self._removed_auto_tokens: set[str] = set()
        self._country_cache: dict[str, str] = {}
        self._country_id_cache: dict[str, tuple[str | None, float]] = {}
        self._regions_cache: dict[str, tuple[str, float]] = {}
        self._tournaments_cache: dict[str, tuple[dict, float]] = {}
        self._tournament_teams_cache: dict[str, tuple[dict, float]] = {}
        self._lock = asyncio.Lock()
        # orders found by the first successful check after a restart are listed without posting
        self._seeded = False
        # battle board state (written into the board message, read back by _recover after a restart)
        self._scores: dict[str, tuple[int, int, int]] = {}
        self._changes: list[str] = []
        self._last_update: tuple[int, int] | None = None
        self._selected: str | None = None
        self._board_id: int | None = None
        self._board_signature: str | None = None
        self._edit_failures = 0
        self._stale_boards: set[int] = set()
        self._recovered = False
        # the board read back after a restart, applied to the entries by the next successful check
        self._stored: bb.StoredBoard | None = None
        # battle id -> failed re-checks in a row while missing from the listing
        self._missing_checks: dict[str, int] = {}
        self._warned: set[str] = set()
        # serialises board posts and edits, so a repost and an edit never race
        self._board_lock = asyncio.Lock()
        # serialises whole checks (the loop, Refresh, /priority refresh)
        self._check_lock = asyncio.Lock()
        self.battle_order_monitor.start()

    async def cog_load(self):
        """Register the board's persistent menu and buttons, so presses on boards from before a restart work."""
        if self.bot is not None:
            self.bot.add_dynamic_items(BoardSelect, BoardButton)

    def cog_unload(self):
        """Stop the loop and unregister the board's menu and buttons."""
        self.battle_order_monitor.cancel()
        if self.bot is not None:
            self.bot.remove_dynamic_items(BoardSelect, BoardButton)

    @tasks.loop(**task_interval("battle_order_monitor"))
    async def battle_order_monitor(self):
        """Run check_orders on every tick of the ``task_intervals.battle_order_monitor`` loop, posting new orders."""
        await self.check_orders(notify=True)

    @battle_order_monitor.before_loop
    async def before_battle_order_monitor(self):
        """Wait until the bot is ready, so the guild and the board channel are cached."""
        await self.bot.wait_until_ready()

    async def check_orders(self, notify: bool = True) -> int:
        """Add Romania's new battle orders to the priority list, update the board and return how many were added.

        Args:
            notify: Post the board again (as a new message) when a new order was found, so members see it;
                otherwise the board is only edited. Ignored by the first check that fetches the battles after
                a restart: it only rebuilds the list (in the order the board stored), so orders announced
                before the restart are not announced again.

        After a restart, while a battle of the stored board can't be read (at most MISSING_CHECKS_LIMIT
        runs), the list is kept but the board isn't touched, so its stored order and notes aren't lost.
        """
        # one check at a time: a Refresh press during a scheduled run would otherwise post the board twice
        async with self._check_lock:
            return await self._check_orders(notify)

    async def _check_orders(self, notify: bool) -> int:
        """The body of `check_orders` (``_check_lock`` held)."""
        guild = self.bot.get_guild(config["guild"])
        if guild is None:
            return 0
        if not self._recovered:
            # read before the listing, so the board's state is ready whatever the API does
            await self._recover(guild)

        battles = await warera.battles.get_active()
        if battles is None:
            return 0
        romania_id = await self._get_country_id(ROMANIA_NAME)
        if not romania_id:
            return 0

        battles = list(battles)
        unknown_ids = await self._recheck_missing(battles)
        for battle in battles:
            battle_id = self._battle_id(battle)
            if battle_id:
                self._scores[battle_id] = (
                    int((battle.get("attacker") or {}).get("wonRoundsCount") or 0),
                    int((battle.get("defender") or {}).get("wonRoundsCount") or 0),
                    int(battle.get("roundsToWin") or 0),
                )

        active_battle_ids: set[str] = set(unknown_ids)
        found_tokens: set[str] = set()
        new_entries: list[dict] = []
        stored = self._stored
        stored_manual = {item.battle_id for item in stored.battles if item.manual} if stored else set()

        for battle in battles:
            battle_id = self._battle_id(battle)
            if not battle_id:
                continue
            active_battle_ids.add(battle_id)

            attacker = battle.get("attacker") or {}
            defender = battle.get("defender") or {}
            sides = [
                ("attacker", attacker, "defender", defender),
                ("defender", defender, "attacker", attacker),
            ]

            for side_name, side, opponent_side_name, opponent in sides:
                country_orders = [str(item) for item in (side.get("countryOrders") or [])]
                if str(romania_id) not in country_orders:
                    continue

                token = self._entry_token(battle_id, side_name, "romania")
                found_tokens.add(token)
                async with self._lock:
                    exists = any(
                        entry.get("token") == token or entry.get("battle_id") == battle_id
                        for entry in self.priority_cache
                    )
                    removed = token in self._removed_auto_tokens
                if removed:
                    continue
                # one entry per battle, also when Romania ordered both sides
                if exists or any(entry.get("battle_id") == battle_id for entry in new_entries):
                    continue

                tournament = await self._tournament_context(battle)
                if tournament is not None and tournament["type"] != COUNTRY_TOURNAMENT_TYPE:
                    # MU tournaments are not reported; a failed tournament lookup is retried next cycle
                    continue

                entry = await self._build_entry(
                    battle,
                    side_name,
                    side,
                    opponent_side_name,
                    opponent,
                    source="romania",
                    description="",
                    tournament=tournament,
                )
                new_entries.append(entry)

        # battles the government had added by hand before a restart come back from the board
        restored: list[dict] = []
        listed = {entry.get("battle_id") for entry in new_entries}
        async with self._lock:
            listed |= {entry.get("battle_id") for entry in self.priority_cache}
        for battle in battles:
            battle_id = self._battle_id(battle)
            if battle_id not in stored_manual or battle_id in listed:
                continue
            tournament = await self._tournament_context(battle)
            if tournament is not None and tournament["type"] != COUNTRY_TOURNAMENT_TYPE:
                continue
            side_name, side, opponent_side_name, opponent = self._preferred_side_for_manual_entry(battle, tournament)
            entry = await self._build_entry(
                battle, side_name, side, opponent_side_name, opponent,
                source="manual", description="", tournament=tournament,
            )
            entry["token"] = self._entry_token(battle_id, side_name, "manual")
            restored.append(entry)

        async with self._lock:
            self.priority_cache = [
                entry
                for entry in self.priority_cache
                if entry.get("battle_id") in active_battle_ids
                and (
                    entry.get("source") != "romania"
                    or entry.get("token") in found_tokens
                    # missing from the listing and not re-checked yet: keep it as it was
                    or entry.get("battle_id") in unknown_ids
                )
            ]
            added: list[dict] = []
            for entry in new_entries + restored:
                # by battle: /priority add may have listed the battle while this run built its entry,
                # and a menu with two options of the same battle is rejected by Discord
                if not any(existing.get("battle_id") == entry.get("battle_id") for existing in self.priority_cache):
                    self.priority_cache.append(entry)
                    added.append(entry)
            new_entries = [entry for entry in new_entries if entry in added]
            # a stored battle whose re-check failed may still be running: wait (up to MISSING_CHECKS_LIMIT
            # runs) before applying the stored order, or its place and note would be lost for good
            waiting = stored is not None and any(item.battle_id in unknown_ids for item in stored.battles)
            if stored is not None and self._stored is stored and not waiting:
                self._apply_stored(stored)
                self._stored = None
            self._removed_auto_tokens = {
                token
                for token in self._removed_auto_tokens
                if token.split(":", 1)[0] in active_battle_ids
            }
            self._scores = {battle_id: score for battle_id, score in self._scores.items() if battle_id in active_battle_ids}
            self._clear_stale_selection()

        if self._stored is not None:
            # the stored board isn't applied yet: show nothing until it is (the buttons answer "not ready")
            logger.info("battle board: waiting for stored battles that could not be read")
            return len(new_entries)
        repost = False
        if notify and self._seeded:
            repost = bool(new_entries)
        elif not self._seeded:
            self._seeded = True
            logger.info("Battle order monitor seeded with %d orders", len(new_entries))

        await self.update_board(guild, repost=repost)
        return len(new_entries)

    async def _recheck_missing(self, battles: list[dict]) -> set[str]:
        """Re-check the listed battles that the listing left out (it can be partial).

        A battle confirmed active is appended to ``battles``, so it is handled like a listed one; one that
        ended is left out (and dropped). Runs outside the lock, so presses don't wait behind the requests.

        Returns:
            The ids whose re-check failed fewer than MISSING_CHECKS_LIMIT times in a row: their entries are
            kept unchanged this run.
        """
        listed = {self._battle_id(battle) for battle in battles}
        async with self._lock:
            known = {str(entry.get("battle_id")) for entry in self.priority_cache}
            if self._stored is not None:
                # first run after a restart: the board's battles aren't entries yet
                known |= {item.battle_id for item in self._stored.battles}
            missing = sorted(known - listed)
        unknown: set[str] = set()
        if missing:
            results = await asyncio.gather(*(warera.battles.get(battle_id) for battle_id in missing))
            for battle_id, battle in zip(missing, results):
                if not isinstance(battle, dict):
                    failures = self._missing_checks.get(battle_id, 0) + 1
                    self._missing_checks[battle_id] = failures
                    if failures < MISSING_CHECKS_LIMIT:
                        unknown.add(battle_id)
                    else:
                        logger.warning("Battle %s missing from the listing and unreadable; dropped", battle_id)
                    continue
                self._missing_checks.pop(battle_id, None)
                if battle.get("isActive"):
                    battles.append(battle)
        self._missing_checks = {
            battle_id: count for battle_id, count in self._missing_checks.items() if battle_id in unknown
        }
        return unknown

    def _apply_stored(self, stored: bb.StoredBoard):
        """Put the entries in the order the board stored and restore their skipped flags and notes (lock held).

        Battles the board didn't list (new orders, or beyond the menu's MAX_OPTIONS) follow in their order.
        """
        positions = {item.battle_id: index for index, item in enumerate(stored.battles)}
        items = {item.battle_id: item for item in stored.battles}
        for entry in self.priority_cache:
            item = items.get(str(entry.get("battle_id")))
            if item is None:
                continue
            entry["skipped"] = item.skipped
            if item.note and not entry.get("description"):
                entry["description"] = item.note
        self.priority_cache.sort(key=lambda entry: positions.get(str(entry.get("battle_id")), len(positions)))

    def _clear_stale_selection(self):
        """Forget the selected battle once it left the list (lock held)."""
        if self._selected and not any(entry.get("battle_id") == self._selected for entry in self.priority_cache):
            self._selected = None

    async def add_priority_from_link(
        self, link: str, description: str = "", actor: discord.abc.User | None = None
    ) -> tuple[bool, str, dict | None]:
        """Add an active battle by hand (``/priority add``) and post the board again.

        Args:
            link: The battle's WarEra link.
            description: Its note (cut to `utils.battle_board.NOTE_LIMIT` characters).
            actor: The member who added it, shown in the board's recent changes.

        Returns:
            ``(added, translation key of the result message, entry)``.
        """
        battle_id = self._parse_battle_id(link)
        if not battle_id:
            return False, "battle_orders.invalid_link", None

        battles = await warera.battles.get_active()
        if battles is None:
            return False, "battle_orders.fetch_failed", None
        battle = next((item for item in battles if self._battle_id(item) == battle_id), None)
        if not battle:
            return False, "battle_orders.not_active", None

        tournament = await self._tournament_context(battle)
        if tournament is not None and tournament["type"] != COUNTRY_TOURNAMENT_TYPE:
            if tournament["type"] is None:
                return False, "battle_orders.tournament_fetch_failed", None
            return False, "battle_orders.only_country_tournaments", None

        await self._get_country_id(ROMANIA_NAME)
        side_name, side, opponent_side_name, opponent = self._preferred_side_for_manual_entry(battle, tournament)
        token = self._entry_token(battle_id, side_name, "manual")

        entry = await self._build_entry(
            battle,
            side_name,
            side,
            opponent_side_name,
            opponent,
            source="manual",
            description=bb.clean_note(description),
            tournament=tournament,
        )
        entry["token"] = token

        async with self._lock:
            if any(existing.get("battle_id") == battle_id for existing in self.priority_cache):
                return False, "battle_orders.already_listed", None
            self._removed_auto_tokens = {
                removed_token
                for removed_token in self._removed_auto_tokens
                if removed_token.split(":", 1)[0] != battle_id
            }
            self.priority_cache.append(entry)

        await self._record_change(actor, "battle_board.change.added", entry)
        await self.update_board(repost=True)
        return True, "battle_orders.priority_added", entry

    async def set_description(
        self, entry_number: int, description: str, actor: discord.abc.User | None = None
    ) -> bool:
        """Set the note of priority ``entry_number`` (``/priority set``), cut to the board's note limit.

        Returns:
            False when there is no such priority.
        """
        async with self._lock:
            if entry_number < 1 or entry_number > len(self.priority_cache):
                return False
            entry = self.priority_cache[entry_number - 1]
            note = bb.clean_note(description)
            unchanged = (entry.get("description") or "") == note
            entry["description"] = note
            entry = dict(entry)
        if unchanged:
            return True
        key = "battle_board.change.note_set" if entry["description"] else "battle_board.change.note_removed"
        await self._record_change(actor, key, entry)
        await self.update_board()
        return True

    async def remove_priority(self, entry_number: int, actor: discord.abc.User | None = None) -> dict | None:
        """Remove priority ``entry_number`` (``/priority remove``); its order isn't added back while it lasts.

        Returns:
            The removed entry, or None when there is no such priority.
        """
        async with self._lock:
            if entry_number < 1 or entry_number > len(self.priority_cache):
                return None
            entry = self.priority_cache.pop(entry_number - 1)
            if entry.get("battle_id") and entry.get("side_name"):
                self._removed_auto_tokens.add(
                    self._entry_token(entry["battle_id"], entry["side_name"], "romania")
                )
            self._clear_stale_selection()
        await self._record_change(actor, "battle_board.change.removed", entry)
        await self.update_board()
        return entry

    async def move_priorities(
        self, entry_number_a: int, entry_number_b: int, actor: discord.abc.User | None = None
    ) -> str | None:
        """Swap two priorities (``/priority move``).

        Returns:
            None when they were swapped, else the translation key of why not: a number that is not a
            priority (``battle_orders.invalid_numbers``) or a skipped battle, which stays where Skip put it
            until it is restored (``battle_orders.skipped_cannot_move``).
        """
        async with self._lock:
            if (
                entry_number_a < 1
                or entry_number_b < 1
                or entry_number_a > len(self.priority_cache)
                or entry_number_b > len(self.priority_cache)
            ):
                return "battle_orders.invalid_numbers"
            index_a = entry_number_a - 1
            index_b = entry_number_b - 1
            if entry_number_a != entry_number_b and (
                self.priority_cache[index_a].get("skipped") or self.priority_cache[index_b].get("skipped")
            ):
                return "battle_orders.skipped_cannot_move"
            self.priority_cache[index_a], self.priority_cache[index_b] = (
                self.priority_cache[index_b],
                self.priority_cache[index_a],
            )
        if entry_number_a != entry_number_b:
            await self._record_change(actor, "battle_board.change.swap", None, first=entry_number_a,
                                      second=entry_number_b)
            await self.update_board()
        return None

    async def get_priorities(self) -> list[dict]:
        """Copies of the priority entries in board order (skipped battles keep their number)."""
        async with self._lock:
            return [dict(entry) for entry in self.priority_cache]

    # ------------------------------------------------------------------
    # the battle board
    # ------------------------------------------------------------------

    @property
    def ready(self) -> bool:
        """Whether the board was read back after the start and the battles were read once."""
        return self._recovered and self._seeded and self._stored is None

    def _board_channel(self, guild: discord.Guild | None):
        """The ``channels.battle-orders`` channel or thread, or None (logged once)."""
        channel_id = (config.get("channels") or {}).get(BOARD_CHANNEL_KEY)
        channel = guild.get_channel_or_thread(int(channel_id)) if guild is not None and channel_id else None
        if channel is None and BOARD_CHANNEL_KEY not in self._warned:
            logger.warning("battle board: channels.%s (%s) not found in the guild", BOARD_CHANNEL_KEY, channel_id)
            self._warned.add(BOARD_CHANNEL_KEY)
        return channel

    async def _recover(self, guild: discord.Guild) -> bool:
        """After a start, adopt the newest board in the channel and read its state back.

        Older boards are deleted at the next board update. Returns False (and the read is retried next run)
        when the channel is missing or its history can't be read; no board is posted until it succeeds, so
        a second board can't replace one whose state wasn't read.
        """
        channel = self._board_channel(guild)
        if channel is None:
            return False
        try:
            read = 0
            boards = []
            async for message in channel.history(limit=BOARD_HISTORY_LIMIT):
                read += 1
                if bb.is_board_message(message, self.bot.user.id):
                    boards.append(message)
            if not boards and read >= BOARD_HISTORY_LIMIT:
                logger.warning(
                    "battle board: no board in the last %d messages; a new one is posted and an older board "
                    "(its notes and order) is not read back", BOARD_HISTORY_LIMIT,
                )
        except discord.HTTPException:
            logger.warning("battle board: could not read the channel's history; retrying next run", exc_info=True)
            return False
        async with self._lock:
            if boards:
                # history is newest first
                stored = bb.stored_board(boards[0])
                self._stored = stored
                self._board_id = boards[0].id
                self._changes = list(stored.changes)
                self._last_update = stored.last_update
                self._selected = stored.selected
                self._stale_boards.update(message.id for message in boards[1:])
                logger.info("battle board: read back %d battles from the board", len(stored.battles))
            self._recovered = True
        return True

    async def update_board(self, guild: discord.Guild | None = None, repost: bool = False) -> bool:
        """Show the current list on the board: edit it when its content changed, or post it again.

        Args:
            guild: The configured guild (looked up when None).
            repost: Send the board as a new message and delete the old one (a new order). A board that
                can't be edited (deleted by someone, or EDIT_FAILURE_LIMIT failed edits in a row) is also
                posted again.

        Returns:
            True when the board shows the current state.
        """
        guild = guild or self.bot.get_guild(config["guild"])
        channel = self._board_channel(guild)
        # nothing is shown before the stored board was applied, or a /priority change would overwrite it
        if channel is None or not self._recovered or not self._seeded or self._stored is not None:
            return False
        async with self._board_lock:
            tr = await get_translator(guild)
            async with self._lock:
                entries = [dict(entry) for entry in self.priority_cache]
                self._clear_stale_selection()
                selected = self._selected
                changes = list(self._changes)
                last_update = self._last_update
            embed = bb.build_embed(tr, entries, self._scores, changes, last_update)
            options = bb.select_options(tr, entries, selected)
            signature = bb.signature(embed, options)
            board_id = self._board_id
            if not repost and board_id is not None:
                if signature == self._board_signature:
                    return True
                try:
                    await channel.get_partial_message(board_id).edit(
                        embed=embed, view=board_view(tr, options, bool(entries)),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    self._board_signature = signature
                    self._edit_failures = 0
                    await self._delete_stale(channel)
                    return True
                except discord.NotFound:
                    logger.info("battle board: the board was deleted; posting it again")
                except discord.HTTPException:
                    self._edit_failures += 1
                    if self._edit_failures < EDIT_FAILURE_LIMIT:
                        logger.warning("battle board: could not edit the board", exc_info=True)
                        return False
                    # an edit Discord keeps refusing would freeze the board: post a new one instead
                    logger.warning("battle board: %d edits failed in a row; posting the board again",
                                   self._edit_failures, exc_info=True)
            try:
                message = await channel.send(
                    embed=embed, view=board_view(tr, options, bool(entries)),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("battle board: could not post the board", exc_info=True)
                return False
            # the new board is kept before the old one is deleted, so a failure never leaves none
            self._board_id, self._board_signature = message.id, signature
            self._edit_failures = 0
            if board_id is not None and board_id != message.id:
                self._stale_boards.add(board_id)
            await self._delete_stale(channel)
            return True

    async def _delete_stale(self, channel):
        """Delete the old boards; one that fails (other than already gone) is retried at the next update."""
        for message_id in list(self._stale_boards):
            self._stale_boards.discard(message_id)
            try:
                await channel.get_partial_message(int(message_id)).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                logger.warning("battle board: could not delete the old board %s; retrying later", message_id)
                self._stale_boards.add(message_id)

    async def _record_change(self, actor, key: str, entry: dict | None, **kwargs):
        """Add a "recent priority changes" line and make ``actor`` the last manual update.

        Args:
            actor: The member who made the change; None (a change without a member) records nothing.
            key: The ``battle_board.change.*`` text.
            entry: The battle changed, named in the text as ``{battle}``; None for texts without it.
            **kwargs: The text's other placeholders.
        """
        if actor is None:
            return
        tr = await get_translator(self.bot.get_guild(config["guild"]))
        if entry is not None:
            kwargs["battle"] = discord.utils.escape_markdown(bb.battle_name(entry))
        now = int(datetime.now(timezone.utc).timestamp())
        line = bb.change_line(tr(key, **kwargs), actor.id, now)
        self._changes = [line, *self._changes][: bb.CHANGES_SHOWN]
        self._last_update = (actor.id, now)

    # ------------------------------------------------------------------
    # board menu and buttons
    # ------------------------------------------------------------------

    def _press_problem(self, interaction: discord.Interaction) -> str | None:
        """The ``battle_board.reply.*`` key refusing a press, or None when it may go on (no I/O).

        Only government members may act, only once the board is ready, and only on the current board.
        """
        if not is_government(interaction.user):
            return "battle_board.reply.not_government"
        if not self.ready:
            return "battle_board.reply.not_ready"
        if interaction.message is None or interaction.message.id != self._board_id:
            return "battle_board.reply.outdated"
        return None

    async def _accept_press(self, interaction: discord.Interaction) -> Translator | None:
        """Acknowledge a press, then check it: the translator when it may go on, else None after a private answer.

        The press is acknowledged before the translator's database read, so it can't miss Discord's
        3-second limit.
        """
        await interaction.response.defer()
        tr = await get_translator(interaction.guild)
        problem = self._press_problem(interaction)
        if problem is not None:
            await interaction.followup.send(tr(problem), ephemeral=True)
            return None
        return tr

    async def handle_select(self, interaction: discord.Interaction, values: list[str]):
        """A battle was picked in the menu: it becomes the board's selected battle."""
        tr = await self._accept_press(interaction)
        if tr is None:
            return
        parsed = bb.parse_option_value(values[0] if values else None)
        async with self._lock:
            found = parsed is not None and any(entry.get("battle_id") == parsed[0] for entry in self.priority_cache)
            if found:
                self._selected = parsed[0]
        if not found:
            await interaction.followup.send(tr("battle_board.reply.gone"), ephemeral=True)
        await self.update_board(interaction.guild)

    async def handle_button(self, interaction: discord.Interaction, action: str):
        """A board button was pressed (see the module docstring)."""
        if action == "note":
            await self._open_note(interaction)
            return
        tr = await self._accept_press(interaction)
        if tr is None:
            return
        if action == "refresh":
            self._last_update = (interaction.user.id, int(datetime.now(timezone.utc).timestamp()))
            added = await self.check_orders(notify=True)
            await self.update_board(interaction.guild)
            await interaction.followup.send(tr("battle_orders.refreshed", count=added), ephemeral=True)
            return
        if action == "deselect":
            async with self._lock:
                self._selected = None
            await self.update_board(interaction.guild)
            return
        selected = self._selected
        if not any(entry.get("battle_id") == selected for entry in self.priority_cache):
            await interaction.followup.send(tr("battle_board.reply.select_first"), ephemeral=True)
            return
        if action == "skip":
            await self._toggle_skip(interaction, tr, selected)
        else:
            await self._move(interaction, tr, selected, action)

    async def _open_note(self, interaction: discord.Interaction):
        """Note was pressed: open the selected battle's note form, or refuse privately.

        A form must be the first answer (within 3 seconds), so nothing is read from the database: the
        texts follow the member's Discord language, and the form opens with the note held in memory.
        """
        tr = Translator("ro" if interaction.locale == discord.Locale.romanian else "en")
        problem = self._press_problem(interaction)
        selected = self._selected
        entry = next((entry for entry in self.priority_cache if entry.get("battle_id") == selected), None)
        if problem is None and entry is None:
            problem = "battle_board.reply.select_first"
        if problem is not None:
            await interaction.response.send_message(tr(problem), ephemeral=True)
            return
        await interaction.response.send_modal(NoteModal(self, tr, selected, entry.get("description") or ""))

    async def _move(self, interaction: discord.Interaction, tr: Translator, battle_id: str, action: str):
        """Move the selected battle (Top, Up, Down, Bottom) and update the board.

        A battle never moves past the menu's last place (MAX_OPTIONS), so it stays selectable and its
        note and skip flag stay stored in the board. A skipped battle can't be moved until Skip restores it
        (other battles may still move past it).
        """
        async with self._lock:
            index = next(
                (i for i, entry in enumerate(self.priority_cache) if entry.get("battle_id") == battle_id), None
            )
            locked = index is not None and bool(self.priority_cache[index].get("skipped"))
            if index is None or locked:
                entry = None if index is None else dict(self.priority_cache[index])
                target = index
            else:
                target = bb.move_target(index, len(self.priority_cache), action)
                if target > index:
                    # downward moves stop at the menu's last place (a battle already below it stays put)
                    target = max(index, min(target, bb.MAX_OPTIONS - 1))
                entry = self.priority_cache[index]
                if target != index:
                    self.priority_cache.insert(target, self.priority_cache.pop(index))
        if entry is None:
            await interaction.followup.send(tr("battle_board.reply.gone"), ephemeral=True)
            return
        name = discord.utils.escape_markdown(bb.battle_name(entry))
        if locked:
            await interaction.followup.send(tr("battle_board.reply.skipped_locked", battle=name), ephemeral=True)
            return
        if target == index:
            key = "battle_board.reply.already_top" if action in ("top", "up") else "battle_board.reply.already_bottom"
            await interaction.followup.send(tr(key, battle=name), ephemeral=True)
            return
        await self._record_change(interaction.user, "battle_board.change.move", entry, old=index + 1, new=target + 1)
        await self.update_board(interaction.guild)

    async def _toggle_skip(self, interaction: discord.Interaction, tr: Translator, battle_id: str):
        """Strike the selected battle through as dropped and move it to the bottom, or restore it, and update the board.

        A skipped battle goes to the last place, but never past the menu's last place (MAX_OPTIONS), like
        Bottom. A restored battle stays where it is.
        """
        async with self._lock:
            index = next(
                (i for i, entry in enumerate(self.priority_cache) if entry.get("battle_id") == battle_id), None
            )
            entry = None
            if index is not None:
                entry = self.priority_cache[index]
                entry["skipped"] = not entry.get("skipped")
                if entry["skipped"]:
                    target = max(index, min(len(self.priority_cache) - 1, bb.MAX_OPTIONS - 1))
                    self.priority_cache.insert(target, self.priority_cache.pop(index))
                entry = dict(entry)
        if entry is None:
            await interaction.followup.send(tr("battle_board.reply.gone"), ephemeral=True)
            return
        key = "battle_board.change.skip" if entry["skipped"] else "battle_board.change.unskip"
        await self._record_change(interaction.user, key, entry)
        await self.update_board(interaction.guild)

    async def handle_note(self, interaction: discord.Interaction, battle_id: str, text: str):
        """The note form was sent: set (or, when empty, remove) the battle's note and update the board."""
        await interaction.response.defer()
        tr = await get_translator(interaction.guild)
        if not is_government(interaction.user):
            await interaction.followup.send(tr("battle_board.reply.not_government"), ephemeral=True)
            return
        note = bb.clean_note(text)
        async with self._lock:
            entry = next((entry for entry in self.priority_cache if entry.get("battle_id") == battle_id), None)
            changed = entry is not None and (entry.get("description") or "") != note
            if changed:
                entry["description"] = note
                entry = dict(entry)
        if entry is None:
            await interaction.followup.send(tr("battle_board.reply.gone"), ephemeral=True)
            return
        if changed:
            key = "battle_board.change.note_set" if note else "battle_board.change.note_removed"
            await self._record_change(interaction.user, key, entry)
            await self.update_board(interaction.guild)

    def format_priority_title(self, entry: dict, tr: Translator) -> str:
        side = tr(f"common.side.{entry.get('side_name')}").capitalize()
        opponent_side = tr(f"common.side.{entry.get('opponent_side_name')}").capitalize()
        if entry.get("is_tournament"):
            return tr(
                "battle_orders.tournament_title",
                side=side,
                side_team=self._format_team(entry.get("side_team_names"), tr, compact=True),
                opponent_team=self._format_team(entry.get("opponent_team_names"), tr, compact=True),
                opponent_side=opponent_side,
            )
        unknown = tr("common.unknown")
        side_country = country_with_flag(entry.get("side_country_name"), left=True, unknown=unknown)
        opponent_country = country_with_flag(entry.get("opponent_country_name"), left=False, unknown=unknown)
        return f"{side} {side_country} - {opponent_country} {opponent_side}"

    async def _build_entry(
        self,
        battle: dict,
        side_name: str,
        side: dict,
        opponent_side_name: str,
        opponent: dict,
        source: str,
        description: str,
        tournament: dict | None = None,
    ) -> dict:
        battle_id = self._battle_id(battle) or "unknown"
        if tournament is not None:
            side_team_names, opponent_team_names = await asyncio.gather(
                self._country_names(tournament["teams"].get(side_name, [])),
                self._country_names(tournament["teams"].get(opponent_side_name, [])),
            )
            return {
                "token": self._entry_token(battle_id, side_name, source),
                "source": source,
                "battle_id": battle_id,
                "battle_link": f"https://app.warera.io/battle/{battle_id}",
                "side_name": side_name,
                "opponent_side_name": opponent_side_name,
                "side_team_names": side_team_names,
                "opponent_team_names": opponent_team_names,
                "is_tournament": True,
                "tournament_name": tournament["name"],
                # read by the manual-priority message ("... in [region](link)"); None shows a translated fallback
                "region_name": tournament["name"],
                "description": description or "",
            }

        side_country_id = str(side.get("country") or "")
        opponent_country_id = str(opponent.get("country") or "")
        side_country_name, opponent_country_name = await asyncio.gather(
            self._country_name(side_country_id),
            self._country_name(opponent_country_id),
        )
        region_name = await self._region_name(battle)

        return {
            "token": self._entry_token(battle_id, side_name, source),
            "source": source,
            "battle_id": battle_id,
            "battle_link": f"https://app.warera.io/battle/{battle_id}",
            "side_name": side_name,
            "opponent_side_name": opponent_side_name,
            "side_country_id": side_country_id,
            "opponent_country_id": opponent_country_id,
            "side_country_name": side_country_name,
            "opponent_country_name": opponent_country_name,
            "region_name": region_name,
            "description": description or "",
        }

    def _preferred_side_for_manual_entry(
        self, battle: dict, tournament: dict | None = None
    ) -> tuple[str, dict, str, dict]:
        attacker = battle.get("attacker") or {}
        defender = battle.get("defender") or {}
        romania_id = next(
            (
                country_id
                for country_id, name in self._country_cache.items()
                if name.lower() == ROMANIA_NAME.lower()
            ),
            None,
        )
        if tournament is not None:
            # in a country tournament Romania fights as one country of a team
            teams = tournament["teams"]
            if romania_id and str(romania_id) in teams.get("defender", []):
                return "defender", defender, "attacker", attacker
            return "attacker", attacker, "defender", defender
        if romania_id and str(romania_id) == str(attacker.get("country") or ""):
            return "attacker", attacker, "defender", defender
        if romania_id and str(romania_id) == str(defender.get("country") or ""):
            return "defender", defender, "attacker", attacker
        return "attacker", attacker, "defender", defender

    async def _tournament_context(self, battle: dict) -> dict | None:
        """None for regular battles. For tournament battles: {"type", "name", "teams": {side: [country ids]}};
        "type" is None when the tournament could not be fetched, "name" is None when unknown."""
        if battle.get("type") != TOURNAMENT_BATTLE_TYPE:
            return None
        context = {"type": None, "name": None, "teams": {}}
        tournament = await self._cached_lookup(
            self._tournaments_cache, str(battle.get("tournament") or ""), warera.tournaments.get
        )
        if tournament is None:
            return context
        context["type"] = tournament.get("type")
        context["name"] = str(tournament["name"]) if tournament.get("name") else None
        if context["type"] != COUNTRY_TOURNAMENT_TYPE:
            return context

        side_names = ("attacker", "defender")
        teams = await asyncio.gather(
            *(
                self._cached_lookup(
                    self._tournament_teams_cache,
                    str((battle.get(side_name) or {}).get("tournamentTeam") or ""),
                    warera.tournaments.get_team,
                )
                for side_name in side_names
            )
        )
        for side_name, team in zip(side_names, teams):
            context["teams"][side_name] = [str(country_id) for country_id in (team or {}).get("countries") or []]
        return context

    async def _cached_lookup(self, cache: dict[str, tuple[dict, float]], key: str, fetch) -> dict | None:
        if not key:
            return None
        now = time.monotonic()
        cached = cache.get(key)
        if cached and now - cached[1] < TOURNAMENT_CACHE_TTL_SECONDS:
            return cached[0]
        value = await fetch(key)
        # failures are not cached so the next cycle retries
        if value is not None:
            cache[key] = (value, now)
        return value

    async def _country_names(self, country_ids: list[str]) -> list[str]:
        return list(await asyncio.gather(*(self._country_name(country_id) for country_id in country_ids)))

    def _format_team(self, country_names: list[str] | None, tr: Translator, compact: bool = False) -> str:
        unknown = tr("common.unknown")
        if not country_names:
            return unknown
        if compact:
            return ", ".join(country_flag(name) or name or unknown for name in country_names)
        return ", ".join(country_with_flag(name, left=True, unknown=unknown) for name in country_names)

    async def _get_country_id(self, country_name: str) -> str | None:
        now = time.monotonic()
        cache_key = country_name.lower()
        cached = self._country_id_cache.get(cache_key)
        if cached and now - cached[1] < 24 * 60 * 60:
            return cached[0]

        countries = await warera.countries.get_all() or []
        for country in countries:
            name = str(country.get("name") or "")
            country_id = str(country.get("_id") or country.get("id") or "")
            if not name or not country_id:
                continue
            self._country_cache[country_id] = name
            if name.lower() == country_name.lower():
                self._country_id_cache[cache_key] = (country_id, now)
                return country_id
        self._country_id_cache[cache_key] = (None, now)
        return None

    async def _country_name(self, country_id: str) -> str | None:
        # None is shown as a translated "unknown"
        if not country_id:
            return None
        if country_id in self._country_cache:
            return self._country_cache[country_id]
        country = await warera.countries.get(country_id)
        name = country.get("name") if isinstance(country, dict) else None
        self._country_cache[country_id] = str(name or country_id)
        return self._country_cache[country_id]

    async def _region_name(self, battle: dict) -> str | None:
        region_id = self._region_id(battle)
        # None is shown as a translated "Unknown region"
        if not region_id:
            return None

        now = time.monotonic()
        cached = self._regions_cache.get(region_id)
        if cached and now - cached[1] < REGION_CACHE_TTL_SECONDS:
            return cached[0]

        region_obj = await warera.regions.get(region_id)
        if isinstance(region_obj, dict):
            name = str(region_obj.get("name") or region_id)
        else:
            name = region_id

        self._regions_cache[region_id] = (name, now)
        return name

    def _region_id(self, battle: dict) -> str | None:
        region = battle.get("region")
        if not region:
            defender = battle.get("defender") or {}
            attacker = battle.get("attacker") or {}
            region = defender.get("region") or attacker.get("region")
        return str(region) if region else None

    def _battle_id(self, battle: dict) -> str | None:
        battle_id = battle.get("_id") or battle.get("id") or battle.get("battleId")
        return str(battle_id) if battle_id else None

    def _entry_token(self, battle_id: str, side_name: str, source: str) -> str:
        return f"{battle_id}:{side_name}:{source}"

    def _parse_battle_id(self, link: str) -> str | None:
        match = BATTLE_LINK_RE.search(link or "")
        return match.group(1) if match else None


async def setup(bot: commands.Bot):
    """Load the job (discord.py extension entry point)."""
    await bot.add_cog(BattleOrderMonitorJob(bot))

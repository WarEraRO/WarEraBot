"""mu_transfers: the fight/eco transfer board of a group of military units, in its ``battleManagementId`` thread.

A group is every configured unit that shares one ``channelId``. The group's board lives in the
``threadIds.battleManagementId`` thread of its host, the first unit of the group (config order) that sets
it; the host's id keys the board's buttons and title link, but on the board every unit of the group is
equal. The board lists the players who will switch to fight and to eco (a tag chosen per move, which only
picks the list), each with the day they must move, the unit they leave and the unit of the group they join
(⏳ when it has no place for them yet; places go per unit in order of day), then every unit of the group
with its members, capacity and free places once every move is done. Units are shown by their in-game
names. See `utils.mu_transfers` for the arithmetic.

Buttons (``DynamicItem`` items, so they keep working after a restart), all for the in-game owner and
commanders of any unit of the group (matched through the bot's player link) and the Developer role:

- **Add player**: a form with the list (fight or eco), the in-game name, the unit they join (every unit of
  the group is offered, full ones too: the move then waits for a place) and the day. Any player may be
  added: a member of a unit of the group frees a place there, anyone else counts as from outside. A player
  already in the chosen unit, or already listed, is refused.
- **Remove player**: a form with a menu of the listed players.
- **Refresh**: reads the units' members again. Moves that are done (the player is in the unit they join)
  are removed; a player still not moved after their day is crossed out, and a crossed-out entry is removed
  at the next refresh. Nothing else reads the counts.

The hourly loop (``task_intervals.mu_transfers``) only keeps the board the thread's last message: when
anything was posted after it, the board is posted again (same state, no API read) and the old one deleted.

State lives in memory and in the board's title link (no database). When the bot starts it reads the thread's
last HISTORY_LIMIT messages, adopts its newest board (deleting older ones), reads back the state (a version 1
board of one unit is converted) and redraws it; with no board it reads the units and posts one. Until then
the buttons answer "not ready".
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from config import config, task_interval
from utils import db
from utils import mu_transfers as mt
from utils.api import warera
from utils.common import is_developer, to_local
from utils.contract_requests import is_unit_commander
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

ACTIONS = ("add", "remove", "refresh")
# messages read after a start to find the board (the thread is also used for talk; a board buried deeper is
# not found and a new one is posted)
HISTORY_LIMIT = 1000
# wait between attempts to find or post a board after a start
RETRY_DELAY = 300
# a Refresh pressed this soon after the last one only gets a reply
REFRESH_COOLDOWN = timedelta(seconds=30)
# a member refused as not a leader gets the refusal at once (no form) for this long
DENIED_TTL = timedelta(minutes=10)
GAME_CONFIG_TTL = timedelta(hours=1)
FORM_TIMEOUT = 600
# Discord limits for modal titles, labels, descriptions and menu texts
MODAL_TITLE_LIMIT = 45
LABEL_LIMIT = 45
DESCRIPTION_LIMIT = 100
OPTION_LIMIT = 100
NAME_LIMIT = 40


@dataclass
class Board:
    """One group's board at run time.

    Attributes:
        unit: The host unit's ``military_units[]`` entry.
        state: The board state; None until it was read back or posted.
        message_id: The board message.
        refreshed_at: When the last refresh ended (for REFRESH_COOLDOWN); None before the first.
        stale: Older board messages still to delete.
    """

    unit: dict
    state: mt.BoardState | None = None
    message_id: int | None = None
    refreshed_at: datetime | None = None
    stale: set[int] = field(default_factory=set)

    @property
    def host_id(self) -> str:
        """The host unit's id, which keys the board's buttons and title link."""
        return str(self.unit["id"])

    @property
    def units(self) -> list[str]:
        """Every unit of the group, the host included, in config order; read from the config each time."""
        return mt.group_ids(self.unit)


def client_translator(interaction: discord.Interaction) -> Translator:
    """A translator in the member's Discord language, made without a database read (for answers before a form)."""
    return Translator("ro" if interaction.locale == discord.Locale.romanian else "en")


def local_today():
    """Today's calendar day in the configured timezone."""
    return to_local(datetime.now(timezone.utc)).date()


async def _route(interaction: discord.Interaction, handler: str, *args):
    """Pass a press or a form to the job's ``handler`` method; answer "not ready" when the job isn't loaded."""
    job = interaction.client.get_cog(MuTransfersJob.__cog_name__)
    if job is None:
        await interaction.response.send_message(client_translator(interaction)("mu_transfers.reply.not_ready"),
                                                ephemeral=True)
        return
    await getattr(job, handler)(interaction, *args)


class BoardButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=rf"{mt.CUSTOM_ID_PREFIX}:(?P<action>add|remove|refresh):(?P<mu>[a-f\d]{{24}})",
):
    """A board button (Add player, Remove player, Refresh) of the board whose host unit is ``mu``."""

    STYLES = {
        "add": ("➕", discord.ButtonStyle.success),
        "remove": ("➖", discord.ButtonStyle.danger),
        "refresh": ("🔄", discord.ButtonStyle.secondary),
    }

    def __init__(self, action: str, mu_id: str, label: str | None = None):
        """Build the ``action`` button (one of ACTIONS) of the board whose host unit is ``mu_id``."""
        emoji, style = self.STYLES[action]
        super().__init__(discord.ui.Button(
            custom_id=f"{mt.CUSTOM_ID_PREFIX}:{action}:{mu_id}", label=label, emoji=emoji, style=style,
        ))
        self.action = action
        self.mu_id = mu_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        """Rebuild the button from a pressed component's custom id (works for boards posted before a restart)."""
        return cls(match["action"], match["mu"])

    async def callback(self, interaction: discord.Interaction):
        """Hand the press to the job."""
        await _route(interaction, "handle_button", self.action, self.mu_id)


def board_view(tr: Translator, mu_id: str) -> discord.ui.View:
    """The board's buttons; presses are routed by custom id, so the view needs no timeout."""
    view = discord.ui.View(timeout=None)
    for action in ACTIONS:
        view.add_item(BoardButton(action, mu_id, label=tr(f"mu_transfers.button.{action}")))
    return view


class AddModal(discord.ui.Modal):
    """The Add form: the list, the in-game name, the unit of the group the player joins and the day."""

    def __init__(self, tr: Translator, mu_id: str, days: list, units: list[tuple[str, str, str]]):
        """Build the form.

        Args:
            tr: Translator of the member's Discord language.
            mu_id: The board's host unit.
            days: The days to offer (`utils.mu_transfers.date_choices`).
            units: ``(unit id, in-game name, description)`` of the group's units (at least the host); the
                first MAX_UNITS are offered.
        """
        super().__init__(title=tr("mu_transfers.modal.add_title")[:MODAL_TITLE_LIMIT], timeout=FORM_TIMEOUT)
        self.mu_id = mu_id
        self.kind_select = discord.ui.Select(options=[
            discord.SelectOption(label=tr("mu_transfers.modal.kind_fight")[:OPTION_LIMIT], value=mt.FIGHT,
                                 emoji="⚔️"),
            discord.SelectOption(label=tr("mu_transfers.modal.kind_eco")[:OPTION_LIMIT], value=mt.ECO, emoji="🏭"),
        ])
        self.add_item(discord.ui.Label(text=tr("mu_transfers.modal.kind")[:LABEL_LIMIT], component=self.kind_select))
        self.player = discord.ui.TextInput(placeholder=tr("mu_transfers.modal.player_hint")[:OPTION_LIMIT],
                                           max_length=NAME_LIMIT)
        self.add_item(discord.ui.Label(text=tr("mu_transfers.modal.player")[:LABEL_LIMIT],
                                       description=tr("mu_transfers.modal.player_desc")[:DESCRIPTION_LIMIT],
                                       component=self.player))
        self.unit_select = discord.ui.Select(options=[
            discord.SelectOption(label=name[:OPTION_LIMIT], value=unit_id,
                                 description=description[:DESCRIPTION_LIMIT])
            for unit_id, name, description in units[:mt.MAX_UNITS]
        ])
        self.add_item(discord.ui.Label(text=tr("mu_transfers.modal.unit")[:LABEL_LIMIT],
                                       description=tr("mu_transfers.modal.unit_desc")[:DESCRIPTION_LIMIT],
                                       component=self.unit_select))
        self.day_select = discord.ui.Select(options=[
            discord.SelectOption(label=mt.day_label(tr, day)[:OPTION_LIMIT], value=day.strftime(mt.DATE_FORMAT))
            for day in days
        ])
        self.add_item(discord.ui.Label(text=tr("mu_transfers.modal.day")[:LABEL_LIMIT], component=self.day_select))

    async def on_submit(self, interaction: discord.Interaction):
        """Hand the answers to the job, which checks them."""
        unit = self.unit_select.values[0] if self.unit_select.values else None
        await _route(interaction, "handle_add", self.mu_id, self.kind_select.values[0], self.player.value,
                     self.day_select.values[0], unit)


class RemoveModal(discord.ui.Modal):
    """The Remove form: a menu of the listed players."""

    def __init__(self, tr: Translator, mu_id: str, options: list[tuple[str, str]]):
        """Build the form; ``options`` are ``(player id, label)`` of the listed players."""
        super().__init__(title=tr("mu_transfers.modal.remove_title")[:MODAL_TITLE_LIMIT], timeout=FORM_TIMEOUT)
        self.mu_id = mu_id
        self.player_select = discord.ui.Select(options=[
            discord.SelectOption(label=label[:OPTION_LIMIT], value=player_id)
            for player_id, label in options[:mt.MAX_ENTRIES]
        ])
        self.add_item(discord.ui.Label(text=tr("mu_transfers.modal.remove_player")[:LABEL_LIMIT],
                                       component=self.player_select))

    async def on_submit(self, interaction: discord.Interaction):
        """Hand the choice to the job."""
        await _route(interaction, "handle_remove", self.mu_id, self.player_select.values[0])


class MuTransfersJob(commands.Cog):
    """The fight/eco transfer boards and their buttons (see the module docstring)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # host unit id -> its group's board
        self._boards: dict[str, Board] = {
            str(unit["id"]): Board(unit) for unit in mt.board_hosts()
        }
        self._player_names: dict[str, str] = {}
        self._mu_names: dict[str, str] = {}
        # Discord id -> when the member was refused as not a leader
        self._denied: dict[int, datetime] = {}
        self._game_config: dict | None = None
        self._game_config_at: datetime | None = None
        # guards every board's state and message: each change re-reads the state inside it
        self._lock = asyncio.Lock()
        self._start_task: asyncio.Task | None = None

    async def cog_load(self):
        """Register the persistent buttons, start looking for the boards and start the hourly position check."""
        if self.bot is not None:
            self.bot.add_dynamic_items(BoardButton)
            self._start_task = asyncio.create_task(self._start())
            self.mu_transfers.start()

    async def cog_unload(self):
        """Stop the tasks and unregister the buttons."""
        self.mu_transfers.cancel()
        if self._start_task is not None:
            self._start_task.cancel()
        if self.bot is not None:
            self.bot.remove_dynamic_items(BoardButton)

    # ------------------------------------------------------------------
    # start: find or post the boards
    # ------------------------------------------------------------------

    async def _start(self):
        """Find or post every board, retrying the ones that failed every RETRY_DELAY seconds."""
        await self.bot.wait_until_ready()
        while True:
            pending = [board for board in self._boards.values() if board.state is None]
            if not pending:
                return
            guild = self.bot.get_guild(config["guild"])
            for board in pending:
                try:
                    if guild is not None:
                        await self._setup(guild, board)
                except Exception:
                    logger.exception("mu_transfers: could not set up the board of %s", board.host_id)
            if any(board.state is None for board in self._boards.values()):
                await asyncio.sleep(RETRY_DELAY)

    async def _channel(self, guild: discord.Guild, board: Board):
        """The board's thread, or None (logged)."""
        thread_id = (board.unit.get("threadIds") or {}).get(mt.THREAD_KEY)
        channel = guild.get_channel_or_thread(int(thread_id))
        if channel is None:
            try:
                channel = await guild.fetch_channel(int(thread_id))
            except discord.HTTPException:
                logger.warning("mu_transfers: thread %s of %s not found", thread_id, board.host_id)
                return None
        return channel

    async def _setup(self, guild: discord.Guild, board: Board):
        """Adopt the newest board in the thread (deleting older ones) and redraw it, or read the units and post a new one.

        The adopted board is redrawn so a board from an older version (its link and its layout) is brought
        up to date; a failed redraw is only logged, since the adopted message still carries the state. Leaves
        ``board.state`` None when the thread, its history or the units can't be read, so `_start` tries again
        later and no second board is posted.
        """
        channel = await self._channel(guild, board)
        if channel is None:
            return
        try:
            found = [
                (message.id, state) async for message in channel.history(limit=HISTORY_LIMIT)
                if message.author.id == self.bot.user.id and message.embeds
                for state in [mt.decode_state(message.embeds[0].url, board.host_id)] if state is not None
            ]
        except discord.HTTPException:
            logger.warning("mu_transfers: could not read thread %s; retrying later", channel.id, exc_info=True)
            return
        async with self._lock:
            if found:
                # history is newest first
                board.message_id, board.state = found[0]
                board.stale.update(message_id for message_id, _ in found[1:])
                await self._load_names(board.state, board.units)
                await self._delete_stale(channel, board)
                logger.info("mu_transfers: board of %s read back (%d players listed)",
                            board.host_id, len(board.state.entries))
                if not await self._write(guild, board):
                    logger.warning("mu_transfers: could not redraw the board of %s; it keeps its old look until "
                                   "the next change", board.host_id)
                return
            state = mt.BoardState(host_id=board.host_id)
            if await self._refresh_state(board, state) is None:
                logger.warning("mu_transfers: could not read the units of %s; retrying later", board.host_id)
                return
            board.state = state
            if not await self._write(guild, board):
                board.state = None

    async def _delete_stale(self, channel, board: Board):
        """Delete older boards; one that fails (other than already gone) is kept for a later attempt.

        Never raises: a failed deletion must not turn a board write that succeeded into a failure.
        """
        for message_id in list(board.stale):
            try:
                await channel.get_partial_message(message_id).delete()
                board.stale.discard(message_id)
            except discord.NotFound:
                board.stale.discard(message_id)
            except Exception:
                logger.warning("mu_transfers: could not delete the old board %s", message_id, exc_info=True)

    # ------------------------------------------------------------------
    # the hourly position check
    # ------------------------------------------------------------------

    @tasks.loop(**task_interval("mu_transfers"))
    async def mu_transfers(self):
        """Keep every board the last message of its thread: post a buried board again (no API read)."""
        guild = self.bot.get_guild(config["guild"])
        if guild is None:
            return
        for board in self._boards.values():
            try:
                await self._keep_last(guild, board)
            except Exception:
                logger.exception("mu_transfers: could not check the position of the board of %s", board.host_id)

    @mu_transfers.before_loop
    async def before_mu_transfers(self):
        """Wait until the bot is connected."""
        await self.bot.wait_until_ready()

    async def _keep_last(self, guild: discord.Guild, board: Board):
        """Post the board again when any message follows it; nothing when it is last or its state isn't loaded."""
        async with self._lock:
            if board.state is None or board.message_id is None:
                return
            channel = await self._channel(guild, board)
            if channel is None:
                return
            try:
                newest = [message async for message in channel.history(limit=1)]
            except discord.HTTPException:
                logger.warning("mu_transfers: could not read thread %s; checking next hour", channel.id)
                return
            if newest and newest[0].id == board.message_id:
                return
            await self._write(guild, board, repost=True)

    # ------------------------------------------------------------------
    # data
    # ------------------------------------------------------------------

    async def _get_game_config(self) -> dict | None:
        """gameConfig, cached GAME_CONFIG_TTL; the last good copy when a read fails."""
        now = datetime.now(timezone.utc)
        if self._game_config is None or self._game_config_at is None or now - self._game_config_at >= GAME_CONFIG_TTL:
            game_config = await warera.game.get_config()
            if game_config:
                self._game_config, self._game_config_at = game_config, now
        return self._game_config

    async def _load_names(self, state: mt.BoardState, extra_units=()):
        """Fetch the names missing from the caches; best effort.

        Covers the players listed, the units counted or named by an entry, and ``extra_units`` (the group's
        units, so one added to the group since the board was last written is shown by name too).
        """
        players = [entry.player for entry in state.entries if entry.player not in self._player_names]
        named = {mu_id for entry in state.entries for mu_id in (entry.source, entry.dest) if mu_id}
        units = [mu_id for mu_id in {*state.counts, *named, *extra_units} if mu_id not in self._mu_names]
        users, mus = await asyncio.gather(
            warera.users.get_many(players) if players else asyncio.sleep(0, {}),
            warera.mus.get_many(units) if units else asyncio.sleep(0, {}),
        )
        self._remember_names(users or {}, mus or {})

    def _remember_names(self, users: dict, mus: dict):
        """Keep the usernames and unit names of fetched users and units."""
        for user_id, user in users.items():
            if user.get("username"):
                self._player_names[str(user_id)] = user["username"]
        for mu_id, mu in mus.items():
            if mu.get("name"):
                self._mu_names[str(mu_id)] = mu["name"]

    async def _refresh_state(self, board: Board, state: mt.BoardState) -> tuple[list[str], list[str], list[str]] | None:
        """Read the units' members again into ``state`` and update the entries.

        - A move is done when the player is a member of the unit they join: the entry is removed.
        - A crossed-out entry (the player missed their day at the previous refresh) is removed.
        - An entry whose day is before today is crossed out (shown struck through, left out of the free
          places, removed at the next refresh).
        - The unit each player leaves follows their current membership: a unit of the group, else from
          outside (only once every unit of the group was read).

        Units that fail to load keep their last counts.

        Returns:
            ``(done, crossed, dropped)``: the player ids removed as done, crossed out now, and removed after
            being crossed out; None when the host unit couldn't be read (``state`` is then unchanged).
        """
        own_units = board.units
        named = [mu_id for entry in state.entries for mu_id in (entry.source, entry.dest) if mu_id]
        unit_ids = list(dict.fromkeys([*own_units, *named]))
        players = list(dict.fromkeys(entry.player for entry in state.entries))
        mus, game_config, users = await asyncio.gather(
            warera.mus.get_many(unit_ids),
            self._get_game_config(),
            warera.users.get_many(players) if players else asyncio.sleep(0, {}),
        )
        mus = mus or {}
        if board.host_id not in mus:
            return None
        self._remember_names(users or {}, mus)
        members = {mu_id: {str(user_id) for user_id in mu.get("members") or []} for mu_id, mu in mus.items()}
        counts = {}
        for mu_id in unit_ids:
            mu = mus.get(mu_id)
            if mu is not None:
                counts[mu_id] = mt.UnitCount(len(mu.get("members") or []), mt.unit_capacity(mu, game_config))
            elif mu_id in state.counts:
                counts[mu_id] = state.counts[mu_id]
        all_read = all(mu_id in members for mu_id in own_units)
        today = local_today()
        done, crossed, dropped, kept = [], [], [], []
        for entry in state.entries:
            target = entry.dest
            if target in members and entry.player in members[target]:
                done.append(entry.player)
                continue
            if entry.crossed:
                dropped.append(entry.player)
                continue
            now_in = next((mu_id for mu_id in own_units if entry.player in members.get(mu_id, ())), None)
            if now_in is not None:
                entry.source = now_in
            elif all_read:
                entry.source = None
            if entry.day < today:
                entry.crossed = True
                crossed.append(entry.player)
            kept.append(entry)
        # the group's units first, then units only an entry still names
        still_named = {mu_id for entry in kept for mu_id in (entry.source, entry.dest) if mu_id}
        state.counts = {mu_id: count for mu_id, count in counts.items()
                        if mu_id in own_units or mu_id in still_named}
        state.entries = kept
        state.refreshed_at = int(datetime.now(timezone.utc).timestamp())
        return done, crossed, dropped

    # ------------------------------------------------------------------
    # the board message
    # ------------------------------------------------------------------

    async def _write(self, guild: discord.Guild | None, board: Board, repost: bool = False) -> bool:
        """Edit the board, or post it (when ``repost``, when there is none or when it was deleted).

        The caller holds ``self._lock``. The state is only kept by the bot once this succeeded, because the
        board's link is what a restart reads back, so this never raises: any error (a name lookup, the
        translator, Discord) is logged and gives False, and the caller puts the state back. A new post is
        kept before the old board is deleted; older boards that could not be deleted yet are retried after
        every write.
        """
        try:
            return await self._write_board(guild, board, repost)
        except Exception:
            logger.exception("mu_transfers: could not write the board of %s", board.host_id)
            return False

    async def _write_board(self, guild: discord.Guild | None, board: Board, repost: bool) -> bool:
        """`_write` without its catch-all."""
        guild = guild or self.bot.get_guild(config["guild"])
        if guild is None or board.state is None:
            return False
        channel = await self._channel(guild, board)
        if channel is None:
            return False
        if any(entry.player not in self._player_names for entry in board.state.entries):
            await self._load_names(board.state)
        tr = await get_translator(guild)
        embed = mt.build_embed(tr, board.state, board.units, self._player_names, self._mu_names, local_today())
        view = board_view(tr, board.host_id)
        if board.message_id is not None and not repost:
            try:
                if isinstance(channel, discord.Thread) and channel.archived and not channel.locked:
                    await channel.edit(archived=False)
                await channel.get_partial_message(board.message_id).edit(embed=embed, view=view)
                await self._delete_stale(channel, board)
                return True
            except discord.NotFound:
                logger.info("mu_transfers: board of %s was deleted; posting a new one", board.host_id)
            except discord.HTTPException:
                logger.warning("mu_transfers: could not edit the board of %s", board.host_id, exc_info=True)
                return False
        try:
            message = await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("mu_transfers: could not post the board of %s", board.host_id, exc_info=True)
            return False
        if board.message_id is not None and board.message_id != message.id:
            board.stale.add(board.message_id)
        board.message_id = message.id
        await self._delete_stale(channel, board)
        return True

    # ------------------------------------------------------------------
    # buttons and forms
    # ------------------------------------------------------------------

    def _board(self, mu_id: str) -> Board | None:
        """The ready board whose host unit is ``mu_id``, or None."""
        board = self._boards.get(str(mu_id))
        return board if board is not None and board.state is not None else None

    def _recently_denied(self, member_id: int) -> bool:
        """Whether the member was refused as not a leader within DENIED_TTL."""
        denied_at = self._denied.get(member_id)
        return denied_at is not None and datetime.now(timezone.utc) - denied_at < DENIED_TTL

    async def handle_button(self, interaction: discord.Interaction, action: str, mu_id: str):
        """A board button was pressed: open the Add or Remove form, or refresh.

        Forms must be the first answer (within 3 seconds), so only in-memory checks run before them, with a
        translator in the member's Discord language; the leader check runs when the form is sent (Refresh
        runs it right after acknowledging the press).
        """
        tr = client_translator(interaction)
        board = self._board(mu_id)
        if board is None:
            await interaction.response.send_message(tr("mu_transfers.reply.not_ready"), ephemeral=True)
            return
        if not is_developer(interaction.user) and self._recently_denied(interaction.user.id):
            await interaction.response.send_message(tr("mu_transfers.reply.not_leader"), ephemeral=True)
            return
        if action == "refresh":
            await self._refresh(interaction, board)
            return
        if action == "add":
            if len(board.state.entries) >= mt.MAX_ENTRIES:
                await interaction.response.send_message(tr("mu_transfers.reply.full", max=mt.MAX_ENTRIES),
                                                        ephemeral=True)
                return
            units = [
                (unit_id, self._mu_names.get(unit_id, unit_id),
                 tr("mu_transfers.modal.unit_option", count=mt.count_text(board.state.counts.get(unit_id)),
                    free=mt.signed(mt.free_after(board.state, unit_id))))
                for unit_id in board.units
            ]
            days = mt.date_choices(local_today())
            await interaction.response.send_modal(AddModal(tr, board.host_id, days, units))
            return
        if not board.state.entries:
            await interaction.response.send_message(tr("mu_transfers.reply.nothing_to_remove"), ephemeral=True)
            return
        options = [
            (entry.player, tr("mu_transfers.modal.remove_option",
                              player=self._player_names.get(entry.player, entry.player),
                              list=tr(f"mu_transfers.list.{entry.kind}"),
                              unit=self._mu_names.get(entry.dest, entry.dest or "?"),
                              day=mt.day_label(tr, entry.day)))
            for entry in board.state.entries
        ]
        await interaction.response.send_modal(RemoveModal(tr, board.host_id, options))

    async def _check_leader(self, interaction: discord.Interaction, tr: Translator, board: Board) -> bool:
        """Whether the member may use the board's buttons; sends the refusal when not.

        Developers always may. Anyone else must be linked to a WarEra player in the bot's ``users`` table (only
        read) who owns or commands, in the game, any unit of the board's group (read in one call). When some
        unit could not be read and none of those read lets the member in, the answer is an API error, not a
        refusal, so a failed read never holds a real leader back for DENIED_TTL. The interaction must
        already be deferred.
        """
        if is_developer(interaction.user):
            return True
        api_id = await asyncio.to_thread(db.find_api_id_by_discord_id, interaction.user.id)
        if not api_id:
            await interaction.followup.send(tr("mu_transfers.reply.not_registered"), ephemeral=True)
            return False
        units = board.units
        mus = await warera.mus.get_many(units) or {}
        if any(is_unit_commander(mus.get(mu_id), api_id) for mu_id in units if mus.get(mu_id)):
            self._denied.pop(interaction.user.id, None)
            return True
        if any(not mus.get(mu_id) for mu_id in units):
            await interaction.followup.send(tr("mu_transfers.reply.api_error"), ephemeral=True)
            return False
        self._denied[interaction.user.id] = datetime.now(timezone.utc)
        await interaction.followup.send(tr("mu_transfers.reply.not_leader"), ephemeral=True)
        return False

    @staticmethod
    async def _translator(interaction: discord.Interaction) -> Translator:
        """The server-language translator; the member's Discord language when the setting can't be read."""
        try:
            return await get_translator(interaction.guild)
        except Exception:
            logger.warning("mu_transfers: could not read the server language", exc_info=True)
            return client_translator(interaction)

    @staticmethod
    async def _answer_errors(interaction: discord.Interaction, tr: Translator, work):
        """Run ``work`` (a coroutine answering a deferred interaction); on an error, log it and answer anyway.

        Without this a failed lookup would leave the member's reply on "thinking…" for good. The state is
        safe either way: changes are put back inside the handlers when the board write fails (`_write` never
        raises).
        """
        try:
            await work
        except Exception:
            logger.exception("mu_transfers: a board action failed")
            try:
                await interaction.followup.send(tr("mu_transfers.reply.api_error"), ephemeral=True)
            except discord.HTTPException:
                pass

    async def handle_add(self, interaction: discord.Interaction, mu_id: str, kind: str, name: str, day_text: str,
                         unit_id: str | None):
        """The Add form was sent: check the member and the player, then list the move."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        tr = await self._translator(interaction)
        await self._answer_errors(interaction, tr, self._add(interaction, tr, mu_id, kind, name, day_text, unit_id))

    async def _add(self, interaction: discord.Interaction, tr: Translator, mu_id: str, kind: str, name: str,
                   day_text: str, unit_id: str | None):
        """`handle_add` once the form was acknowledged.

        Any player may be added, to either list, into any unit of the group. A player already listed, or
        already in the chosen unit, is refused; a full unit is not (the move waits for a place). A move that
        would make the board's link longer than Discord allows is refused too.
        """

        async def reply(key: str, **kwargs):
            await interaction.followup.send(tr(f"mu_transfers.reply.{key}", **kwargs), ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())

        board = self._board(mu_id)
        if board is None:
            await reply("not_ready")
            return
        if not await self._check_leader(interaction, tr, board):
            return
        name = (name or "").strip()
        day = mt.parse_day(day_text)
        if kind not in mt.LISTS or not name or day is None:
            await reply("bad_form")
            return
        if not unit_id:
            await reply("unit_required")
            return
        user = await warera.users.find_by_name(name)
        if user is None:
            await reply("player_not_found", player=discord.utils.escape_markdown(name))
            return
        player_id = str(user.get("_id") or "")
        if not mt.is_id(player_id):
            # the board's link can only hold 24-hex ids
            await reply("api_error")
            return
        player = discord.utils.escape_markdown(user.get("username") or name)
        current = str(user.get("mu") or "")
        unit = discord.utils.escape_markdown(self._mu_names.get(unit_id, unit_id))
        async with self._lock:
            state = board.state
            own_units = board.units
            if any(entry.player == player_id for entry in state.entries):
                await reply("already_listed", player=player)
                return
            if len(state.entries) >= mt.MAX_ENTRIES:
                await reply("full", max=mt.MAX_ENTRIES)
                return
            if unit_id not in own_units:
                await reply("bad_unit")
                return
            if current == unit_id:
                await reply("already_member", player=player, unit=unit)
                return
            entry = mt.Entry(player_id, kind, day, source=current if current in own_units else None, dest=unit_id)
            state.entries.append(entry)
            if len(mt.board_url(state)) > mt.URL_LIMIT:
                state.entries.remove(entry)
                await reply("too_long")
                return
            self._player_names[player_id] = user.get("username") or name
            if not await self._write(interaction.guild, board):
                state.entries.remove(entry)
                await reply("write_failed")
                return
        await reply("added", player=player, list=tr(f"mu_transfers.list.{kind}"), unit=unit,
                    day=mt.day_label(tr, day))

    async def handle_remove(self, interaction: discord.Interaction, mu_id: str, player_id: str):
        """The Remove form was sent: check the member, then drop the player's move."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        tr = await self._translator(interaction)
        await self._answer_errors(interaction, tr, self._remove(interaction, tr, mu_id, player_id))

    async def _remove(self, interaction: discord.Interaction, tr: Translator, mu_id: str, player_id: str):
        """`handle_remove` once the form was acknowledged."""
        board = self._board(mu_id)
        if board is None:
            await interaction.followup.send(tr("mu_transfers.reply.not_ready"), ephemeral=True)
            return
        if not await self._check_leader(interaction, tr, board):
            return
        async with self._lock:
            entries = board.state.entries
            entry = next((entry for entry in entries if entry.player == player_id), None)
            if entry is None:
                await interaction.followup.send(tr("mu_transfers.reply.already_removed"), ephemeral=True)
                return
            index = entries.index(entry)
            entries.remove(entry)
            if not await self._write(interaction.guild, board):
                entries.insert(index, entry)
                await interaction.followup.send(tr("mu_transfers.reply.write_failed"), ephemeral=True)
                return
        player = discord.utils.escape_markdown(self._player_names.get(player_id, player_id))
        await interaction.followup.send(tr("mu_transfers.reply.removed", player=player), ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())

    async def _refresh(self, interaction: discord.Interaction, board: Board):
        """Refresh pressed: check the member, read the units again, update the entries and the board."""
        now = datetime.now(timezone.utc)
        if board.refreshed_at is not None and now - board.refreshed_at < REFRESH_COOLDOWN:
            await interaction.response.send_message(client_translator(interaction)("mu_transfers.reply.just_refreshed"),
                                                    ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        tr = await self._translator(interaction)
        await self._answer_errors(interaction, tr, self._refresh_board(interaction, tr, board))

    async def _refresh_board(self, interaction: discord.Interaction, tr: Translator, board: Board):
        """`_refresh` once the press was acknowledged."""
        if not await self._check_leader(interaction, tr, board):
            return
        async with self._lock:
            # checked again: a press that waited for the lock may come right after another refresh
            if board.refreshed_at is not None and datetime.now(timezone.utc) - board.refreshed_at < REFRESH_COOLDOWN:
                await interaction.followup.send(tr("mu_transfers.reply.just_refreshed"), ephemeral=True)
                return
            # a copy, so a failed board write leaves the state as the board shows it
            state = mt.decode_state(mt.board_url(board.state), board.host_id)
            result = await self._refresh_state(board, state) if state is not None else None
            if result is None:
                await interaction.followup.send(tr("mu_transfers.reply.api_error"), ephemeral=True)
                return
            previous = board.state
            board.state = state
            if not await self._write(interaction.guild, board):
                board.state = previous
                await interaction.followup.send(tr("mu_transfers.reply.write_failed"), ephemeral=True)
                return
            board.refreshed_at = datetime.now(timezone.utc)
        text = tr("mu_transfers.reply.refreshed")
        for key, player_ids in zip(("refreshed_done", "refreshed_crossed", "refreshed_dropped"), result):
            if player_ids:
                names = ", ".join(discord.utils.escape_markdown(self._player_names.get(player_id, player_id))
                                  for player_id in player_ids)
                text += "\n" + tr(f"mu_transfers.reply.{key}", players=names)
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    """Load the cog."""
    await bot.add_cog(MuTransfersJob(bot))

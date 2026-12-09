"""contract_requests: MU commanders queue mercenary contract requests for Romania's battles; the government decides.

The board is one embed in ``channels.contract_requests`` (a thread only MU commanders see). It explains how
the process works and lists every active battle Romania fights itself (as attacker or defender), with the
battle's rate cap and its queue of requests, first come first served, each with the player who asked. The
thread is also used for talk, so once an hour the board is posted again at the bottom (edited in place when
nothing was written after it). Between those reposts it is edited whenever a request changes.

Buttons on the board (``DynamicItem`` items, so they keep working after a restart):

- **Request a contract** (``roles.commander`` only): a form with the battle (a menu when there are several),
  the damage the unit offers ("2M", "500k", at most gameConfig ``mercenaryContract.auction.maxDamagePerContract``)
  and the price per 1M damage (filled with the rate cap when there is one, and never above it). After the
  form, a private confirm step shows the price per 1k, the total budget and whether the unit's reputation is
  enough for a professionals-only auction. The unit is the member's WarEra unit (``user.mu``): the member must
  be registered with the bot (the ``users`` table, only read), the unit must be in ``military_units`` and the
  member must own it or command it in the game. A unit with an open request (waiting, offered, approved) or
  with a won Romanian auction that still binds it can't ask again.
- **Cancel contract** (``roles.commander`` only): asks the government to cancel the unit's request or contract
  (a won Romanian auction without a request gets a record made from it). The government must confirm.
- **Set rate cap** (government only): the highest price per 1M damage for one battle or for all battles.

Each request and each cancellation is posted in ``channels.government_mod_cabinet``, tagging the
``roles.government`` roles and ``roles.cabinets.mod`` (President, Vice President, MoD, MoD cabinet), who may
also press its buttons: Approve, Change price (the damage can't change) and Refuse; Confirm cancel and Keep
contract. The requester gets a DM with each decision; a changed price comes with Accept and Decline buttons
(the same answer is offered on the board, under Request a contract, when the DM can't be delivered).
Approving doesn't create anything in the game: the government opens an auction for the unit by hand.

Every run (``task_intervals.contract_requests``) reads Romania's active battles and the won auctions in them,
links approved requests to the auction their unit won, and closes the requests of battles that ended (only
after ``battle.getById`` confirms it; waiting and offered requesters get a DM).

State lives in memory; nothing is written to the database. Each government message carries its request in
its title link and the board carries the rate caps in its own (see `utils.contract_requests`), so the first
run after a restart reads them back from the two channels' history, adopts the latest board and deletes
older ones. Until then the buttons answer "not ready". Limits of that: only the last GOV_HISTORY_LIMIT
government messages are read, and a message edit that failed (logged) leaves the link one step behind, so a
restart restores that older state (a request of an ended battle is still closed at the next run).
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from cogs.tasks.military_unit_contract_monitor import contract_still_on
from cogs.tasks.war_priority import COUNTRY_NAME
from config import config, task_interval
from utils import contract_requests as cr
from utils import db
from utils.api import warera
from utils.common import is_commander
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

REPOST_INTERVAL = timedelta(hours=1)
# a tick that lands a little early still counts as a full hour
CHECK_SLACK = timedelta(minutes=1)
COUNTRIES_TTL = timedelta(hours=1)
# messages read after a restart: the board thread (boards among the talk) and the government channel
# (request and cancellation messages, war priority alerts and talk)
BOARD_HISTORY_LIMIT = 300
GOV_HISTORY_LIMIT = 1500
# how long the private confirm steps and the forms stay usable
CONFIRM_TIMEOUT = 600
# Discord limits for modal titles, labels and select menus
MODAL_TITLE_LIMIT = 45
LABEL_LIMIT = 45
DESCRIPTION_LIMIT = 100
MAX_OPTIONS = 25

BOARD_ACTIONS = ("request", "cancel", "cap")


def government_role_ids() -> list[int]:
    """The roles that decide on requests: ``roles.government`` and ``roles.cabinets.mod``, deduplicated."""
    roles_config = config.get("roles", {})
    government = roles_config.get("government") or []
    if isinstance(government, int):
        government = [government]
    role_ids = [*government, (roles_config.get("cabinets") or {}).get("mod")]
    return [int(role_id) for role_id in dict.fromkeys(role_ids) if role_id]


def is_decider(member) -> bool:
    """Whether the member holds a government or MoD cabinet role; always False in DMs."""
    allowed = set(government_role_ids())
    return any(role.id in allowed for role in getattr(member, "roles", []))


def configured_unit_ids() -> set[str]:
    """The ids of the units in ``military_units``, the only units that may request contracts."""
    return {str(unit["id"]) for unit in config.get("military_units", []) if unit.get("id")}


async def _route(interaction: discord.Interaction, handler: str, *args):
    """Pass a press to the job's ``handler`` method; answer "not ready" when the job isn't loaded."""
    job = interaction.client.get_cog(ContractRequestsJob.__cog_name__)
    if job is None:
        tr = await get_translator(interaction.guild)
        await interaction.response.send_message(tr("contract_requests.reply.not_ready"), ephemeral=True)
        return
    await getattr(job, handler)(interaction, *args)


class BoardButton(discord.ui.DynamicItem[discord.ui.Button], template=r"contract_req:(?P<action>request|cancel|cap)"):
    """A board button: Request a contract, Cancel contract or Set rate cap."""

    STYLES = {
        "request": ("📝", discord.ButtonStyle.success),
        "cancel": ("🛑", discord.ButtonStyle.danger),
        "cap": ("📏", discord.ButtonStyle.secondary),
    }

    def __init__(self, action: str, label: str | None = None):
        """Build the button for ``action`` (one of BOARD_ACTIONS) with its translated ``label``."""
        emoji, style = self.STYLES[action]
        super().__init__(discord.ui.Button(custom_id=f"contract_req:{action}", label=label, emoji=emoji, style=style))
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        """Rebuild the button from a pressed component's custom id (works for boards posted before a restart)."""
        return cls(match["action"])

    async def callback(self, interaction: discord.Interaction):
        """Hand the press to the job."""
        await _route(interaction, "handle_board", self.action)


class RecordButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"contract_req:(?P<action>approve|adjust|refuse|cancel_ok|cancel_no|accept|decline):(?P<request_id>[a-f\d]{12})",
):
    """A button of one request: the government's decisions and the requester's answer to a new price."""

    STYLES = {
        "approve": ("✅", discord.ButtonStyle.success),
        "adjust": ("✏️", discord.ButtonStyle.primary),
        "refuse": ("❌", discord.ButtonStyle.danger),
        "cancel_ok": ("🛑", discord.ButtonStyle.danger),
        "cancel_no": ("↩️", discord.ButtonStyle.secondary),
        "accept": ("✅", discord.ButtonStyle.success),
        "decline": ("❌", discord.ButtonStyle.danger),
    }

    def __init__(self, action: str, request_id: str, label: str | None = None):
        """Build the ``action`` button (a key of STYLES) of request ``request_id``."""
        emoji, style = self.STYLES[action]
        super().__init__(discord.ui.Button(
            custom_id=f"contract_req:{action}:{request_id}", label=label, emoji=emoji, style=style,
        ))
        self.action = action
        self.request_id = request_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        """Rebuild the button from a pressed component's custom id (the request id is in it)."""
        return cls(match["action"], match["request_id"])

    async def callback(self, interaction: discord.Interaction):
        """Hand the press to the job."""
        await _route(interaction, "handle_record", self.action, self.request_id)


def board_view(tr: Translator) -> discord.ui.View:
    """The board's buttons; presses are routed by custom id, so the view needs no timeout."""
    view = discord.ui.View(timeout=None)
    for action in BOARD_ACTIONS:
        view.add_item(BoardButton(action, label=tr(f"contract_requests.button.{action}")))
    return view


def record_view(tr: Translator, request_id: str, actions: tuple[str, ...]) -> discord.ui.View | None:
    """A request's buttons for ``actions``; None (no buttons) when there are none."""
    if not actions:
        return None
    view = discord.ui.View(timeout=None)
    for action in actions:
        view.add_item(RecordButton(action, request_id, label=tr(f"contract_requests.button.{action}")))
    return view


def gov_actions(record: dict) -> tuple[str, ...]:
    """The buttons the government's request message offers for the record's status."""
    if record["status"] == cr.STATUS_PENDING:
        return ("approve", "adjust", "refuse")
    if record["status"] == cr.STATUS_OFFERED:
        return ("adjust", "refuse")
    return ()


class RequestModal(discord.ui.Modal):
    """The request form: the battle (a menu when there are several), the damage and the price per 1M."""

    def __init__(self, job: "ContractRequestsJob", tr: Translator, battle_ids: list[str], caps: dict,
                 limits: dict):
        """Build the form.

        Args:
            job: The job that handles the answer.
            tr: Translator of the server language.
            battle_ids: Romania's active battles, in board order (at most MAX_OPTIONS are offered).
            caps: The rate caps (see `utils.contract_requests.cap_for`).
            limits: `utils.contract_requests.contract_limits`.
        """
        super().__init__(title=tr("contract_requests.modal.title")[:MODAL_TITLE_LIMIT], timeout=CONFIRM_TIMEOUT)
        self.job = job
        self.battle_ids = battle_ids[:MAX_OPTIONS]
        self.battle_select: discord.ui.Select | None = None
        if len(self.battle_ids) > 1:
            self.battle_select = discord.ui.Select(
                options=[
                    discord.SelectOption(label=job.label(battle_id, flags=False)[:100], value=battle_id)
                    for battle_id in self.battle_ids
                ],
                min_values=1, max_values=1,
            )
            self.add_item(discord.ui.Label(text=tr("contract_requests.modal.battle")[:LABEL_LIMIT],
                                           component=self.battle_select))
        else:
            self.add_item(discord.ui.TextDisplay(f"**{job.label(self.battle_ids[0])}**"))
        self.damage = discord.ui.TextInput(placeholder=tr("contract_requests.modal.damage_hint"), max_length=20)
        self.add_item(discord.ui.Label(
            text=tr("contract_requests.modal.damage")[:LABEL_LIMIT],
            description=tr("contract_requests.modal.damage_desc",
                           max=cr.format_damage(limits["max_damage"]))[:DESCRIPTION_LIMIT],
            component=self.damage,
        ))
        # one battle: its own cap; several: the cap they all share, if any
        battle_caps = {cr.cap_for(caps, battle_id) for battle_id in self.battle_ids}
        cap = next(iter(battle_caps)) if len(battle_caps) == 1 else None
        if cap is not None:
            description = tr("contract_requests.modal.price_cap", cap=cr.format_number(cap))
        elif len(battle_caps) > 1:
            description = tr("contract_requests.modal.price_caps")
        else:
            description = tr("contract_requests.modal.price_no_cap",
                             step=cr.format_number(limits["step_per_k"] * 1000))
        self.price = discord.ui.TextInput(
            placeholder=tr("contract_requests.modal.price_hint"), max_length=12,
            default=cr.format_number(cap) if cap is not None else None,
        )
        self.add_item(discord.ui.Label(
            text=tr("contract_requests.modal.price")[:LABEL_LIMIT], description=description[:DESCRIPTION_LIMIT],
            component=self.price,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        """Hand the answers to the job, which checks them and shows the confirm step."""
        battle_id = self.battle_select.values[0] if self.battle_select else self.battle_ids[0]
        await self.job.handle_request_form(interaction, battle_id, self.damage.value, self.price.value)


class PriceModal(discord.ui.Modal):
    """A one-price form: the government's new price for a request."""

    def __init__(self, job: "ContractRequestsJob", tr: Translator, request_id: str, current: float):
        """Build the form for request ``request_id``, filled with its ``current`` price per 1M."""
        super().__init__(title=tr("contract_requests.modal.adjust_title")[:MODAL_TITLE_LIMIT], timeout=CONFIRM_TIMEOUT)
        self.job = job
        self.request_id = request_id
        self.price = discord.ui.TextInput(default=cr.format_number(current), max_length=12)
        self.add_item(discord.ui.Label(text=tr("contract_requests.modal.adjust_price")[:LABEL_LIMIT],
                                       description=tr("contract_requests.modal.adjust_desc")[:DESCRIPTION_LIMIT],
                                       component=self.price))

    async def on_submit(self, interaction: discord.Interaction):
        """Hand the new price to the job."""
        await self.job.handle_adjust_form(interaction, self.request_id, self.price.value)


class CapModal(discord.ui.Modal):
    """The rate cap form: which battle (or all battles) and the highest price per 1M; empty removes the cap."""

    def __init__(self, job: "ContractRequestsJob", tr: Translator, battle_ids: list[str]):
        """Build the form; the menu offers "all battles" first, then up to MAX_OPTIONS - 1 battles."""
        super().__init__(title=tr("contract_requests.modal.cap_title")[:MODAL_TITLE_LIMIT], timeout=CONFIRM_TIMEOUT)
        self.job = job
        options = [discord.SelectOption(label=tr("contract_requests.modal.cap_all")[:100], value=cr.ALL_BATTLES,
                                        default=True)]
        options += [
            discord.SelectOption(label=job.label(battle_id, flags=False)[:100], value=battle_id)
            for battle_id in battle_ids[:MAX_OPTIONS - 1]
        ]
        self.battle_select = discord.ui.Select(options=options, min_values=1, max_values=1)
        self.add_item(discord.ui.Label(text=tr("contract_requests.modal.battle")[:LABEL_LIMIT],
                                       component=self.battle_select))
        self.price = discord.ui.TextInput(required=False, max_length=12,
                                          placeholder=tr("contract_requests.modal.price_hint"))
        self.add_item(discord.ui.Label(text=tr("contract_requests.modal.cap_price")[:LABEL_LIMIT],
                                       description=tr("contract_requests.modal.cap_desc")[:DESCRIPTION_LIMIT],
                                       component=self.price))

    async def on_submit(self, interaction: discord.Interaction):
        """Hand the cap to the job."""
        await self.job.handle_cap_form(interaction, self.battle_select.values[0], self.price.value)


class ConfirmView(discord.ui.View):
    """A private two-button step (confirm or drop) that only the member who opened it can press."""

    def __init__(self, owner_id: int, confirm_label: str, drop_label: str, on_confirm, on_drop):
        """Build the step.

        Args:
            owner_id: Discord id of the member who may press it.
            confirm_label: Label of the confirm button.
            drop_label: Label of the button that drops the step.
            on_confirm: ``async (interaction) -> None`` run on confirm, after the press was acknowledged.
            on_drop: ``async (interaction) -> None`` run on drop, after the press was acknowledged.
        """
        super().__init__(timeout=CONFIRM_TIMEOUT)
        self.owner_id = owner_id
        self._on_confirm = on_confirm
        self._on_drop = on_drop
        confirm = discord.ui.Button(label=confirm_label, style=discord.ButtonStyle.success, emoji="✅")
        drop = discord.ui.Button(label=drop_label, style=discord.ButtonStyle.secondary)
        confirm.callback = self._confirm
        drop.callback = self._drop
        self.add_item(confirm)
        self.add_item(drop)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Only the member who opened the step may press it (it is private, so this is a safeguard)."""
        return interaction.user.id == self.owner_id

    async def _confirm(self, interaction: discord.Interaction):
        """Acknowledge the press, stop the step and run the confirm action once."""
        self.stop()
        await interaction.response.defer()
        await self._on_confirm(interaction)

    async def _drop(self, interaction: discord.Interaction):
        """Acknowledge the press, stop the step and run the drop action."""
        self.stop()
        await interaction.response.defer()
        await self._on_drop(interaction)


class ContractRequestsJob(commands.Cog):
    """The contract request board, its buttons and the government's decisions (see the module docstring)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # request id -> open record (see utils.contract_requests); read back from the messages after a restart
        self._records: dict[str, dict] = {}
        # rate caps: battle id or "all" -> price per 1M (also written in the board's link)
        self._caps: dict[str, float] = {}
        # the current board and when it was posted; older boards still to delete
        self._board_id: int | None = None
        self._board_posted_at: datetime | None = None
        self._stale_boards: set[int] = set()
        self._board_signature: str | None = None
        # whether the channels' history was read back after the start
        self._recovered = False
        self._country_id: str | None = None
        self._country_names: dict[str, str] = {}
        self._countries_at: datetime | None = None
        self._region_names: dict[str, str] = {}
        # Romania's active battles from the last successful read, oldest first; None before the first one
        self._battles: dict[str, dict] | None = None
        # unit id -> the won Romanian auction that still binds it (from the last read)
        self._contracts: dict[str, dict] = {}
        self._limits: dict = cr.contract_limits(None)
        self._warned: set[str] = set()
        # guards the records and caps: every change re-reads the record and checks its status inside it
        self._lock = asyncio.Lock()
        # serialises board posts, so a repost and an edit never race
        self._board_lock = asyncio.Lock()
        self.contract_requests.start()

    async def cog_load(self):
        """Register the persistent buttons, so presses on messages sent before a restart reach the job."""
        if self.bot is not None:
            self.bot.add_dynamic_items(BoardButton, RecordButton)

    async def cog_unload(self):
        """Stop the loop and unregister the buttons."""
        self.contract_requests.cancel()
        if self.bot is not None:
            self.bot.remove_dynamic_items(BoardButton, RecordButton)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    @property
    def ready(self) -> bool:
        """Whether the state was read back after the start and Romania's battles were read once."""
        return self._recovered and self._battles is not None

    def label(self, battle_id: str, flags: bool = True) -> str:
        """A battle's name (see `utils.contract_requests.battle_label`); the id when the battle isn't known.

        Select menus pass ``flags=False``: they show the flag shortcodes as text.
        """
        battle = (self._battles or {}).get(str(battle_id))
        if battle is None:
            return str(battle_id)
        return cr.battle_label(battle, self._country_names, self._region_names, "?", flags=flags)

    def _warn_once(self, key: str, message: str, *args):
        """Log a configuration warning once per key."""
        if key not in self._warned:
            logger.warning(message, *args)
            self._warned.add(key)

    def _channel(self, guild: discord.Guild | None, key: str):
        """The configured ``channels.<key>`` channel or thread, or None (logged once)."""
        channel_id = (config.get("channels") or {}).get(key)
        channel = guild.get_channel_or_thread(int(channel_id)) if guild is not None and channel_id else None
        if channel is None:
            self._warn_once(key, "contract_requests: channels.%s (%s) not found in the guild", key, channel_id)
        return channel

    def _guild(self) -> discord.Guild | None:
        """The configured guild, or None while it isn't cached."""
        return self.bot.get_guild(config["guild"])

    def _decider_roles(self, guild: discord.Guild) -> list[discord.Role]:
        """The government roles to tag; ids missing from the guild are skipped."""
        roles = (guild.get_role(role_id) for role_id in government_role_ids())
        return [role for role in roles if role is not None]

    def _is_own(self, message: discord.Message) -> bool:
        """Whether ``message`` was sent by the bot and has an embed."""
        return message.author.id == self.bot.user.id and bool(message.embeds)

    async def _recover(self, guild: discord.Guild) -> bool:
        """After a start, read the open requests, the rate caps and the latest board back from the channels.

        Returns:
            False when a channel isn't found or a history can't be read; the run is then skipped and the read
            retried next run, so no second board is posted and no request is lost. The job does nothing until
            both ``channels.contract_requests`` and ``channels.government_mod_cabinet`` resolve.
        """
        board_channel = self._channel(guild, "contract_requests")
        gov_channel = self._channel(guild, "government_mod_cabinet")
        if board_channel is None or gov_channel is None:
            return False
        try:
            boards = [
                message async for message in board_channel.history(limit=BOARD_HISTORY_LIMIT)
                if self._is_own(message) and cr.decode_board(message.embeds[0].url) is not None
            ]
            entries = [
                (message.id, message.embeds[0].url) async for message in gov_channel.history(limit=GOV_HISTORY_LIMIT)
                if self._is_own(message)
            ]
        except discord.HTTPException:
            logger.warning("contract_requests: could not read the channels' history; retrying next run", exc_info=True)
            return False
        async with self._lock:
            # history is newest first; the latest board holds the current caps
            if boards:
                self._caps = cr.decode_board(boards[0].embeds[0].url) or {}
                self._board_id = boards[0].id
                self._board_posted_at = boards[0].created_at
                self._stale_boards.update(message.id for message in boards[1:])
            self._records = cr.records_from_messages(entries)
            self._recovered = True
        if self._records:
            logger.info("contract_requests: %d open requests read back from the government channel", len(self._records))
        return True

    def _keep(self, record: dict):
        """Keep a record in memory (an open request)."""
        self._records[record["id"]] = record

    def _drop(self, record: dict):
        """Forget a record (a settled request)."""
        self._records.pop(record["id"], None)

    async def _load_countries(self, now: datetime) -> bool:
        """Refresh the country names and Romania's id hourly; False while Romania's id is unknown."""
        if self._country_id and self._countries_at and now - self._countries_at < COUNTRIES_TTL:
            return True
        countries = await warera.countries.get_all()
        romania = next((country for country in countries or [] if country.get("name") == COUNTRY_NAME), None)
        if romania is None:
            return self._country_id is not None
        self._country_names = {str(country["_id"]): country.get("name") for country in countries if country.get("_id")}
        self._country_id = str(romania["_id"])
        self._countries_at = now
        return True

    async def _load_region_names(self, battles: list[dict]):
        """Add the names of the battles' regions that aren't known yet (one batched request)."""
        missing = {
            str((battle.get("defender") or {}).get("region") or "") for battle in battles
        } - set(self._region_names) - {""}
        if not missing:
            return
        regions = await warera.regions.get_many(list(missing))
        for region_id, region in (regions or {}).items():
            if region.get("name"):
                self._region_names[str(region_id)] = region["name"]

    async def _refresh_limits(self) -> dict:
        """The game's contract limits (gameConfig is cached by the API client), kept for the board."""
        self._limits = cr.contract_limits(await warera.game.get_config())
        return self._limits

    async def _dm(self, user_id: int, embed: discord.Embed, view: discord.ui.View | None = None) -> bool:
        """Send a DM; False when the member can't be reached (DMs closed, left Discord)."""
        kwargs = {"view": view} if view is not None else {}
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            await user.send(embed=embed, **kwargs)
        except discord.HTTPException:
            logger.info("contract_requests: could not DM %s", user_id)
            return False
        return True

    async def _edit_gov_message(self, message_id: int | None, embed: discord.Embed, view: discord.ui.View | None):
        """Edit one of the government's messages (``view`` None removes its buttons); failures are logged."""
        channel = self._channel(self._guild(), "government_mod_cabinet")
        if channel is None or not message_id:
            return
        try:
            await channel.get_partial_message(int(message_id)).edit(embed=embed, view=view)
        except discord.HTTPException:
            logger.warning("contract_requests: could not edit government message %s", message_id)

    async def _post_gov(self, embed: discord.Embed, view: discord.ui.View | None, ping: bool = True,
                        reply_to: int | None = None) -> discord.Message | None:
        """Post in the government channel, tagging the government roles when ``ping``; None when it fails."""
        guild = self._guild()
        channel = self._channel(guild, "government_mod_cabinet")
        if channel is None:
            return None
        roles = self._decider_roles(guild) if ping else []
        reference = (discord.MessageReference(message_id=int(reply_to), channel_id=channel.id, fail_if_not_exists=False)
                     if reply_to else None)
        kwargs = {"view": view} if view is not None else {}
        try:
            return await channel.send(
                content=" ".join(role.mention for role in roles) or None,
                embed=embed,
                reference=reference,
                allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=roles, replied_user=False),
                **kwargs,
            )
        except discord.HTTPException:
            logger.warning("contract_requests: could not post in the government channel", exc_info=True)
            return None

    def _embed(self, tr: Translator, record: dict, title_key: str, status_line: str | None = None,
               note: str | None = None, color: discord.Color | None = None, url: str | None = None) -> discord.Embed:
        """`utils.contract_requests.build_request_embed` with a translated title."""
        return cr.build_request_embed(tr, record, self._limits, tr(title_key), status_line=status_line, note=note,
                                      color=color, url=url)

    def _gov_status(self, tr: Translator, record: dict) -> str:
        """The status line of the government's request message for an open record."""
        by = f"<@{record['decided_by']}>" if record.get("decided_by") else "?"
        line = tr(f"contract_requests.status.{record['status']}", by=by)
        if record.get("cancel_requested"):
            line += "\n" + tr("contract_requests.status.cancel_asked",
                              member=f"<@{record.get('cancel_by') or record['requester_id']}>")
        return line

    def _gov_request_embed(self, tr: Translator, record: dict, status_line: str | None = None,
                           color: discord.Color | None = None, closed: bool = False) -> discord.Embed:
        """The government's request message; its link carries the record (closed: not read back)."""
        return self._embed(tr, record, "contract_requests.title.gov_request",
                           status_line=status_line or self._gov_status(tr, record), color=color,
                           url=cr.state_url(record, cr.KIND_REQUEST, closed=closed))

    def _gov_cancel_embed(self, tr: Translator, record: dict, status_line: str, note: str | None = None,
                          color: discord.Color | None = None, closed: bool = False) -> discord.Embed:
        """A cancellation message; its link carries the record (closed: not read back)."""
        return self._embed(tr, record, "contract_requests.title.gov_cancel", status_line=status_line, note=note,
                           color=color or cr.COLOR_REFUSED, url=cr.state_url(record, cr.KIND_CANCEL, closed=closed))

    async def _refresh_gov_request(self, tr: Translator, record: dict, status_line: str | None = None,
                                   color: discord.Color | None = None, closed: bool = False):
        """Redraw the government's request message: the record's state and the buttons it still needs."""
        view = None if closed else record_view(tr, record["id"], gov_actions(record))
        await self._edit_gov_message(record.get("gov_message_id"),
                                     self._gov_request_embed(tr, record, status_line, color, closed), view)

    # ------------------------------------------------------------------
    # the loop
    # ------------------------------------------------------------------

    @tasks.loop(**task_interval("contract_requests"))
    async def contract_requests(self):
        """Refresh battles and contracts, close requests of ended battles and keep the board current.

        Errors are logged, not raised, so one bad run never stops the loop; a forced /run_job raises them.
        """
        forced = asyncio.current_task() is not self.contract_requests.get_task()
        try:
            await self._run(forced)
        except Exception:
            if forced:
                raise
            logger.exception("contract_requests: run failed")

    @contract_requests.before_loop
    async def before_contract_requests(self):
        """Wait until the bot is ready, so the guild and channels are cached."""
        await self.bot.wait_until_ready()

    async def _run(self, forced: bool = False):
        """One run: read the state back once, read battles and won auctions, close ended ones, update the board.

        Args:
            forced: Run from /run_job: post the board again now, even within the hour.
        """
        guild = self._guild()
        if guild is None:
            return
        if not self._recovered and not await self._recover(guild):
            return
        now = datetime.now(timezone.utc)
        await self._refresh_limits()
        if await self._load_countries(now):
            battles = await warera.battles.get_active_for_country(self._country_id)
            if battles is None:
                logger.warning("contract_requests: Romania's battles could not be read; the board is kept")
            else:
                battles = [battle for battle in battles if cr.romania_side(battle, self._country_id)]
                battles.sort(key=lambda battle: (battle.get("createdAt") or "", str(battle.get("_id"))))
                await self._load_region_names(battles)
                battle_ids = [str(battle["_id"]) for battle in battles]
                won = await warera.contracts.get_won_by_battles(battle_ids) if battle_ids else {}
                await self._apply_battles(battles, won)
                await self._close_ended(guild)
        await self._update_board(guild, forced=forced)

    async def _apply_battles(self, battles: list[dict], won: dict[str, list[dict]]):
        """Store the battles and the Romanian contracts that still bind units; link approved requests to them."""
        battles_by_id = {str(battle["_id"]): battle for battle in battles}
        contracts: dict[str, dict] = {}
        for battle_id, auctions in won.items():
            battle = battles_by_id.get(str(battle_id))
            # newest first, so the first auction of a unit is its latest
            for auction in auctions:
                winner = str(auction.get("currentWinner") or "")
                if (battle is not None and winner and str(auction.get("country") or "") == self._country_id
                        and contract_still_on(auction, battle)):
                    contracts.setdefault(winner, auction)
        # a battle whose won list couldn't be read keeps the contracts seen before
        for mu_id, auction in self._contracts.items():
            battle_id = str(auction.get("battle") or "")
            if battle_id in battles_by_id and battle_id not in won:
                contracts.setdefault(mu_id, auction)
        async with self._lock:
            self._battles = battles_by_id
            self._contracts = contracts
            # caps of ended battles go, so the board's link (which carries them) stays short; an empty list
            # may be an API hiccup, so it keeps them
            if battles_by_id:
                self._caps = {
                    target: cap for target, cap in self._caps.items()
                    if target == cr.ALL_BATTLES or target in battles_by_id
                }
            for record in self._records.values():
                auction = contracts.get(record.get("mu_id"))
                if auction and str(auction.get("battle") or "") == record.get("battle_id"):
                    record["auction_id"] = str(auction.get("_id") or "") or None

    async def _close_ended(self, guild: discord.Guild):
        """Close the requests of battles no longer listed, once ``battle.getById`` confirms the battle ended."""
        listed = set(self._battles or {})
        ended_ids = {record["battle_id"] for record in self._records.values()} - listed
        for battle_id in ended_ids:
            battle = await warera.battles.get(battle_id)
            if battle is None or battle.get("isActive") is not False:
                # unreadable, or still running (a listing hiccup): checked again next run
                continue
            tr = await get_translator(guild)
            async with self._lock:
                records = [record for record in self._records.values() if record["battle_id"] == battle_id]
                for record in records:
                    # tells a post still on its way why its record went (not written in the link)
                    record["_battle_ended"] = True
                    self._drop(record)
            closed_line = tr("contract_requests.status.closed")
            for record in records:
                await self._refresh_gov_request(tr, record, status_line=closed_line, color=cr.COLOR_CLOSED, closed=True)
                if record.get("cancel_message_id"):
                    await self._edit_gov_message(
                        record["cancel_message_id"],
                        self._gov_cancel_embed(tr, record, closed_line, color=cr.COLOR_CLOSED, closed=True),
                        None,
                    )
                if record["status"] in (cr.STATUS_PENDING, cr.STATUS_OFFERED):
                    await self._dm(record["requester_id"], self._embed(
                        tr, record, "contract_requests.title.dm_closed", note=tr("contract_requests.note.dm_closed"),
                        color=cr.COLOR_CLOSED,
                    ))

    # ------------------------------------------------------------------
    # the board
    # ------------------------------------------------------------------

    async def _update_board(self, guild: discord.Guild | None = None, forced: bool = False) -> bool:
        """Keep the board current: post it again hourly (or when forced), else edit it when its content changed.

        An hourly repost edits the board when no message follows it; otherwise it sends a new board, keeps
        its id, then deletes the old ones. Nothing is posted before Romania's battles were read once.

        Returns:
            True when the board shows the current state (the rate caps are then kept in its link), False
            when it could not be posted or edited.
        """
        guild = guild or self._guild()
        channel = self._channel(guild, "contract_requests")
        if channel is None or not self.ready:
            return False
        async with self._board_lock:
            tr = await get_translator(guild)
            now = datetime.now(timezone.utc)
            embed = cr.build_board_embed(tr, list(self._battles.values()), {bid: self.label(bid) for bid in self._battles},
                                         list(self._records.values()), self._caps, self._contracts, self._limits, now)
            signature = cr.board_signature(embed)
            board_id = self._board_id
            due = (forced or board_id is None or self._board_posted_at is None
                   or now - self._board_posted_at >= REPOST_INTERVAL - CHECK_SLACK)
            if not due:
                if signature == self._board_signature:
                    return True
                if await self._edit_board(channel, board_id, embed, tr):
                    self._board_signature = signature
                    return True
                # the edit failed (the board was deleted): post it again below
            elif board_id is not None and await self._is_last(channel, board_id) \
                    and await self._edit_board(channel, board_id, embed, tr):
                self._board_signature = signature
                self._board_posted_at = now
                await self._delete_stale(channel)
                return True
            try:
                message = await channel.send(embed=embed, view=board_view(tr))
            except discord.HTTPException:
                logger.warning("contract_requests: could not post the board", exc_info=True)
                return False
            # the new board is kept before the old one is deleted, so a failure never leaves none
            self._board_id, self._board_posted_at, self._board_signature = message.id, now, signature
            if board_id is not None and board_id != message.id:
                self._stale_boards.add(board_id)
            await self._delete_stale(channel)
            return True

    async def _delete_stale(self, channel):
        """Delete the old boards; one that fails (other than already gone) is retried on the next run."""
        for message_id in list(self._stale_boards):
            self._stale_boards.discard(message_id)
            try:
                await channel.get_partial_message(int(message_id)).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                logger.warning("contract_requests: could not delete the old board %s; retrying next run", message_id)
                self._stale_boards.add(message_id)

    @staticmethod
    async def _is_last(channel, message_id: int) -> bool:
        """Whether no message was sent in the channel after ``message_id`` (False when that can't be read)."""
        try:
            later = [message async for message in channel.history(limit=1, after=discord.Object(int(message_id)))]
        except discord.HTTPException:
            return False
        return not later

    @staticmethod
    async def _edit_board(channel, message_id: int | None, embed: discord.Embed, tr: Translator) -> bool:
        """Edit the board in place; False when there is none or the edit failed."""
        if message_id is None:
            return False
        try:
            await channel.get_partial_message(int(message_id)).edit(embed=embed, view=board_view(tr))
        except discord.HTTPException:
            return False
        return True

    # ------------------------------------------------------------------
    # board buttons
    # ------------------------------------------------------------------

    async def handle_board(self, interaction: discord.Interaction, action: str):
        """A board button was pressed: open the request or cap form, or start a cancellation.

        Forms must be the first answer (within 3 seconds), so only in-memory checks run before them; the
        WarEra checks run when the form is sent.
        """
        tr = await get_translator(interaction.guild)
        if action == "cap":
            if not is_decider(interaction.user):
                await interaction.response.send_message(tr("contract_requests.reply.not_government"), ephemeral=True)
            elif not self.ready:
                await interaction.response.send_message(tr("contract_requests.reply.not_ready"), ephemeral=True)
            else:
                await interaction.response.send_modal(CapModal(self, tr, list(self._battles)))
            return
        if not is_commander(interaction.user):
            await interaction.response.send_message(tr("contract_requests.reply.not_commander"), ephemeral=True)
            return
        if not self.ready:
            await interaction.response.send_message(tr("contract_requests.reply.not_ready"), ephemeral=True)
            return
        if action == "cancel":
            await self._start_cancel(interaction, tr)
            return
        offered = cr.offered_record_for_member(self._records.values(), interaction.user.id)
        if offered is not None:
            # the answer to a new price, for a member whose DM didn't arrive
            await interaction.response.send_message(
                content=tr("contract_requests.reply.offer_pending"),
                embed=self._embed(tr, offered, "contract_requests.title.dm_offer"),
                view=record_view(tr, offered["id"], ("accept", "decline")),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if not self._battles:
            await interaction.response.send_message(tr("contract_requests.reply.no_battles"), ephemeral=True)
            return
        await interaction.response.send_modal(RequestModal(self, tr, list(self._battles), self._caps, self._limits))

    async def _requester_unit(self, interaction: discord.Interaction, tr: Translator) -> tuple[dict, dict] | None:
        """The member's WarEra player and unit, after checking they may act for it; None after an answer was sent.

        The member must be registered with the bot (the ``users`` table is only read), in a unit listed in
        ``military_units`` and its owner or one of its commanders in the game. The interaction must already
        be deferred.

        Returns:
            ``(user, mu)``: the ``user.getUserLite`` and ``mu.getById`` payloads.
        """
        async def fail(key: str, **kwargs):
            await interaction.followup.send(tr(f"contract_requests.reply.{key}", **kwargs), ephemeral=True)

        api_id = await asyncio.to_thread(db.find_api_id_by_discord_id, interaction.user.id)
        if not api_id:
            await fail("not_registered")
            return None
        user = await warera.users.get(api_id)
        if user is None:
            await fail("api_error")
            return None
        mu_id = str(user.get("mu") or "")
        if not mu_id:
            await fail("no_unit")
            return None
        mu = await warera.mus.get(mu_id)
        if mu is None:
            await fail("api_error")
            return None
        name = discord.utils.escape_markdown(str(mu.get("name") or mu_id))
        if mu_id not in configured_unit_ids():
            await fail("unit_not_configured", unit=name)
            return None
        if not cr.is_unit_commander(mu, api_id):
            await fail("not_unit_commander", unit=name)
            return None
        return {**user, "_id": str(user.get("_id") or api_id)}, mu

    def _unit_busy(self, tr: Translator, mu_id: str, name: str) -> str | None:
        """Why the unit can't ask for a contract (an open request or a won Romanian auction), or None."""
        record = cr.open_record_for_mu(self._records.values(), mu_id)
        if record is not None:
            status = tr(f"contract_requests.board.status_{record['status']}",
                        price=cr.format_number(cr.effective_price(record)))
            return tr("contract_requests.reply.unit_busy", unit=name, status=status,
                      battle=record.get("battle_label") or record["battle_id"])
        if mu_id in self._contracts:
            return tr("contract_requests.reply.unit_contracted", unit=name)
        return None

    def _new_record(self, user: dict, mu: dict, member_id: int, battle_id: str, damage: int, price: float,
                    **extra) -> dict:
        """A record for the unit ``mu``, asked by the member (``user`` is their WarEra player)."""
        reputation = cr.mu_reputation(mu)
        record = {
            "id": cr.new_request_id(),
            "battle_id": battle_id,
            "battle_label": self.label(battle_id),
            "mu_id": str(mu["_id"]),
            "mu_name": str(mu.get("name") or mu["_id"]),
            "requester_id": member_id,
            "requester_api_id": str(user["_id"]),
            "requester_name": str(user.get("username") or user["_id"]),
            "damage": damage,
            "price": price,
            "final_price": None,
            "reputation": reputation,
            "pro": reputation is not None and reputation >= self._limits["pro_threshold"],
            "status": cr.STATUS_PENDING,
            "cancel_requested": False,
            "cancel_by": None,
            "source": cr.SOURCE_REQUEST,
            "auction_id": None,
            "created_at": cr.utc_now_iso(),
            "decided_by": None,
            "gov_message_id": None,
            "cancel_message_id": None,
        }
        record.update(extra)
        return record

    async def handle_request_form(self, interaction: discord.Interaction, battle_id: str, damage_text: str,
                                  price_text: str):
        """The request form was sent: check the member, the unit and the numbers, then show the confirm step."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        tr = await get_translator(interaction.guild)
        checked = await self._requester_unit(interaction, tr)
        if checked is None:
            return
        user, mu = checked
        mu_id = str(mu["_id"])
        name = discord.utils.escape_markdown(str(mu.get("name") or mu_id))
        if battle_id not in (self._battles or {}):
            await interaction.followup.send(tr("contract_requests.reply.battle_gone"), ephemeral=True)
            return
        limits = await self._refresh_limits()
        damage = cr.parse_damage(damage_text)
        price = cr.parse_price(price_text)
        problem = (cr.validate_damage(damage, limits)
                   or cr.validate_price(price, limits, cr.cap_for(self._caps, battle_id)))
        if problem is not None:
            await interaction.followup.send(tr(problem[0], **problem[1]), ephemeral=True)
            return
        busy = self._unit_busy(tr, mu_id, name)
        if busy:
            await interaction.followup.send(busy, ephemeral=True)
            return
        draft = self._new_record(user, mu, interaction.user.id, battle_id, damage, price)

        async def confirm(press: discord.Interaction):
            text = await self._submit_request(draft, tr)
            await press.edit_original_response(content=text, embed=None, view=None)

        async def drop(press: discord.Interaction):
            await press.edit_original_response(content=tr("contract_requests.reply.discarded"), embed=None, view=None)

        await interaction.followup.send(
            embed=self._embed(tr, draft, "contract_requests.title.confirm", note=tr("contract_requests.note.confirm")),
            view=ConfirmView(interaction.user.id, tr("contract_requests.button.confirm"),
                             tr("contract_requests.button.discard"), confirm, drop),
            ephemeral=True,
        )

    async def _submit_request(self, draft: dict, tr: Translator) -> str:
        """Queue a confirmed request and tell the government; returns the answer for the member."""
        name = discord.utils.escape_markdown(draft["mu_name"])
        async with self._lock:
            busy = self._unit_busy(tr, draft["mu_id"], name)
            if busy:
                return busy
            if draft["battle_id"] not in (self._battles or {}):
                return tr("contract_requests.reply.battle_gone")
            # the cap may have changed while the confirm step was open
            problem = cr.validate_price(draft["price"], self._limits, cr.cap_for(self._caps, draft["battle_id"]))
            if problem is not None:
                return tr(problem[0], **problem[1])
            # the queue order is the time of confirmation
            record = {**draft, "created_at": cr.utc_now_iso()}
            self._keep(record)
        message = await self._post_gov(self._gov_request_embed(tr, record),
                                       record_view(tr, record["id"], gov_actions(record)))
        async with self._lock:
            if message is None:
                # nobody could decide on it, and it would be lost on a restart: it isn't queued
                self._drop(record)
            else:
                record["gov_message_id"] = message.id
            still_open = record["id"] in self._records
        ended = bool(record.get("_battle_ended"))
        if message is not None and ended:
            # the battle ended while the post was on its way: the message must not read back as open
            await self._refresh_gov_request(tr, record, status_line=tr("contract_requests.status.closed"),
                                             color=cr.COLOR_CLOSED, closed=True)
        elif message is not None and still_open and record["status"] != cr.STATUS_PENDING:
            # decided while the post was on its way: the message must show the current state
            await self._refresh_gov_request(tr, record)
        # (refused while the post was on its way: the decision already closed the message and sent the DM)
        await self._update_board()
        if message is None:
            return tr("contract_requests.reply.gov_post_failed")
        if ended:
            return tr("contract_requests.reply.battle_gone")
        return tr("contract_requests.reply.queued", battle=draft["battle_label"])

    async def _start_cancel(self, interaction: discord.Interaction, tr: Translator):
        """Cancel contract was pressed: find the unit's request or contract and show the confirm step."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        checked = await self._requester_unit(interaction, tr)
        if checked is None:
            return
        user, mu = checked
        mu_id = str(mu["_id"])
        name = discord.utils.escape_markdown(str(mu.get("name") or mu_id))
        record = cr.open_record_for_mu(self._records.values(), mu_id)
        auction = self._contracts.get(mu_id)
        if record is None and auction is None:
            await interaction.followup.send(tr("contract_requests.reply.no_contract", unit=name), ephemeral=True)
            return
        if record is not None and record.get("cancel_requested"):
            await interaction.followup.send(tr("contract_requests.reply.cancel_already"), ephemeral=True)
            return
        shown = record or self._record_from_auction(auction, user, mu, interaction.user.id)

        async def confirm(press: discord.Interaction):
            text = await self._submit_cancel(user, mu, interaction.user.id, tr)
            await press.edit_original_response(content=text, embed=None, view=None)

        async def drop(press: discord.Interaction):
            await press.edit_original_response(content=tr("contract_requests.reply.cancel_dropped"), embed=None,
                                               view=None)

        await interaction.followup.send(
            embed=self._embed(tr, shown, "contract_requests.title.cancel_confirm",
                              note=tr("contract_requests.note.cancel_confirm")),
            view=ConfirmView(interaction.user.id, tr("contract_requests.button.cancel_confirm"),
                             tr("contract_requests.button.keep"), confirm, drop),
            ephemeral=True,
        )

    def _record_from_auction(self, auction: dict, user: dict, mu: dict, member_id: int) -> dict:
        """A record for a contract the unit won in the game without a request (to ask for its cancellation)."""
        return self._new_record(
            user, mu, member_id, str(auction.get("battle") or ""),
            int(auction.get("minimumDamage") or 0), round(float(auction.get("currentPerK") or 0) * 1000, 4),
            status=cr.STATUS_APPROVED, source=cr.SOURCE_AUCTION, auction_id=str(auction.get("_id") or "") or None,
        )

    async def _submit_cancel(self, user: dict, mu: dict, member_id: int, tr: Translator) -> str:
        """Mark the unit's request or contract as asked to cancel and tell the government; returns the answer."""
        mu_id = str(mu["_id"])
        name = discord.utils.escape_markdown(str(mu.get("name") or mu_id))
        async with self._lock:
            record = cr.open_record_for_mu(self._records.values(), mu_id)
            if record is None:
                auction = self._contracts.get(mu_id)
                if auction is None:
                    return tr("contract_requests.reply.no_contract", unit=name)
                record = self._record_from_auction(auction, user, mu, member_id)
            elif record.get("cancel_requested"):
                return tr("contract_requests.reply.cancel_already")
            record["cancel_requested"] = True
            record["cancel_by"] = member_id
            created = record["id"] not in self._records
            self._keep(record)
        message = await self._post_gov(
            self._gov_cancel_embed(
                tr, record, tr("contract_requests.status.cancel_asked", member=f"<@{member_id}>"),
                note=tr("contract_requests.note.gov_cancel", penalty=cr.format_number(self._limits["cancel_penalty"])),
            ),
            record_view(tr, record["id"], ("cancel_ok", "cancel_no")),
            reply_to=record.get("gov_message_id"),
        )
        if message is None:
            # nothing carries the government's buttons: undo, so the member can ask again
            async with self._lock:
                if created:
                    self._drop(record)
                else:
                    record["cancel_requested"] = False
                    record["cancel_by"] = None
            return tr("contract_requests.reply.gov_post_failed")
        async with self._lock:
            record["cancel_message_id"] = message.id
            ended = bool(record.get("_battle_ended"))
        if ended:
            # the battle ended while the post was on its way: both messages must not read back as open
            closed_line = tr("contract_requests.status.closed")
            await self._edit_gov_message(
                message.id, self._gov_cancel_embed(tr, record, closed_line, color=cr.COLOR_CLOSED, closed=True), None,
            )
            await self._refresh_gov_request(tr, record, status_line=closed_line, color=cr.COLOR_CLOSED, closed=True)
            return tr("contract_requests.reply.battle_gone")
        if record["id"] in self._records:
            await self._refresh_gov_request(tr, record)
        await self._update_board()
        return tr("contract_requests.reply.cancel_sent", unit=name)

    async def handle_cap_form(self, interaction: discord.Interaction, target: str, price_text: str):
        """The rate cap form was sent: set or remove the cap of one battle or of all battles."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        tr = await get_translator(interaction.guild)
        if not is_decider(interaction.user):
            await interaction.followup.send(tr("contract_requests.reply.not_government"), ephemeral=True)
            return
        where = tr("contract_requests.modal.cap_all") if target == cr.ALL_BATTLES else self.label(target)
        price = None
        if (price_text or "").strip():
            price = cr.parse_price(price_text)
            problem = cr.validate_price(price, await self._refresh_limits())
            if problem is not None:
                await interaction.followup.send(tr(problem[0], **problem[1]), ephemeral=True)
                return
        async with self._lock:
            if price is None:
                self._caps.pop(target, None)
            else:
                self._caps[target] = price
        # the caps live in the board's link, so the board is redrawn at once
        saved = await self._update_board()
        if price is None:
            text = tr("contract_requests.reply.cap_removed", battle=where)
        else:
            text = tr("contract_requests.reply.cap_set", battle=where, cap=cr.format_number(price),
                      per_k=cr.format_number(cr.per_k(price)))
        if not saved:
            text += "\n" + tr("contract_requests.reply.cap_not_saved")
        await interaction.followup.send(text, ephemeral=True)

    # ------------------------------------------------------------------
    # request buttons (government and requester)
    # ------------------------------------------------------------------

    async def handle_record(self, interaction: discord.Interaction, action: str, request_id: str):
        """A request's button was pressed: a government decision, or the requester's answer to a new price."""
        tr = await get_translator(interaction.guild or self._guild())
        if not self._recovered:
            await interaction.response.send_message(tr("contract_requests.reply.not_ready"), ephemeral=True)
            return
        if action in ("accept", "decline"):
            await self._answer_offer(interaction, tr, action, request_id)
            return
        if not is_decider(interaction.user):
            await interaction.response.send_message(tr("contract_requests.reply.not_government"), ephemeral=True)
            return
        if action == "adjust":
            record = self._records.get(request_id)
            if record is None or record["status"] not in (cr.STATUS_PENDING, cr.STATUS_OFFERED):
                await interaction.response.send_message(tr("contract_requests.reply.already_handled"), ephemeral=True)
                return
            await interaction.response.send_modal(PriceModal(self, tr, request_id, cr.effective_price(record)))
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if action in ("approve", "refuse"):
            await self._decide(interaction, tr, request_id, approve=action == "approve")
        else:
            await self._decide_cancel(interaction, tr, request_id, confirm=action == "cancel_ok")

    async def _stale_press(self, interaction: discord.Interaction, tr: Translator):
        """Answer a press on a request that changed meanwhile, and drop the pressed message's buttons."""
        await interaction.followup.send(tr("contract_requests.reply.already_handled"), ephemeral=True)
        if interaction.message is not None:
            try:
                await interaction.message.edit(view=None)
            except discord.HTTPException:
                pass

    async def _done(self, interaction: discord.Interaction, tr: Translator, member_id: int, delivered: bool):
        """Tell the government member the decision went through and whether the requester got the DM."""
        key = "contract_requests.reply.done" if delivered else "contract_requests.reply.done_dm_failed"
        await interaction.followup.send(tr(key, member=f"<@{member_id}>"), ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())

    async def _decide(self, interaction: discord.Interaction, tr: Translator, request_id: str, approve: bool):
        """Approve or refuse a waiting request (re-checked inside the lock)."""
        async with self._lock:
            record = self._records.get(request_id)
            if record is None or record["status"] != cr.STATUS_PENDING:
                record = None
            else:
                record["decided_by"] = interaction.user.id
                if approve:
                    record["status"] = cr.STATUS_APPROVED
                else:
                    self._drop(record)
        if record is None:
            await self._stale_press(interaction, tr)
            return
        if approve:
            await self._refresh_gov_request(tr, record)
            delivered = await self._dm(record["requester_id"], self._embed(
                tr, record, "contract_requests.title.dm_approved", note=tr("contract_requests.note.dm_approved"),
            ))
        else:
            await self._refresh_gov_request(tr, record,
                                             status_line=tr("contract_requests.status.refused", by=interaction.user.mention),
                                             color=cr.COLOR_REFUSED, closed=True)
            delivered = await self._dm(record["requester_id"], self._embed(
                tr, record, "contract_requests.title.dm_refused", note=tr("contract_requests.note.dm_refused"),
                color=cr.COLOR_REFUSED,
            ))
        await self._update_board()
        await self._done(interaction, tr, record["requester_id"], delivered)

    async def handle_adjust_form(self, interaction: discord.Interaction, request_id: str, price_text: str):
        """The new price was sent: offer it to the requester (DM with Accept / Decline)."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        tr = await get_translator(interaction.guild)
        if not is_decider(interaction.user):
            await interaction.followup.send(tr("contract_requests.reply.not_government"), ephemeral=True)
            return
        price = cr.parse_price(price_text)
        # the government sets its own cap, so its price is checked against the game's rules only
        problem = cr.validate_price(price, await self._refresh_limits())
        if problem is not None:
            await interaction.followup.send(tr(problem[0], **problem[1]), ephemeral=True)
            return
        async with self._lock:
            record = self._records.get(request_id)
            if record is None or record["status"] not in (cr.STATUS_PENDING, cr.STATUS_OFFERED):
                record = None
            else:
                record["status"] = cr.STATUS_OFFERED
                record["final_price"] = price
                record["decided_by"] = interaction.user.id
        if record is None:
            await interaction.followup.send(tr("contract_requests.reply.already_handled"), ephemeral=True)
            return
        await self._refresh_gov_request(tr, record)
        delivered = await self._dm(
            record["requester_id"],
            self._embed(tr, record, "contract_requests.title.dm_offer", note=tr("contract_requests.note.dm_offer")),
            record_view(tr, record["id"], ("accept", "decline")),
        )
        await self._update_board()
        key = "contract_requests.reply.offer_sent" if delivered else "contract_requests.reply.offer_dm_failed"
        await interaction.followup.send(tr(key, member=f"<@{record['requester_id']}>"), ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())

    async def _answer_offer(self, interaction: discord.Interaction, tr: Translator, action: str, request_id: str):
        """The requester accepted or declined the government's price (in a DM or on the board)."""
        record = self._records.get(request_id)
        if record is not None and record["requester_id"] != interaction.user.id:
            await interaction.response.send_message(tr("contract_requests.reply.not_yours"), ephemeral=True)
            return
        # acknowledges the press; the message with the buttons is edited below
        await interaction.response.defer()
        accept = action == "accept"
        async with self._lock:
            record = self._records.get(request_id)
            if record is None or record["status"] != cr.STATUS_OFFERED or record["requester_id"] != interaction.user.id:
                record = None
            elif accept:
                record["status"] = cr.STATUS_APPROVED
            else:
                self._drop(record)
        if record is None:
            try:
                await interaction.edit_original_response(view=None)
            except discord.HTTPException:
                pass
            await interaction.followup.send(tr("contract_requests.reply.already_handled"), ephemeral=True)
            return
        price = cr.format_number(cr.effective_price(record))
        answer = tr("contract_requests.reply.accepted" if accept else "contract_requests.reply.declined", price=price)
        color = None if accept else cr.COLOR_REFUSED
        try:
            await interaction.edit_original_response(
                content=answer, embed=self._embed(tr, record, "contract_requests.title.dm_offer", color=color), view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            await interaction.followup.send(answer, ephemeral=True)
        if accept:
            await self._refresh_gov_request(tr, record, status_line=tr("contract_requests.status.accepted"))
        else:
            await self._refresh_gov_request(tr, record, status_line=tr("contract_requests.status.declined"),
                                             color=cr.COLOR_REFUSED, closed=True)
        # the government must act on an accepted price (open the auction), so only that reply tags them
        await self._post_gov(
            self._embed(tr, record,
                        "contract_requests.title.gov_accepted" if accept else "contract_requests.title.gov_declined",
                        color=color),
            None, ping=accept, reply_to=record.get("gov_message_id"),
        )
        await self._update_board()

    async def _decide_cancel(self, interaction: discord.Interaction, tr: Translator, request_id: str, confirm: bool):
        """Confirm or refuse a unit's cancellation (re-checked inside the lock)."""
        async with self._lock:
            record = self._records.get(request_id)
            if record is None or not record.get("cancel_requested"):
                record = None
            else:
                record["decided_by"] = interaction.user.id
                record["cancel_requested"] = False
                # a record made from an auction exists only for its cancellation: once decided it goes (the
                # won auction itself still blocks the unit while it binds)
                if confirm or record.get("source") == cr.SOURCE_AUCTION:
                    self._drop(record)
        if record is None:
            await self._stale_press(interaction, tr)
            return
        dropped = record["id"] not in self._records
        by = interaction.user.mention
        member_id = record.get("cancel_by") or record["requester_id"]
        if confirm:
            line = tr("contract_requests.status.cancelled", by=by)
            await self._refresh_gov_request(tr, record, status_line=line, color=cr.COLOR_CLOSED, closed=True)
            title, note, color = "contract_requests.title.dm_cancel_ok", "contract_requests.note.dm_cancel_ok", cr.COLOR_CLOSED
        else:
            line = tr("contract_requests.status.cancel_kept", by=by)
            await self._refresh_gov_request(tr, record)
            title, note, color = "contract_requests.title.dm_cancel_no", "contract_requests.note.dm_cancel_no", None
        await self._edit_gov_message(
            record.get("cancel_message_id"),
            self._gov_cancel_embed(tr, record, line, color=color, closed=dropped),
            None,
        )
        delivered = await self._dm(member_id, self._embed(tr, record, title, note=tr(note), color=color))
        await self._update_board()
        await self._done(interaction, tr, member_id, delivered)


async def setup(bot: commands.Bot):
    """Load the job (discord.py extension entry point)."""
    await bot.add_cog(ContractRequestsJob(bot))

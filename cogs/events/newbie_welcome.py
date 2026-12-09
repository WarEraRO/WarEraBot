"""Welcome message posted in the ro_newbie chat when a member receives the newbie role.

The newbie's in-game player is looked up first. A player already in a configured military unit gets
that unit's role and is pointed to its channel; anyone else is recommended configured units with free
spots, with a note when their own unit isn't configured on the server.
"""
import asyncio
import logging
from dataclasses import dataclass

import discord
from discord.ext import commands

from config import config
from utils.api import warera
from utils.db import find_api_id_by_discord_id
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

MU_LINK = "https://app.warera.io/mu/{id}"
# Discord message with the community's beginner guide, linked from the welcome
GUIDE_LINK = "https://discord.com/channels/1413153983295520932/1484259134739321025/1579446407541030971"
# how many military units with free spots the welcome recommends
MUS_SHOWN = 5
# MUs with this `designation` in config.json are for experienced fighters, not newbies
FIGHT_DESIGNATION = "fight"


@dataclass(frozen=True)
class PlayerMu:
    """The military unit the welcomed player is in.

    Attributes:
        mu_id: The MU's id.
        name: The MU's in-game name (its id when it could not be read).
        configured: Whether the MU is in `military_units` of `config.json`.
        channel: Mention of the configured MU's channel, or None when it has none on the server.
    """

    mu_id: str
    name: str
    configured: bool
    channel: str | None = None


def configured_units() -> dict[str, dict]:
    """Every configured military unit by MU id: `{muId: military_units entry of config.json}`."""
    return {str(unit["id"]): unit for unit in config.get("military_units", []) if unit.get("id")}


async def find_player(member: discord.Member) -> dict | None:
    """The member's in-game player (`user.getUserLite`), matched the way the MU role sync matches it.

    A member linked in the database must have a server nickname equal to the player's username,
    because `military_unit_roles` removes every MU role from a linked member whose nickname differs.
    An unlinked member is matched by nickname alone.

    Returns:
        The lite user, or None when the player is unknown, the nickname doesn't match or a lookup
        failed.
    """
    try:
        api_id = await asyncio.to_thread(find_api_id_by_discord_id, member.id)
    except Exception:
        logger.exception("Could not read the database link of %s for the newbie welcome", member.id)
        api_id = None
    if api_id:
        user = await warera.users.get(api_id)
        return user if user and user.get("username") == member.display_name else None
    return await warera.users.find_by_name(member.display_name)


def recruiting_units() -> list[dict]:
    """The configured military units that can be recommended to newbies.

    Returns:
        The `military_units` entries of `config.json` whose `designation` is not `"fight"`,
        in config order.
    """
    return [unit for unit in config.get("military_units", []) if unit.get("designation") != FIGHT_DESIGNATION]


def open_military_units(mus: dict, game_config: dict | None) -> list[tuple[str, str, int, int]]:
    """The recruiting military units that have free spots, most free spots first.

    Only units from `recruiting_units` are considered, so `"fight"` MUs are never recommended.
    An MU's capacity is the `members` stat of its active dormitories level in
    `gameConfig.upgradesConfig.dormitories.levels`; an MU whose level has no capacity there is skipped.

    Args:
        mus: `{muId: mu}` from `mu.getById`, as returned by `warera.mus.get_many`.
        game_config: `gameConfig.getGameConfig`, or None when it could not be fetched.

    Returns:
        `(mu_id, name, members, capacity)` for each MU with fewer members than its capacity, in
        `config.json` order among MUs with the same number of free spots.
    """
    levels = (((game_config or {}).get("upgradesConfig") or {}).get("dormitories") or {}).get("levels") or {}
    open_mus = []
    for unit in recruiting_units():
        mu = mus.get(unit["id"])
        if not mu:
            continue
        level = (mu.get("activeUpgradeLevels") or {}).get("dormitories")
        capacity = ((levels.get(str(level)) or {}).get("stats") or {}).get("members")
        members = len(mu.get("members") or [])
        if isinstance(capacity, int) and members < capacity:
            open_mus.append((unit["id"], mu.get("name") or unit["id"], members, capacity))
    return sorted(open_mus, key=lambda item: item[2] - item[3])


def _link_name(name: str) -> str:
    """`name` made safe as markdown link text: brackets would break the link."""
    return name.replace("[", "(").replace("]", ")")


def welcome_embed(
    member: discord.Member,
    tr: Translator,
    newbie_role: str,
    citizen_role: str,
    open_mus: list[tuple[str, str, int, int]] | None,
    player_mu: PlayerMu | None = None,
) -> discord.Embed:
    """Build the embed that welcomes a member who just received the newbie role.

    The fields are, in order: the beginner guide (`GUIDE_LINK`), the first levels, the military
    unit field, the promotion to citizen and an invitation to ask questions in the chat.

    The military unit field depends on `player_mu`: a configured MU replaces the recommendations
    with a link to the MU and an invitation to greet its members in its channel. An MU that isn't
    configured is named, with a note that it isn't set up on the server, above the recommendations.
    Without an MU only the recommendations are shown.

    Args:
        member: The member being welcomed; shown in the author line with their avatar.
        tr: Translator for the server's language.
        newbie_role: Name of the newbie role, as shown in the description.
        citizen_role: Name of the citizen role, as shown in the promotion field's name and value.
        open_mus: Military units with free spots from `open_military_units`; the first `MUS_SHOWN`
            are linked. None (data unavailable) or an empty list shows a hint to ask in the chat.
            Ignored when `player_mu` is configured.
        player_mu: The MU the player is already in, or None when they have none or are unknown.

    Returns:
        The welcome embed. The mention that notifies the member is not part of it, because
        mentions inside an embed don't ping.
    """
    embed = discord.Embed(
        title=tr("newbie_welcome.title"),
        description=tr("newbie_welcome.description", role=newbie_role),
        color=discord.Color.green(),
    )
    embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    embed.add_field(
        name=tr("newbie_welcome.guide.name"), value=tr("newbie_welcome.guide.value", link=GUIDE_LINK), inline=False
    )
    embed.add_field(name=tr("newbie_welcome.start.name"), value=tr("newbie_welcome.start.value"), inline=False)

    if player_mu and player_mu.configured:
        own = {"name": _link_name(player_mu.name), "link": MU_LINK.format(id=player_mu.mu_id)}
        if player_mu.channel:
            mus_value = tr("newbie_welcome.mus.joined", channel=player_mu.channel, **own)
        else:
            mus_value = tr("newbie_welcome.mus.joined_no_channel", **own)
        embed.add_field(name=tr("newbie_welcome.mus.own_name"), value=mus_value, inline=False)
    else:
        if open_mus:
            lines = [
                tr(
                    "newbie_welcome.mus.line",
                    name=_link_name(name),
                    link=MU_LINK.format(id=mu_id),
                    members=members,
                    capacity=capacity,
                    free=tr.plural("newbie_welcome.mus.free", capacity - members),
                )
                for mu_id, name, members, capacity in open_mus[:MUS_SHOWN]
            ]
            mus_value = "\n".join([tr("newbie_welcome.mus.intro"), *lines])
        else:
            mus_value = tr("newbie_welcome.mus.none")
        if player_mu:
            note = tr(
                "newbie_welcome.mus.unconfigured",
                name=_link_name(player_mu.name),
                link=MU_LINK.format(id=player_mu.mu_id),
            )
            mus_value = f"{note}\n{mus_value}"
        embed.add_field(name=tr("newbie_welcome.mus.name"), value=mus_value, inline=False)

    embed.add_field(
        name=tr("newbie_welcome.promotion.name", citizen=citizen_role),
        value=tr("newbie_welcome.promotion.value", citizen=citizen_role),
        inline=False,
    )
    embed.add_field(name=tr("newbie_welcome.questions.name"), value=tr("newbie_welcome.questions.value"), inline=False)
    return embed


class NewbieWelcome(commands.Cog):
    """Event cog: welcomes new newbies and gives them their configured MU's role."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @staticmethod
    async def _open_military_units() -> list[tuple[str, str, int, int]] | None:
        """Fetch the recruiting MUs and the game config (2 requests); None when the MUs can't be read."""
        units = recruiting_units()
        if not units:
            return []
        try:
            mus = await warera.mus.get_many([unit["id"] for unit in units])
            if not mus:
                return None
            return open_military_units(mus, await warera.game.get_config())
        except Exception:
            logger.exception("Could not read the military units for the newbie welcome")
            return None

    @staticmethod
    async def _player_mu(member: discord.Member) -> tuple[PlayerMu | None, dict | None]:
        """The MU the member's player is in, and its `config.json` entry when it is configured.

        Returns:
            `(PlayerMu, unit)` for a player in a configured MU, `(PlayerMu, None)` for a player in an
            MU that isn't configured, and `(None, None)` when the player has no MU or isn't found.
        """
        try:
            player = await find_player(member)
        except Exception:
            logger.exception("Could not look up the player of %s for the newbie welcome", member.id)
            return None, None
        mu_id = (player or {}).get("mu")
        if not mu_id:
            return None, None
        unit = configured_units().get(mu_id)
        mu = await warera.mus.get(mu_id)
        # The in-game name; the config's friendlyName only when the MU can't be read
        name = (mu or {}).get("name") or (unit or {}).get("friendlyName") or mu_id
        if unit is None:
            return PlayerMu(mu_id, name, configured=False), None
        channel = member.guild.get_channel_or_thread(unit["channelId"]) if unit.get("channelId") else None
        return PlayerMu(mu_id, name, configured=True, channel=channel.mention if channel else None), unit

    @staticmethod
    async def _give_mu_role(member: discord.Member, unit: dict, tr: Translator) -> None:
        """Give the member the configured MU's role, if it has one on the server and they lack it."""
        role = member.guild.get_role(unit["roleId"]) if unit.get("roleId") else None
        if role is None or role in member.roles:
            return
        try:
            await member.add_roles(role, reason=tr("mu_roles.reason_added"))
        except discord.DiscordException:
            logger.exception("Could not give %s the role of military unit %s", member.id, unit["id"])

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        """Welcome a member in the ro_newbie chat when they gain the newbie role.

        Only a role change counts: a restart or a member who already had the role posts nothing.
        The member is mentioned in the message content so they get notified; no one else is pinged.

        The member's player is looked up first (see `find_player`). A player in a configured
        military unit gets that unit's role (when it has one), even if the newbie chat is missing,
        and the welcome points them to the unit's channel. Otherwise the configured units with free
        spots (except `"fight"` MUs) are read live and recommended, with a note when the player's
        own unit isn't configured.
        """
        if after.guild.id != config["guild"]:
            return
        role_id = config["roles"].get("newbie")
        if not role_id or before.get_role(role_id) is not None or after.get_role(role_id) is None:
            return

        guild = after.guild
        tr = await get_translator(guild)
        player_mu, unit = await self._player_mu(after)
        if unit is not None:
            await self._give_mu_role(after, unit, tr)

        channel_id = config.get("chats", {}).get("ro_newbie")
        channel = guild.get_channel_or_thread(channel_id) if channel_id else None
        if channel is None:
            logger.warning("Newbie chat %s not found; %s was not welcomed", channel_id, after.id)
            return

        citizen = guild.get_role(config["roles"].get("citizen") or 0)
        embed = welcome_embed(
            after,
            tr,
            newbie_role=after.get_role(role_id).name,
            citizen_role=citizen.name if citizen else tr("newbie_welcome.citizen_fallback"),
            # A player in a configured MU gets no recommendations, so they cost no request
            open_mus=None if unit is not None else await self._open_military_units(),
            player_mu=player_mu,
        )
        try:
            await channel.send(
                content=after.mention,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[after]),
            )
        except discord.DiscordException:
            logger.exception("Could not welcome %s in the newbie chat", after.id)


async def setup(bot: commands.Bot):
    """Extension entry point called by `bot.load_extension` (see run.py)."""
    await bot.add_cog(NewbieWelcome(bot))

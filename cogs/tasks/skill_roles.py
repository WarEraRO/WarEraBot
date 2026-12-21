from discord.ext import commands, tasks
from utils.api import warera
from utils.db import init_db
from utils.computational import is_economy_build
from utils.i18n import Translator, get_translator
from config import config, task_interval
from datetime import datetime, timedelta, timezone
import discord
import logging

logger = logging.getLogger(__name__)

# Same limit as /inactive_players and gameConfig.user.isInactiveAfterDays (3).
INACTIVE_AFTER = timedelta(days=3)


def _last_connection(user: dict) -> datetime | None:
    """Return the player's ``dates.lastConnectionAt`` as an aware UTC datetime.

    Args:
        user: Full user record from the WarEra API.

    Returns:
        The last connection time, or None when the field is missing or malformed.
    """
    value = (user.get("dates") or {}).get("lastConnectionAt")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_inactive(user: dict, now: datetime) -> bool:
    """Tell whether a player has been offline for at least ``INACTIVE_AFTER``.

    A missing or malformed ``lastConnectionAt`` counts as active, so bad data never removes roles.

    Args:
        user: Full user record from the WarEra API.
        now: Aware UTC datetime of the current run.

    Returns:
        True when the last connection is at least ``INACTIVE_AFTER`` before ``now``.
    """
    last = _last_connection(user)
    return last is not None and now - last >= INACTIVE_AFTER


async def _change_role(member: discord.Member, role: discord.Role, add: bool, reason: str) -> bool:
    """Add or remove one role, logging Discord errors instead of raising.

    An unhandled error would end the run early and stop the ``tasks.loop`` until the next restart.

    Args:
        member: Guild member to change.
        role: Role to add or remove.
        add: True to add the role, False to remove it.
        reason: Audit-log reason.

    Returns:
        True when Discord accepted the change.
    """
    try:
        if add:
            await member.add_roles(role, reason=reason)
        else:
            await member.remove_roles(role, reason=reason)
        return True
    except discord.HTTPException as exc:
        logger.warning("skill_roles: could not %s role %s for %s (%s): %s",
                       "add" if add else "remove", role.name, member.display_name, member.id, exc)
        return False


class SkillRolesJob(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.cached_members = {}
        self.countries = None
        # Ensure database/table exists
        try:
            init_db()
        except Exception:
            pass
        self.skill_roles.start()

    def cog_unload(self):
        self.skill_roles.cancel()

    async def get_countries(self):
        return await warera.countries.get_all()
    
    @tasks.loop(**task_interval("skill_roles"))
    async def skill_roles(self):
        """Give every citizen-role member the Economy or Fighter role that matches their skill build.

        Members are looked up by display name with full users (user.getUserById), because
        user.getUserLite stopped returning skills in v0.28.1 (2026-11-07).

        A player offline for at least ``INACTIVE_AFTER`` (3 days, from ``dates.lastConnectionAt``)
        loses both roles instead. Their cached build is dropped, so the first run after they log in
        again gives the matching role back. Members whose lookup failed, or whose last connection
        is unknown, are left unchanged.
        """
        guild = self.bot.get_guild(config['guild'])
        if guild is None:
            return
        citizen = guild.get_role(config['roles']['citizen'])
        economy_role = guild.get_role(config['roles']['economy'])
        fight_role = guild.get_role(config['roles']['fight'])
        
        members = citizen.members if citizen else []
        tr = await get_translator(guild)
        stats = {
            'economy_added': [],
            'economy_removed': [],
            'fight_added': [],
            'fight_removed': [],
            'inactive_removed': [],
        }
        # One batched fetch for all members instead of one request per member
        # (getUserById: lite has no skills since v0.28.1)
        users = await warera.users.find_many_by_name([m.display_name for m in members], full=True)
        now = datetime.now(timezone.utc)
        for member in members:
            user = users.get(member.display_name)
            if user is None:
                continue
            # Checked before the build cache, which would otherwise skip an unchanged build.
            if is_inactive(user, now):
                self.cached_members.pop(member.id, None)
                for role in (economy_role, fight_role):
                    if role and role in member.roles and await _change_role(
                            member, role, False, tr("skill_roles.reason_inactive")):
                        stats['inactive_removed'].append(f"{member.display_name} ({role.name})")
                continue
            is_economy = is_economy_build(user)
            # no skill points, should not be possible (level 1 = 4 points already)
            if is_economy is None:
                continue
            previous = self.cached_members.get(member.id)
            if previous is not None and previous == is_economy:
                continue

            ok = True
            if is_economy:
                if economy_role and economy_role not in member.roles:
                    if await _change_role(member, economy_role, True, tr("skill_roles.reason_economy_added")):
                        stats['economy_added'].append(member.display_name)
                    else:
                        ok = False
                if fight_role and fight_role in member.roles:
                    if await _change_role(member, fight_role, False, tr("skill_roles.reason_fight_removed")):
                        stats['fight_removed'].append(member.display_name)
                    else:
                        ok = False
            else:
                if fight_role and fight_role not in member.roles:
                    if await _change_role(member, fight_role, True, tr("skill_roles.reason_fight_added")):
                        stats['fight_added'].append(member.display_name)
                    else:
                        ok = False
                if economy_role and economy_role in member.roles:
                    if await _change_role(member, economy_role, False, tr("skill_roles.reason_economy_removed")):
                        stats['economy_removed'].append(member.display_name)
                    else:
                        ok = False

            # Only cache a build whose roles are fully applied, so a failed change is retried next run.
            if ok:
                self.cached_members[member.id] = is_economy

        # Send a summary embed for the run only if there were changes
        channel = guild.get_channel(config["channels"]["reports"]) if guild else None
        if channel:
            total_changes = sum(len(v) for v in stats.values())
            if total_changes > 0:
                embed = self.build_skill_roles_embed(stats, tr)
                if embed:
                    await channel.send(embed=embed)

    @skill_roles.before_loop
    async def before_skill_roles(self):
        await self.bot.wait_until_ready()

    def build_skill_roles_embed(self, stats: dict, tr: Translator) -> discord.Embed | None:
        """Build the reports-channel summary of one run's role changes.

        Args:
            stats: Lists of member names per change: ``economy_added``, ``economy_removed``,
                ``fight_added``, ``fight_removed``, and ``inactive_removed`` ("name (role)").
            tr: Translator for the guild's language.

        Returns:
            The embed, or None when nothing changed. The inactivity field is added only when it has
            entries; each field lists up to about 1000 characters, then "and N more".
        """
        economy_added = stats.get('economy_added', [])
        economy_removed = stats.get('economy_removed', [])
        fight_added = stats.get('fight_added', [])
        fight_removed = stats.get('fight_removed', [])
        inactive_removed = stats.get('inactive_removed', [])
        total = (len(economy_added) + len(economy_removed) + len(fight_added) + len(fight_removed)
                 + len(inactive_removed))

        # If there are no changes, return None so callers can skip sending an embed
        if total == 0:
            return None

        embed = discord.Embed(
            title=tr("skill_roles.title"),
            description=tr("skill_roles.description"),
            color=discord.Color.orange()
        )

        def format_list(lst: list) -> str:
            if not lst:
                return tr("common.none")
            lines = [f"* {n}" for n in lst]
            cur = ""
            count = 0
            for line in lines:
                if len(cur) + len(line) + 1 > 1000:
                    break
                cur += line + "\n"
                count += 1
            remaining = len(lines) - count
            if remaining > 0:
                cur = cur.rstrip("\n")
                cur += "\n" + tr("common.and_more", count=remaining)
            return cur

        embed.add_field(name=tr("skill_roles.economy_added"), value=format_list(economy_added), inline=False)
        embed.add_field(name=tr("skill_roles.economy_removed"), value=format_list(economy_removed), inline=False)
        embed.add_field(name=tr("skill_roles.fight_added"), value=format_list(fight_added), inline=False)
        embed.add_field(name=tr("skill_roles.fight_removed"), value=format_list(fight_removed), inline=False)
        if inactive_removed:
            embed.add_field(name=tr("skill_roles.inactive_removed"), value=format_list(inactive_removed),
                            inline=False)
        embed.set_footer(text=tr("common.total_changes", total=total))
        return embed


async def setup(bot: commands.Bot):
    await bot.add_cog(SkillRolesJob(bot))
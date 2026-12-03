import asyncio
from discord.ext import commands, tasks
from utils.api import warera
from utils.db import init_db, find_api_id_by_display_name, find_api_id_by_discord_username, find_api_id_by_discord_id, get_api_ids_by_discord_id, save_user
from utils.i18n import get_translator
from config import config, task_interval, task_interval_seconds
from datetime import datetime, timezone, timedelta

# how long to wait before re-checking users with no active buff/debuff
DEFAULT_SKIP_HOURS = 1
# minutes before buff end to notify the user
NOTIFY_THRESHOLD_MINUTES = 30
# how often the buff monitor runs (minutes), from config.json task_intervals.buff_monitor
BUFF_MONITOR_INTERVAL_MINUTES = task_interval_seconds("buff_monitor") / 60
# effective notify threshold to account for the monitor interval so users are
# guaranteed to be notified at least NOTIFY_THRESHOLD_MINUTES before expiry
EFFECTIVE_NOTIFY_MINUTES = NOTIFY_THRESHOLD_MINUTES

class BuffMonitorJob(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # cache for buff checks: api_id -> { next_check: datetime, notified_for_end_at: str|None }
        self.buff_check_cache: dict = {}
        # buffs already expiring at the first run after a restart are marked notified without a DM
        self._seeded = False
        try:
            init_db()
        except Exception:
            pass
        self.buff_monitor.start()

    def cog_unload(self):
        self.buff_monitor.cancel()

    def _resolve_api_id(self, member, api_ids_by_discord_id: dict | None = None) -> str | None:
        """The member's API id from the local DB (by Discord id, display name, then username), or None.

        Blocking. `api_ids_by_discord_id` is a get_api_ids_by_discord_id() snapshot used for the
        Discord-id step instead of one table read per member; it is only valid until the next save_user.
        """
        try:
            if api_ids_by_discord_id is not None:
                api_id = api_ids_by_discord_id.get(str(member.id))
            else:
                api_id = find_api_id_by_discord_id(member.id)
            return api_id or find_api_id_by_display_name(member.display_name) or find_api_id_by_discord_username(member.name)
        except Exception:
            return None

    @staticmethod
    def _db_keys(member, api_id) -> set:
        """The user-record keys that a save of this member, or a lookup resolving to `api_id`, depends on."""
        return {('discord_id', str(member.id)), ('display_name', member.display_name), ('discord_username', member.name), ('api_id', api_id)}

    @tasks.loop(**task_interval("buff_monitor"))
    async def buff_monitor(self):
        """Warn fighter members whose buff is about to expire.

        A member is notified at most once per buff, when it ends within NOTIFY_THRESHOLD_MINUTES
        and they have health or hunger left (or the top-of-hour regen comes before it ends).
        The method uses an in-memory cache (`self.buff_check_cache`) to avoid
        scanning all fighters every run; entries store the earliest `next_check`.
        The first run after a restart sends nothing: buffs already within the
        threshold may have been notified before the restart, so they are only
        recorded as notified.
        """
        guild = self.bot.get_guild(config['guild'])
        if guild is None:
            return
        fight_role = guild.get_role(config['roles']['fight'])
        if fight_role is None:
            return

        now = datetime.now(timezone.utc)
        members = fight_role.members if fight_role else []
        seen_api_ids = set()
        # DMs are sent in the language of the server that triggers them
        tr = await get_translator(guild)

        # Prefetch every user this run will look at in batched requests (instead of one or more requests
        # per member). The loop below is unchanged except that it reads these results.
        # The Discord-id mappings are read in one go; nothing is saved before every member is resolved.
        try:
            api_ids_by_discord_id = await asyncio.to_thread(get_api_ids_by_discord_id)
        except Exception:
            api_ids_by_discord_id = None  # per-member lookups, as before
        resolved_ids = await asyncio.to_thread(
            lambda: [self._resolve_api_id(member, api_ids_by_discord_id) for member in members]
        )
        to_fetch = []
        for api_id in resolved_ids:
            entry = self.buff_check_cache.get(api_id) if api_id else None
            if api_id and not (entry and entry.get('next_check') and entry['next_check'] > now):
                to_fetch.append(api_id)
        # full users: the health/hunger check reads skills (getUserById: lite has no skills since v0.28.1)
        prefetched_by_id = await warera.users.get_full_many(to_fetch)
        to_fetch = set(to_fetch)
        to_search = {
            member.display_name
            for member, api_id in zip(members, resolved_ids)
            if not api_id or (api_id in to_fetch and api_id not in prefetched_by_id)
        }
        prefetched_by_name = await warera.users.find_many_by_name(to_search, full=True) if to_search else {}
        # save_user rewrites one record, which can only change the lookup of a member sharing one of its
        # keys (Discord id, display name, username) or resolved to its api id; those are looked up again
        saved_keys: set = set()

        for member, resolved_id in zip(members, resolved_ids):
                stale = saved_keys and not saved_keys.isdisjoint(self._db_keys(member, resolved_id))
                api_id = await asyncio.to_thread(self._resolve_api_id, member) if stale else resolved_id

                # If we already know the next time to check this API id, skip for now
                if api_id:
                    entry = self.buff_check_cache.get(api_id)
                    if entry:
                        next_check = entry.get('next_check')
                        if next_check and next_check > now:
                            seen_api_ids.add(api_id)
                            continue

                # Retrieve user info. Prefer warera.users.get_full when we already have api_id
                user_obj = None
                if api_id:
                    if api_id in to_fetch:
                        user_obj = prefetched_by_id.get(api_id)
                    else:
                        try:
                            user_obj = await warera.users.get_full(api_id)
                        except Exception:
                            user_obj = None

                if not user_obj:
                    if member.display_name in to_search:
                        user_obj = prefetched_by_name.get(member.display_name)
                    else:
                        user_obj = await warera.users.find_by_name(member.display_name, full=True)
                    if isinstance(user_obj, dict):
                        api_id = user_obj.get('_id') or api_id
                        if api_id:
                            saved_keys.update(self._db_keys(member, api_id))
                            try:
                                await asyncio.to_thread(save_user, member.name, member.display_name, api_id, member.id)
                            except Exception:
                                pass

                if not user_obj:
                    continue

                # Parse buff/debuff information from the user object
                buffs = user_obj.get('buffs') or {}
                buff_end_at = None
                buff_type = None
                buff_active = False
                if isinstance(buffs, dict) and buffs:
                    if 'debuffEndAt' in buffs and buffs.get('debuffEndAt'):
                        buff_end_at = buffs.get('debuffEndAt')
                        buff_type = 'Debuff'
                    elif 'buffEndAt' in buffs and buffs.get('buffEndAt'):
                        buff_end_at = buffs.get('buffEndAt')
                        buff_type = 'Buff'

                    if buff_end_at:
                        try:
                            buff_dt = datetime.fromisoformat(buff_end_at.replace('Z', '+00:00'))
                            remaining = buff_dt - now
                            buff_active = remaining.total_seconds() > 0
                        except Exception:
                            buff_active = False

                cache_entry = self.buff_check_cache.get(api_id, {})

                # No active buff/debuff
                if not buff_end_at or not buff_active:
                    cache_entry['next_check'] = now + timedelta(hours=DEFAULT_SKIP_HOURS)
                    cache_entry['notified_for_end_at'] = None
                    self.buff_check_cache[api_id] = cache_entry
                    seen_api_ids.add(api_id)
                    continue

                # Currently on debuff -> avoid until debuff ends
                if buff_type == 'Debuff':
                    cache_entry['next_check'] = buff_dt + timedelta(minutes=1)
                    cache_entry['notified_for_end_at'] = None
                    self.buff_check_cache[api_id] = cache_entry
                    seen_api_ids.add(api_id)
                    continue

                # Active buff: notify when within effective threshold (accounts for poll delay)
                remaining_seconds = (buff_dt - now).total_seconds()
                notified_token = cache_entry.get('notified_for_end_at')
                if remaining_seconds <= EFFECTIVE_NOTIFY_MINUTES * 60:
                    # Determine current health/hunger values (safe parsing)
                    skills = user_obj.get('skills') or {}
                    health = skills.get('health') or {}
                    hunger = skills.get('hunger') or {}
                    try:
                        health_curr = int(health.get('currentBarValue') or 0)
                    except Exception:
                        health_curr = 0
                    try:
                        hunger_curr = int(hunger.get('currentBarValue') or 0)
                    except Exception:
                        hunger_curr = 0

                    has_resources = (health_curr > 0) or (hunger_curr > 0)

                    # Check if a top-of-hour (o'clock) occurs between now and buff end —
                    # if so, health/hunger will be regenerated by 10% and we should notify.
                    next_top = now.replace(minute=0, second=0, microsecond=0)
                    if next_top <= now:
                        next_top = next_top + timedelta(hours=1)
                    oclock_within_window = next_top <= buff_dt

                    should_notify = has_resources or oclock_within_window

                    # Only send notification when conditions are met and we haven't
                    # already notified for this buff end timestamp.
                    if should_notify and notified_token != buff_end_at:
                        if self._seeded:
                            minutes = max(1, int(remaining_seconds // 60))
                            text = tr.plural("buff_monitor.expiring", minutes, name=member.display_name)
                            try:
                                await member.send(text)
                            except Exception:
                                channel = guild.get_channel(config.get('channels', {}).get('public')) if guild else None
                                if channel:
                                    try:
                                        await channel.send(f"{member.mention} — {text}")
                                    except Exception:
                                        pass
                        cache_entry['notified_for_end_at'] = buff_end_at
                        cache_entry['next_check'] = buff_dt + timedelta(minutes=1)
                    else:
                        # Don't notify now — schedule a re-check after buff end
                        cache_entry['next_check'] = buff_dt + timedelta(minutes=1)
                    self.buff_check_cache[api_id] = cache_entry
                    seen_api_ids.add(api_id)
                    continue

                # Schedule next check at buff_dt - (effective threshold)
                next_check = buff_dt - timedelta(minutes=EFFECTIVE_NOTIFY_MINUTES)
                if next_check <= now:
                    next_check = now + timedelta(minutes=BUFF_MONITOR_INTERVAL_MINUTES)
                cache_entry['next_check'] = next_check
                cache_entry['notified_for_end_at'] = cache_entry.get('notified_for_end_at')
                self.buff_check_cache[api_id] = cache_entry
                seen_api_ids.add(api_id)

        self._seeded = True

        # Prune cache entries for API ids we did not see during this run
        to_prune = [k for k in list(self.buff_check_cache.keys()) if k not in seen_api_ids]
        for k in to_prune:
            try:
                entry = self.buff_check_cache.get(k)
                if not entry:
                    del self.buff_check_cache[k]
                    continue
                next_check = entry.get('next_check')
                if not next_check or (isinstance(next_check, datetime) and next_check < datetime.now(timezone.utc) - timedelta(hours=24)):
                    del self.buff_check_cache[k]
            except Exception:
                pass

async def setup(bot: commands.Bot):
    await bot.add_cog(BuffMonitorJob(bot))
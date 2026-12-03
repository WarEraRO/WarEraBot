import time

from discord.ext import commands, tasks
import discord
from utils.api import warera
from utils.db import init_db
from utils.i18n import Translator, get_translator
from config import config, task_interval

# the country list is re-read this often, so countries added to the game are checked too
COUNTRY_REFRESH_SECONDS = 60 * 60

# the three fixed minister seats that v0.28.1 (2026-11-07) replaced with `ministers`; a few
# governments still carry them next to the new list [observed 2026-11-07]
_LEGACY_MINISTER_KEYS = ('minOfForeignAffairs', 'minOfEconomy', 'minOfDefense')


def is_empty_government(government: dict | None) -> bool:
    """Whether a government.getByCountryId object has nobody in office, so the country can be taken over.

    Empty means no president, no vice president, no minister (the v0.28.1 `ministers` list or the
    legacy fixed seats) and no congress member. This reads the values rather than counting keys: since
    v0.28.1 every government also has `dates` and most have `ministers`, so the old "exactly 4 keys"
    test never matched.

    Args:
        government: The government object, or None when it could not be fetched.

    Returns:
        False for None or an object without a `congressMembers` list, so a failed or partial
        fetch is never reported as an empty country.
    """
    # a partial object without the congress list is not proof of an empty country
    if not isinstance(government, dict) or not isinstance(government.get('congressMembers'), list):
        return False
    if government.get('president') or government.get('vicePresident'):
        return False
    if government.get('ministers') or any(government.get(key) for key in _LEGACY_MINISTER_KEYS):
        return False
    return not government.get('congressMembers')


class TakeoverCountriesJob(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.countries = None
        self._countries_at = 0.0
        # {country id: name} of the empty countries last posted (None before the first check), so an
        # unchanged list is not posted again every run; in memory only, a restart posts the list once more
        self._posted: dict[str, str] | None = None
        try:
            init_db()
        except Exception:
            pass
        self.takeover_countries.start()

    def cog_unload(self):
        self.takeover_countries.cancel()

    async def get_countries(self):
        return await warera.countries.get_all()
    
    @tasks.loop(**task_interval("takeover_countries"))
    async def takeover_countries(self):
        """Post the countries that can be taken over (empty government) when that list changes.

        The country list is re-read every COUNTRY_REFRESH_SECONDS (a failed read keeps the old one). The
        list is posted only when it differs from the last one posted. A country whose government failed to
        load keeps the status it had, so a failed request neither drops it from the list nor re-posts it.
        Nothing is posted while no country is empty.
        """
        if self.countries is None or time.monotonic() - self._countries_at >= COUNTRY_REFRESH_SECONDS:
            countries = await self.get_countries()
            if countries or self.countries is None:
                self.countries = countries
                self._countries_at = time.monotonic()

        guild = self.bot.get_guild(config['guild'])
        active_countries = config.get('active_countries', [])
        countries_list = self.countries or []
        to_check = []
        for country in countries_list:
            if active_countries is not None and len(active_countries) != 0:
                if country['name'] in active_countries:
                    continue
            to_check.append(country)
        # one batched request per 50 countries instead of one request per country
        governments = await warera.countries.get_governments([country['_id'] for country in to_check])
        previous = self._posted or {}
        empty: dict[str, str] = {}
        for country in to_check:
            government = governments.get(country['_id'])
            if government is None:
                if country['_id'] in previous:
                    empty[country['_id']] = country['name']
            elif is_empty_government(government):
                empty[country['_id']] = country['name']
        if self._posted is not None and set(empty) == set(self._posted):
            return
        if not empty:
            self._posted = empty
            return
        empty_countries = [(name, country_id) for country_id, name in empty.items()]
        channel = guild.get_channel(config["channels"]["reports"]) if guild else None
        if channel:
            embed = self.build_takeover_embed(empty_countries, await get_translator(guild))
            await channel.send(embed=embed)
            # remembered only once sent, so a missing channel or a failed send is retried next run
            self._posted = empty

    @takeover_countries.before_loop
    async def before_takeover_countries(self):
        await self.bot.wait_until_ready()

    def build_takeover_embed(self, countries, tr: Translator) -> discord.Embed:
        if not countries:
            embed = discord.Embed(
                title=tr("takeover.check_title"),
                description=tr("takeover.none_found"),
                color=discord.Color.green()
            )
            embed.set_footer(text=tr("common.total", total=0))
            return embed

        embed = discord.Embed(
            title=tr("takeover.found_title"),
            description=tr("takeover.found_description"),
            color=discord.Color.orange()
        )
        lines = [f"* {c[0]} ('https://app.warera.io/country/{c[1]}')" for c in countries]
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) > 1000:
                embed.add_field(name=tr("takeover.countries"), value=chunk, inline=False)
                chunk = ""
            chunk += line + "\n"
        if chunk:
            embed.add_field(name=tr("takeover.countries"), value=chunk, inline=False)
        embed.set_footer(text=tr("common.total", total=len(countries)))
        return embed

async def setup(bot: commands.Bot):
    await bot.add_cog(TakeoverCountriesJob(bot))
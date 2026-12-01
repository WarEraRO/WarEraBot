import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from utils.api import warera
from utils.i18n import Translator, get_translator


logger = logging.getLogger(__name__)

COUNTRY_CACHE_TTL = 300.0
TOP_LIMIT = 10
# citizens whose transactions are read at once; the client merges calls started together into one tRPC
# batch (up to 50 calls), so a full wave costs one rate-limit unit instead of one per citizen
TRANSACTION_CONCURRENCY = 50
# how long one country's ranking is reused: it reads every citizen's transactions, the heaviest command
RESULT_CACHE_TTL = 600.0


def _find_country(countries: list[dict], country_name: str) -> dict | None:
    wanted = (country_name or "").strip().casefold()
    for country in countries:
        if str(country.get("name") or "").strip().casefold() == wanted:
            return country
    return None


def _country_choices(
    countries: list[dict],
    current: str,
) -> list[app_commands.Choice[str]]:
    search = (current or "").strip().casefold()
    names = [
        country["name"]
        for country in countries
        if country.get("name")
        and (not search or search in country["name"].casefold())
    ]
    names.sort(key=str.casefold)
    return [
        app_commands.Choice(name=name, value=name)
        for name in names[:25]
    ]


def _week_start(now: datetime) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    monday = now - timedelta(days=now.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _weekly_donation_total(
    user_id: str,
    transactions: list[dict],
    start: datetime,
    end: datetime,
) -> float:
    total = 0.0
    for transaction in transactions:
        created_at = _parse_timestamp(transaction.get("createdAt"))
        if (
            transaction.get("transactionType") != "donation"
            or transaction.get("buyerId") != user_id
            or created_at is None
            or not start <= created_at <= end
        ):
            continue

        money = transaction.get("money")
        if isinstance(money, (int, float)) and not isinstance(money, bool):
            total += money
    return total


def _top_donors(
    users: list[dict],
    totals: dict[str, float],
) -> list[tuple[dict, float]]:
    donors = []
    for user in users:
        user_id = user.get("_id") or user.get("userId") or user.get("id")
        total = totals.get(user_id, 0)
        if user_id and total > 0:
            donors.append((user, total))
    donors.sort(
        key=lambda entry: (
            -entry[1],
            str(entry[0].get("username") or "").casefold(),
        )
    )
    return donors[:TOP_LIMIT]


def _format_money(value: float) -> str:
    if value.is_integer():
        return f"{int(value):,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _build_embed(
    country_name: str,
    donors: list[tuple[dict, float]],
    start: datetime,
    end: datetime,
    tr: Translator,
) -> discord.Embed:
    embed = discord.Embed(
        title=tr("weekly_donations.title", country=country_name),
        color=discord.Color.gold(),
    )

    if not donors:
        embed.description = tr("weekly_donations.none_found")
    else:
        lines = []
        for position, (user, total) in enumerate(donors, start=1):
            user_id = user.get("_id") or user.get("userId") or user.get("id")
            username = user.get("username") or tr("common.unknown_user", id=user_id)
            lines.append(
                f"**{position}. [{username}](https://app.warera.io/user/{user_id})**"
                " - " + tr("weekly_donations.money", amount=_format_money(float(total)))
            )
        embed.description = "\n".join(lines)

    embed.set_footer(text=tr("weekly_donations.footer", start=f"{start:%Y-%m-%d}", end=f"{end:%Y-%m-%d}"))
    return embed


class TopUserWeeklyDonations(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._countries: list[dict] = []
        self._countries_fetched_at = 0.0
        self._country_lock = asyncio.Lock()
        self._country_refresh_task: asyncio.Task | None = None
        # {(country id, week start): (monotonic time, ranked donors, ranking end time)}
        self._results: dict[tuple[str, datetime], tuple[float, list[tuple[dict, float]], datetime]] = {}
        # one ranking is built at a time, so a second request for the same country waits and reuses it
        self._result_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        self._schedule_country_refresh()

    def cog_unload(self) -> None:
        if self._country_refresh_task and not self._country_refresh_task.done():
            self._country_refresh_task.cancel()

    def _countries_are_stale(self) -> bool:
        return (
            not self._countries
            or time.monotonic() - self._countries_fetched_at >= COUNTRY_CACHE_TTL
        )

    def _schedule_country_refresh(self) -> None:
        if (
            self._country_refresh_task is None
            or self._country_refresh_task.done()
        ):
            self._country_refresh_task = asyncio.create_task(
                self._refresh_countries()
            )

    async def _refresh_countries(self) -> list[dict]:
        try:
            async with self._country_lock:
                if not self._countries_are_stale():
                    return self._countries

                countries = await warera.countries.get_all()
                if countries:
                    self._countries = countries
                    self._countries_fetched_at = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Failed to refresh countries")

        return self._countries

    async def _get_countries(self) -> list[dict]:
        if not self._countries_are_stale():
            return self._countries
        if self._country_refresh_task and not self._country_refresh_task.done():
            return await self._country_refresh_task
        return await self._refresh_countries()

    async def _get_donation_total(
        self,
        user: dict,
        semaphore: asyncio.Semaphore,
        start: datetime,
        end: datetime,
        failed: set[str] | None = None,
    ) -> tuple[str | None, float]:
        """The user's donations between `start` and `end`, counted as 0.0 when they could not be read.

        Args:
            user: A citizen object from users.get_by_country.
            semaphore: Limits how many citizens are read at once.
            start: Start of the counted window (the week start).
            end: End of the counted window.
            failed: When given, the user's id is added to it if the read failed (an exception or no
                first page), so the caller can tell a failed read from a real zero.

        Returns:
            (user id, total); (None, 0.0) for an object without an id.
        """
        user_id = user.get("_id") or user.get("userId") or user.get("id")
        if not user_id:
            return None, 0.0

        try:
            async with semaphore:
                # transactions before the week started are never counted, so paging stops there
                transactions = await warera.market.get_user_transactions(
                    user_id,
                    "donation",
                    created_after=start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                )
        except Exception:
            logger.exception("Failed to fetch donations for user %s", user_id)
            if failed is not None:
                failed.add(user_id)
            return user_id, 0.0
        if transactions is None and failed is not None:
            failed.add(user_id)

        return user_id, _weekly_donation_total(
            user_id,
            transactions or [],
            start,
            end,
        )

    @app_commands.command(
        name="top_user_weekly_donations",
        description="Show the top 10 player donors from a country this week.",
    )
    @app_commands.describe(
        country="Country to rank (choose one from autocomplete)."
    )
    async def top_user_weekly_donations(
        self,
        interaction: discord.Interaction,
        country: str,
    ) -> None:
        await interaction.response.defer(thinking=True)
        tr = await get_translator(interaction.guild_id)

        countries = await self._get_countries()
        if not countries:
            await interaction.followup.send(
                tr("common.country_list_unavailable"),
                ephemeral=True,
            )
            return

        selected_country = _find_country(countries, country)
        if selected_country is None:
            await interaction.followup.send(
                tr("common.country_not_found_autocomplete", country=country),
                ephemeral=True,
            )
            return

        start = _week_start(datetime.now(timezone.utc))
        ranking = await self._ranking(selected_country["_id"], start)
        if ranking is None:
            await interaction.followup.send(
                tr("weekly_donations.citizens_unavailable"),
                ephemeral=True,
            )
            return
        resolved_donors, now = ranking

        embed = _build_embed(
            selected_country["name"],
            resolved_donors,
            start,
            now,
            tr,
        )
        await interaction.followup.send(embed=embed)

    async def _ranking(
        self,
        country_id: str,
        start: datetime,
    ) -> tuple[list[tuple[dict, float]], datetime] | None:
        """The country's top donors since `start` and the time the ranking was read up to.

        A ranking read less than RESULT_CACHE_TTL seconds ago for the same country and week is reused,
        because it costs one transaction listing per citizen. A ranking with any citizen whose
        transactions failed to load is returned but not cached. Rankings are built one at a time under
        a lock (which also keeps two builds from competing for the rate limit), so concurrent requests
        for one country share a single read; a cached ranking is returned without waiting for the lock.

        Args:
            country_id: The country whose citizens are ranked.
            start: The start of the game week (Monday 00:00 UTC).

        Returns:
            (donors, end): up to TOP_LIMIT (user, total) pairs, best first, and the end of the counted
            window (shown in the footer). None when the citizen list could not be read; that is not cached.
        """
        key = (country_id, start)
        cached = self._fresh_result(key)
        if cached:
            return cached
        async with self._result_lock:
            # another request may have built it while this one waited for the lock
            cached = self._fresh_result(key)
            if cached:
                return cached

            users = await warera.users.get_by_country(country_id)
            if users is None:
                return None

            now = datetime.now(timezone.utc)
            semaphore = asyncio.Semaphore(TRANSACTION_CONCURRENCY)
            failed: set[str] = set()
            results = await asyncio.gather(
                *(
                    self._get_donation_total(
                        user,
                        semaphore,
                        start,
                        now,
                        failed,
                    )
                    for user in users
                )
            )
            totals = {
                user_id: total
                for user_id, total in results
                if user_id is not None
            }

            donors = _top_donors(users, totals)
            donor_ids = [user.get("_id") or user.get("userId") or user.get("id") for user, _ in donors]
            resolved_users = await warera.users.get_many(donor_ids)
            resolved_donors = [
                (resolved_users.get(user_id) or user, total)
                for (user, total), user_id in zip(donors, donor_ids)
            ]

            fetched_at = time.monotonic()
            # drop expired rankings (other countries, past weeks) so the cache never grows unbounded
            self._results = {
                k: v for k, v in self._results.items() if fetched_at - v[0] < RESULT_CACHE_TTL
            }
            # an incomplete ranking (some citizens counted as 0 after a failed read) is shown once, never reused
            if not failed:
                self._results[key] = (fetched_at, resolved_donors, now)
            return resolved_donors, now

    def _fresh_result(self, key: tuple[str, datetime]) -> tuple[list[tuple[dict, float]], datetime] | None:
        """The cached (donors, end) for `key` if it was read less than RESULT_CACHE_TTL seconds ago, else None."""
        cached = self._results.get(key)
        if cached and time.monotonic() - cached[0] < RESULT_CACHE_TTL:
            return cached[1], cached[2]
        return None

    @top_user_weekly_donations.autocomplete("country")
    async def country_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if self._countries_are_stale():
            self._schedule_country_refresh()
        return _country_choices(self._countries, current)


async def setup(bot: commands.Bot):
    await bot.add_cog(TopUserWeeklyDonations(bot))

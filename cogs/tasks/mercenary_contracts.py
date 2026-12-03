import logging
import time
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks
from cogs.tasks.military_unit_contract_monitor import format_amount, parse_iso
from utils.api import warera
from utils.db import init_db
from utils.i18n import get_translator
from config import config

logger = logging.getLogger(__name__)

# how often the mercenary auction monitor runs (minutes)
MERCENARY_MONITOR_INTERVAL_MINUTES = 1
# how often auctions past their expiresAt are checked for a winning MU (seconds)
AUCTION_OUTCOME_INTERVAL_SECONDS = 15
# an auction with no winner this long after its expiresAt, or after it was last seen active if that is later
# (expired without bids, cancelled), is dropped silently;
# a bid in the auction's last minute moves expiresAt, and the monitor refreshes it every minute
AUCTION_OUTCOME_DEADLINE = timedelta(minutes=5)
# ids of announced winners are kept this long so an auction is never announced twice
NOTIFIED_RETENTION_SECONDS = 60 * 60

class MercenaryContractsJob(commands.Cog):
    """Announces mercenary contract auctions in the contracts channel, then the MU that wins each one.

    State lives in memory only: after a restart, auctions already active are recorded without a post
    (their winners are still announced), and auctions that ended while the bot was down get no notice.
    """

    def __init__(self, bot: commands.Bot):
        # track displayed mercenary auctions: auction_id -> token (updatedAt/currentPayout)
        self.displayed_auctions: dict = {}
        # auctions active at the first successful run after a restart are recorded without posting
        self._seeded = False
        # auctions waiting for their outcome: auction_id -> {"expires_at", "created_at", "message_id"}
        self._pending_outcomes: dict[str, dict] = {}
        # auctions whose winner was announced: auction_id -> time.monotonic() of the announcement
        self._notified: dict[str, float] = {}
        self.bot = bot
        try:
            init_db()
        except Exception:
            pass
        self.mercenary_monitor.start()
        self.auction_outcomes.start()

    def cog_unload(self):
        """Stop both loops when the cog is unloaded."""
        self.mercenary_monitor.cancel()
        self.auction_outcomes.cancel()

    def _track_outcome(self, auction: dict):
        """Wait for the outcome of an active auction, or refresh the expiresAt of one already waiting.

        A bid in an auction's last minute moves its expiresAt, so every monitor run refreshes it. Entries
        leave only through `auction_outcomes` (winner announced or deadline passed), never because one
        monitor fetch missed the auction, so a partial auction list cannot cause a second announcement.

        Args:
            auction: An active auction from ``mercenaryContractAuction.getPaginatedAuctions``.
        """
        auction_id = str(auction.get('_id') or '')
        expires_at = parse_iso(auction.get('expiresAt'))
        if not auction_id or expires_at is None or auction_id in self._notified:
            return
        entry = self._pending_outcomes.setdefault(auction_id, {'message_id': None})
        entry['expires_at'] = expires_at
        entry['created_at'] = auction.get('createdAt')
        # the outcome deadline counts from the later of expiresAt and the last time the auction was seen active
        entry['seen_active_at'] = datetime.now(timezone.utc)

    @tasks.loop(minutes=MERCENARY_MONITOR_INTERVAL_MINUTES)
    async def mercenary_monitor(self):
        """Checks active mercenary contract auctions and posts new/changed ones.

        Message format: "<country_name> posted a <initialPerK>/<budget> contract for <forCountrySide> side."

        The first run that fetches the auctions after a restart only records the active ones,
        so auctions posted before the restart are not posted again. Every active auction, those
        included, is handed to `auction_outcomes`, which announces the MU that wins it.
        """
        guild = self.bot.get_guild(config['guild'])
        if guild is None:
            return

        try:
            auctions = await warera.contracts.get_active_auctions()
        except Exception:
            auctions = None

        if not auctions:
            return

        # every active auction, the restart seed included, waits for its outcome (see auction_outcomes)
        for a in auctions:
            if a.get('status') == 'active':
                self._track_outcome(a)

        if not self._seeded:
            # same token the posting loop below records
            for a in auctions:
                if a.get('_id') and a.get('status') == 'active':
                    self.displayed_auctions[a['_id']] = a.get('updatedAt') or a.get('createdAt') or a.get('currentPayout')
            self._seeded = True
            return

        channel = guild.get_channel(config.get('channels', {}).get('contracts')) if guild else None
        if channel is None:
            return
        tr = await get_translator(guild)

        # simple cache for country names, filled with one batched request for the auctions posted below
        country_cache: dict = {}
        to_post = [
            a for a in auctions
            if a.get('_id') and a.get('status') == 'active'
            and self.displayed_auctions.get(a.get('_id')) != (a.get('updatedAt') or a.get('createdAt') or a.get('currentPayout'))
        ]
        country_ids = [cid for cid in (a.get('country') or a.get('forCountry') for a in to_post) if cid]
        countries = await warera.countries.get_many(country_ids)
        for cid in country_ids:
            cobj = countries.get(cid)
            country_cache[cid] = cobj.get('name') if isinstance(cobj, dict) else str(cid)
        async def resolve_country(cid):
            if not cid:
                return tr('common.unknown')
            if cid in country_cache:
                return country_cache[cid]
            try:
                cobj = await warera.countries.get(cid)
            except Exception:
                cobj = None
            name = cobj.get('name') if isinstance(cobj, dict) else str(cid)
            country_cache[cid] = name
            return name

        seen_ids = set()
        for a in auctions:
            aid = a.get('_id')
            if not aid:
                continue
            seen_ids.add(aid)

            status = a.get('status')
            # only post active auctions
            if status != 'active':
                continue

            # token to detect changes (prefer updatedAt, fallback to createdAt or currentPayout)
            token = a.get('updatedAt') or a.get('createdAt') or a.get('currentPayout')
            prev = self.displayed_auctions.get(aid)
            if prev == token:
                continue

            country_name = await resolve_country(a.get('country') or a.get('forCountry'))
            initial = a.get('initialPerK')
            budget = a.get('budget')
            side = a.get('forCountrySide') or a.get('forCountrySide')
            battle_link = f"https://app.warera.io/battle/{a.get('battle')}"
            side_name = tr(f'common.side.{side}') if side in ('attacker', 'defender') else side
            text = tr(
                'mercenary_contracts.posted',
                country=country_name,
                initial=initial,
                budget=budget,
                side=side_name,
                link=battle_link,
            )
            try:
                sent = await channel.send(text)
                # the outcome notice replies to the auction's latest post
                if aid in self._pending_outcomes:
                    self._pending_outcomes[aid]['message_id'] = sent.id
                await sent.edit(suppress=True)
            except Exception:
                pass

            # record token
            self.displayed_auctions[aid] = token

        # prune auctions that are no longer active
        to_prune = [k for k in list(self.displayed_auctions.keys()) if k not in seen_ids]
        for k in to_prune:
            try:
                del self.displayed_auctions[k]
            except Exception:
                pass

    @mercenary_monitor.before_loop
    async def before_mercenary_monitor(self):
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=AUCTION_OUTCOME_INTERVAL_SECONDS)
    async def auction_outcomes(self):
        """Announce which MU took each tracked auction once its expiresAt has passed.

        The auctions past their expiresAt are looked up among the won contracts in one paged call
        (`warera.contracts.get_won_since`, from the oldest one's createdAt). A won one is announced in the
        contracts channel, as a reply to the auction's latest post when the bot made one this session.
        An auction still not won `AUCTION_OUTCOME_DEADLINE` after its expiresAt, or after the monitor last
        saw it active if that is later (no bids, cancelled), is dropped without a notice. A failed fetch,
        MU lookup or post is retried at the next run.
        """
        now = datetime.now(timezone.utc)
        retention_start = time.monotonic() - NOTIFIED_RETENTION_SECONDS
        for auction_id, notified_at in list(self._notified.items()):
            if notified_at < retention_start:
                del self._notified[auction_id]

        due = {aid: entry for aid, entry in self._pending_outcomes.items() if entry['expires_at'] <= now}
        if not due:
            return
        for aid, entry in list(due.items()):
            if now - max(entry['expires_at'], entry['seen_active_at']) > AUCTION_OUTCOME_DEADLINE:
                logger.debug("Auction %s ended without a winner", aid)
                self._pending_outcomes.pop(aid, None)
                del due[aid]
        if not due:
            return

        guild = self.bot.get_guild(config['guild'])
        channel = guild.get_channel(config.get('channels', {}).get('contracts')) if guild else None
        if channel is None:
            return

        created = [str(entry['created_at']) for entry in due.values() if entry.get('created_at')]
        created_after = min(created) if created else (now - AUCTION_OUTCOME_DEADLINE - timedelta(hours=1)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z")
        won = await warera.contracts.get_won_since(created_after)
        if won is None:
            return
        won_now = [contract for contract in won if str(contract.get('_id') or '') in due and contract.get('currentWinner')]
        if not won_now:
            return

        tr = await get_translator(guild)
        mus = await warera.mus.get_many(list({str(contract['currentWinner']) for contract in won_now}))
        country_ids = list({str(cid) for cid in (c.get('country') or c.get('forCountry') for c in won_now) if cid})
        countries = await warera.countries.get_many(country_ids)
        unknown = tr('common.unknown')

        # oldest first so the channel reads chronologically
        for contract in reversed(won_now):
            aid = str(contract['_id'])
            if aid not in self._pending_outcomes:
                continue  # already announced earlier in this run
            mu = mus.get(str(contract['currentWinner']))
            if not isinstance(mu, dict) or not mu.get('name'):
                # a failed MU lookup is retried at the next run rather than announcing an unknown winner
                continue
            country = countries.get(str(contract.get('country') or contract.get('forCountry') or ''))
            side = contract.get('forCountrySide')
            text = tr(
                'mercenary_contracts.won',
                mu=mu['name'],
                country=country.get('name') if isinstance(country, dict) and country.get('name') else unknown,
                per_k=format_amount(contract.get('currentPerK'), unknown),
                payout=format_amount(contract.get('currentPayout'), unknown),
                side=tr(f'common.side.{side}') if side in ('attacker', 'defender') else (side or unknown),
                link=f"https://app.warera.io/battle/{contract.get('battle')}",
            )
            message_id = due[aid].get('message_id')
            reference = (discord.MessageReference(message_id=message_id, channel_id=channel.id, fail_if_not_exists=False)
                         if message_id else None)
            try:
                await channel.send(text, reference=reference, mention_author=False, suppress_embeds=True,
                                   allowed_mentions=discord.AllowedMentions.none())
            except discord.DiscordException:
                logger.exception("Failed to announce the winner of auction %s", aid)
                continue
            self._pending_outcomes.pop(aid, None)
            self._notified[aid] = time.monotonic()

    @auction_outcomes.before_loop
    async def before_auction_outcomes(self):
        """Wait until the bot is connected before the first outcome check."""
        await self.bot.wait_until_ready()

async def setup(bot: commands.Bot):
    await bot.add_cog(MercenaryContractsJob(bot))
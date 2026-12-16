"""Players: lookups by id and by username, country listings and equipment."""
from warera.endpoints.base import Endpoint, guarded


def _quoted(username):
    """The search text that asks search.searchAnything for `username` as an exact phrase.

    A plain search is fuzzy and returns at most 5 users, so a short name is often crowded out by
    longer names containing it ("Tert" returned 5 others, not Tert). Quoted, every one of 257
    linked server members was found, most as the only result [observed 2026-10-24; not in the spec].
    """
    return f'"{username}"'


class UsersAPI(Endpoint):
    """`user.*`, `search.searchAnything`, `inventory.fetchCurrentEquipment` and `league.getUserLeague`.

    `username_ids` maps every username resolved by an exact match to its user id, for the life of the
    process. find_by_name and find_many_by_name re-check the fetched username and drop an entry whose
    player has since renamed; ids_by_name fetches nothing, so it trusts the entry as is.
    """

    def __init__(self, client):
        """Bind to `client` with an empty username cache."""
        super().__init__(client)
        self.username_ids = {}

    @guarded()
    async def get(self, user_id):
        """The user.getUserLite object of `user_id`, or None.

        Since v0.28.1 (2026-11-07) lite has no `skills`, `skillsExpiration` or `equipment`; use
        get_full() when the caller reads skills, bars or the attack breakdown.
        """
        return await self._get('user.getUserLite', {'userId': user_id})

    @guarded()
    async def get_full(self, user_id):
        """The user.getUserById object of `user_id` (lite fields plus skills, stats, region), or None."""
        return await self._get('user.getUserById', {'userId': user_id})

    @guarded(dict)
    async def get_many(self, user_ids):
        """Batched user.getUserLite: {userId: user} for the ids that resolved.

        No `skills` since v0.28.1 (see get()); use get_full_many() when the caller reads them.
        """
        return await self._get_keyed('user.getUserLite', user_ids, lambda uid: {'userId': uid})

    @guarded(dict)
    async def get_full_many(self, user_ids):
        """Batched user.getUserById: {userId: user} for the ids that resolved.

        Same request cost as get_many. The full user carries every getUserLite field (40 of 40 users,
        subkeys included [observed 2026-11-07]) plus skills, skillsExpiration, equipment, stats.wealth,
        region and location. Since v0.28.1 (2026-11-07) it is the official way to read skills.
        """
        return await self._get_keyed('user.getUserById', user_ids, lambda uid: {'userId': uid})

    # league.getUserLeague is not in the public OpenAPI spec (0.17.4-beta); the community explorer documents
    # it (v0.28.2 player league), and it may change without notice.
    @guarded(dict)
    async def get_leagues(self, user_ids):
        """Batched league.getUserLeague: {userId: league board} of the current week for the ids that resolved.

        A board is {yearWeek, weekEndsAt, league, me {points, rank}, rows [{user, rank, points, isEligible}],
        placeRewards [{money, case1, case2, hasBadge} or None]}; `rows` are the ~10 players of the group, so
        one board answers for all of them [observed 2026-11-16].
        """
        return await self._get_keyed('league.getUserLeague', user_ids, lambda uid: {'userId': uid})

    @guarded(dict)
    async def get_equipment_many(self, user_ids):
        """Batched inventory.fetchCurrentEquipment: {userId: equipment} for the ids that resolved.

        Equipment maps slots (weapon, helmet, chest, pants, boots, gloves) to items with code, state and
        maxState, and `ammo` to the ammo code. A player with nothing equipped returns {}, so is missing.
        """
        return await self._get_keyed('inventory.fetchCurrentEquipment', user_ids, lambda uid: {'userId': uid})

    @guarded()
    async def get_by_country(self, country_id):
        """Every user.getUsersByCountry item of `country_id` (all pages), or None if the first page fails.

        A later page that fails ends the list early. Not a full citizen directory: it missed a
        Romanian citizen [observed 2026-10-24].
        """
        return await self._collect('user.getUsersByCountry', {'limit': 100, 'countryId': country_id}, partial=True)

    @guarded()
    async def find_by_name(self, username, full=False):
        """The user whose username is exactly `username`, or None.

        Searches the quoted name first and falls back to the plain name if that finds no exact match.
        A cached id is fetched first; if that player now has another username, the entry is dropped
        and the name is searched again. A cached id whose fetch fails gives None without a search.

        Args:
            username: The exact in-game username.
            full: Fetch the user with user.getUserById (adds skills, stats) instead of getUserLite.
                Needed whenever the caller reads skills, since lite lost them in v0.28.1.
        """
        if username in self.username_ids:
            fetch_one = self.get_full if full else self.get
            user = await fetch_one(self.username_ids[username])
            if user is None or user.get('username') == username:
                return user
            # Renamed since it was cached: the old name may now belong to another player or to no one
            self.username_ids.pop(username, None)
        fetch_many = self.get_full_many if full else self.get_many
        for search_text in (_quoted(username), username):
            search = await self._get('search.searchAnything', {'searchText': search_text})
            if not search or search.get('hasData') is False:
                continue
            user_ids = search.get('userIds') or []
            candidates = await fetch_many(user_ids)
            for user_id in user_ids:
                user = candidates.get(user_id)
                if user is not None and user.get('username') == username:
                    self.username_ids[username] = user.get('_id')
                    return user
        return None

    @guarded(dict)
    async def find_many_by_name(self, usernames, full=False):
        """Batched find_by_name(): {username: user} for the usernames that resolved.

        Like find_by_name, a cached id counts only while its player still has that username; a renamed
        player's entry is dropped and the name searched again, and a cached id whose fetch fails is
        left out without a search. `full` fetches the users with user.getUserById (skills included)
        instead of getUserLite, cached ids too.
        """
        names = list(dict.fromkeys(usernames))
        cached = {name: self.username_ids[name] for name in names if name in self.username_ids}
        fetch_many = self.get_full_many if full else self.get_many
        users_by_id = await fetch_many(cached.values())
        found = {}
        stale = set()
        for name, uid in cached.items():
            user = users_by_id.get(uid)
            if user is None:
                continue
            if user.get('username') == name:
                found[name] = user
            else:
                # Renamed since it was cached: the old name may now belong to another player or to no one
                self.username_ids.pop(name, None)
                stale.add(name)
        missing = [name for name in names if name not in cached or name in stale]
        if missing:
            found.update(await self._search_names(missing, full=full))
        return found

    @guarded(dict)
    async def ids_by_name(self, usernames):
        """{username: userId}; cached names cost no request, only the rest are searched."""
        names = list(dict.fromkeys(usernames))
        found = {name: self.username_ids[name] for name in names if name in self.username_ids}
        missing = [name for name in names if name not in found]
        if missing:
            for name, user in (await self._search_names(missing)).items():
                found[name] = user.get('_id')
        return found

    async def _search_names(self, usernames, full=False):
        """Resolve usernames with batched search + user fetch; exact matches go into `username_ids`.

        Names are searched quoted first (see _quoted); only the names that found no exact match are
        searched again plain. The candidates are fetched with getUserById when `full`, else getUserLite.
        """
        fetch_many = self.get_full_many if full else self.get_many
        names = list(dict.fromkeys(usernames))
        found = {}
        for search_text in (_quoted, lambda name: name):
            missing = [name for name in names if name not in found]
            if not missing:
                break
            searches = await self._get_keyed('search.searchAnything', missing,
                                             lambda name, text=search_text: {'searchText': text(name)})
            candidate_ids = []
            for name in missing:
                search = searches.get(name)
                if search and search.get('hasData') is not False:
                    candidate_ids.extend(search.get('userIds') or [])
            candidates = await fetch_many(candidate_ids)
            by_username = {user.get('username'): user for user in candidates.values()}
            for name in missing:
                user = by_username.get(name)
                if user is not None:
                    self.username_ids[name] = user.get('_id')
                    found[name] = user
        return found

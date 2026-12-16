import os
import json
from typing import Optional, Dict, List
from config import config

import boto3
from boto3.dynamodb.conditions import Key, Attr
from botocore.exceptions import ClientError

# Table name overrides via environment (useful for staging/prod separation)
_USERS_TABLE_NAME = config.get("DYNAMO_USERS_TABLE", "warera-ro-discordbot_prod_users")
_DIPLOMACIES_TABLE_NAME = config.get("DYNAMO_DIPLOMACIES_TABLE", "warera-ro-discordbot_prod_diplomacies")
_NAPS_TABLE_NAME = config.get("DYNAMO_NAPS_TABLE", "warera-ro-discordbot_prod_naps")
_GUILD_SETTINGS_TABLE_NAME = config.get("DYNAMO_GUILD_SETTINGS_TABLE", "warera-ro-discordbot_prod_guild_settings")
_JOB_SUBSCRIPTIONS_TABLE_NAME = config.get("DYNAMO_JOB_SUBSCRIPTIONS_TABLE", "warera-ro-discordbot_prod_job_subscriptions")
_CONTESTS_TABLE_NAME = config.get("DYNAMO_CONTESTS_TABLE", "warera-ro-discordbot_prod_contests")
_BOT_STATE_TABLE_NAME = config.get("DYNAMO_BOT_STATE_TABLE", "warera-ro-discordbot_prod_bot_state")

# Module-level cached resource to avoid re-creating sessions on every call
_resource = None

def _get_resource():
    global _resource
    if _resource is None:
        region = config.get("AWS_REGION") or "eu-west-1"
        _resource = boto3.resource(
            "dynamodb",
            region_name=region,
            aws_access_key_id=config.get("AWS_ACCESS_KEY_ID"),
            aws_secret_access_key=config.get("AWS_SECRET_ACCESS_KEY"),
            aws_session_token=config.get("AWS_SESSION_TOKEN"),
        )
    return _resource


def _users():
    return _get_resource().Table(_USERS_TABLE_NAME)


def _diplomacies():
    return _get_resource().Table(_DIPLOMACIES_TABLE_NAME)


def _naps():
    return _get_resource().Table(_NAPS_TABLE_NAME)


def _guild_settings():
    return _get_resource().Table(_GUILD_SETTINGS_TABLE_NAME)


def _job_subscriptions():
    return _get_resource().Table(_JOB_SUBSCRIPTIONS_TABLE_NAME)


def _contests():
    return _get_resource().Table(_CONTESTS_TABLE_NAME)


def _bot_state():
    return _get_resource().Table(_BOT_STATE_TABLE_NAME)


def _parse_diplomacy_list(raw) -> List:
    """Normalize a DynamoDB diplomacy value to a Python list."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return []
    return []


# ---------------------------------------------------------------------------
# Users CRUD
# ---------------------------------------------------------------------------

def save_user(
    discord_username: Optional[str],
    display_name: Optional[str],
    api_id: str,
    discord_id=None,
) -> None:
    """Insert or update a user record keyed by api_id."""
    if api_id is None:
        return

    update_parts: List[str] = []
    expr_names: Dict[str, str] = {}
    expr_values: Dict[str, str] = {}

    if discord_username is not None:
        update_parts.append("#du = :du")
        expr_names["#du"] = "discord_username"
        expr_values[":du"] = discord_username

    if display_name is not None:
        update_parts.append("#dn = :dn")
        expr_names["#dn"] = "display_name"
        expr_values[":dn"] = display_name

    if discord_id is not None:
        update_parts.append("#di = :di")
        expr_names["#di"] = "discord_id"
        expr_values[":di"] = str(discord_id)

    if not update_parts:
        # Ensure the item exists with just the primary key
        _users().put_item(Item={"api_id": api_id}, ConditionExpression="attribute_not_exists(api_id)")
        return

    _users().update_item(
        Key={"api_id": api_id},
        UpdateExpression="SET " + ", ".join(update_parts),
        ExpressionAttributeNames=expr_names,
        ExpressionAttributeValues=expr_values,
    )


def find_api_id_by_discord_id(discord_id) -> Optional[str]:
    """Scan users table for a matching discord_id (no GSI required).

    Returns the api_id of the first match in scan order, or None. A scan page stops at 1 MB
    before the filter is applied, so pages are followed until a match is found.
    """
    kwargs = {
        "FilterExpression": Attr("discord_id").eq(str(discord_id)),
        "ProjectionExpression": "api_id",
    }
    while True:
        resp = _users().scan(**kwargs)
        items = resp.get("Items", [])
        if items:
            return items[0]["api_id"]
        if "LastEvaluatedKey" not in resp:
            return None
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def get_api_ids_by_discord_id() -> Dict[str, str]:
    """Map every stored discord_id to its api_id with one paginated scan of the users table.

    When several records share a discord_id, the first one in scan order wins, which is the
    record find_api_id_by_discord_id returns for that id.
    """
    kwargs = {
        "FilterExpression": Attr("discord_id").exists(),
        "ProjectionExpression": "api_id, discord_id",
    }
    out: Dict[str, str] = {}
    while True:
        resp = _users().scan(**kwargs)
        for item in resp.get("Items", []):
            discord_id = item.get("discord_id")
            # find_api_id_by_discord_id only matches string values
            if isinstance(discord_id, str):
                out.setdefault(discord_id, item["api_id"])
        if "LastEvaluatedKey" not in resp:
            return out
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def find_api_id_by_display_name(display_name: str) -> Optional[str]:
    resp = _users().query(
        IndexName="display_name-index",
        KeyConditionExpression=Key("display_name").eq(display_name),
        ProjectionExpression="api_id",
        Limit=1,
    )
    items = resp.get("Items", [])
    return items[0]["api_id"] if items else None


def find_api_id_by_discord_username(discord_username: str) -> Optional[str]:
    resp = _users().query(
        IndexName="discord_username-index",
        KeyConditionExpression=Key("discord_username").eq(discord_username),
        ProjectionExpression="api_id",
        Limit=1,
    )
    items = resp.get("Items", [])
    return items[0]["api_id"] if items else None


def get_record_by_api_id(api_id: str) -> Optional[Dict]:
    resp = _users().get_item(Key={"api_id": api_id})
    item = resp.get("Item")
    if not item:
        return None
    return {
        "discord_username": item.get("discord_username"),
        "display_name": item.get("display_name"),
        "api_id": item["api_id"],
        "discord_id": item.get("discord_id"),
    }


# ---------------------------------------------------------------------------
# Diplomacies CRUD
# ---------------------------------------------------------------------------

def get_all_diplomacies() -> Dict[str, Dict]:
    """Return a mapping of country_name -> record dict for all diplomacies."""
    resp = _diplomacies().scan()
    out: Dict[str, Dict] = {}
    for item in resp.get("Items", []):
        country = item["country_name"]
        out[country] = {
            "status": item.get("status"),
            "description": item.get("description"),
            "diplomacy": _parse_diplomacy_list(item.get("diplomacy")),
        }
    return out


def get_diplomacy(country_name: str) -> Optional[Dict]:
    resp = _diplomacies().get_item(Key={"country_name": country_name})
    item = resp.get("Item")
    if not item:
        return None
    return {
        "country_name": item["country_name"],
        "status": item.get("status"),
        "description": item.get("description"),
        "diplomacy": _parse_diplomacy_list(item.get("diplomacy")),
    }


def update_diplomacy(
    country_name: str,
    status: Optional[str] = None,
    description: Optional[str] = None,
) -> None:
    """Insert or update a diplomacy record, creating it if it does not exist."""
    update_parts: List[str] = [
        "#dp = if_not_exists(#dp, :empty_list)",
    ]
    expr_names: Dict[str, str] = {"#dp": "diplomacy"}
    expr_values: Dict = {":empty_list": []}

    if status is not None:
        update_parts.append("#s = :s")
        expr_names["#s"] = "status"
        expr_values[":s"] = status

    if description is not None:
        update_parts.append("#d = :d")
        expr_names["#d"] = "description"
        expr_values[":d"] = description

    _diplomacies().update_item(
        Key={"country_name": country_name},
        UpdateExpression="SET " + ", ".join(update_parts),
        ExpressionAttributeNames=expr_names,
        ExpressionAttributeValues=expr_values,
    )


def add_diplomacy_entry(country_name: str, info: str, entry_date: str) -> None:
    """Append an entry to a country's diplomacy list, creating the record if needed."""
    entry = {"text": info, "date": entry_date}
    _diplomacies().update_item(
        Key={"country_name": country_name},
        UpdateExpression="SET #dp = list_append(if_not_exists(#dp, :empty_list), :entry)",
        ExpressionAttributeNames={"#dp": "diplomacy"},
        ExpressionAttributeValues={":entry": [entry], ":empty_list": []},
    )


def remove_diplomacy_entry(country_name: str, position: int) -> bool:
    """Remove entry at 1-based position from the diplomacy list. Returns True if removed."""
    resp = _diplomacies().get_item(Key={"country_name": country_name})
    item = resp.get("Item")
    if not item:
        return False

    entries = _parse_diplomacy_list(item.get("diplomacy"))
    idx = position - 1
    if idx < 0 or idx >= len(entries):
        return False

    entries.pop(idx)

    _diplomacies().update_item(
        Key={"country_name": country_name},
        UpdateExpression="SET #dp = :dp",
        ExpressionAttributeNames={"#dp": "diplomacy"},
        ExpressionAttributeValues={":dp": entries},
    )
    return True


def delete_diplomacy(country_name: str) -> bool:
    """Delete the diplomacy record for a country. Returns True if a row was deleted."""
    resp = _diplomacies().delete_item(
        Key={"country_name": country_name},
        ReturnValues="ALL_OLD",
    )
    return bool(resp.get("Attributes"))


# ---------------------------------------------------------------------------
# NAPs CRUD
# ---------------------------------------------------------------------------

def _nap_pair_key(country_a_id: str, country_b_id: str) -> str:
    return ":".join(sorted([str(country_a_id), str(country_b_id)]))


def get_all_naps() -> List[Dict]:
    resp = _naps().scan()
    return sorted(
        resp.get("Items", []),
        key=lambda item: (
            str(item.get("country_a_name", "")).lower(),
            str(item.get("country_b_name", "")).lower(),
        ),
    )


def add_nap(country_a: Dict, country_b: Dict, created_at: Optional[str] = None) -> bool:
    country_a_id = str(country_a["_id"])
    country_b_id = str(country_b["_id"])
    pair_key = _nap_pair_key(country_a_id, country_b_id)
    try:
        _naps().put_item(
            Item={
                "pair_key": pair_key,
                "country_a_id": country_a_id,
                "country_a_name": str(country_a["name"]),
                "country_b_id": country_b_id,
                "country_b_name": str(country_b["name"]),
                "created_at": created_at,
            },
            ConditionExpression="attribute_not_exists(pair_key)",
        )
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def remove_nap(country_a_id: str, country_b_id: str) -> bool:
    pair_key = _nap_pair_key(country_a_id, country_b_id)
    resp = _naps().delete_item(Key={"pair_key": pair_key}, ReturnValues="ALL_OLD")
    return bool(resp.get("Attributes"))


# ---------------------------------------------------------------------------
# Guild settings
# ---------------------------------------------------------------------------

def get_guild_language(guild_id) -> Optional[str]:
    resp = _guild_settings().get_item(
        Key={"guild_id": str(guild_id)},
        ProjectionExpression="#l",
        ExpressionAttributeNames={"#l": "language"},
    )
    item = resp.get("Item")
    return item.get("language") if item else None


def set_guild_language(guild_id, language: str) -> None:
    _guild_settings().update_item(
        Key={"guild_id": str(guild_id)},
        UpdateExpression="SET #l = :l",
        ExpressionAttributeNames={"#l": "language"},
        ExpressionAttributeValues={":l": language},
    )


def get_disabled_events(guild_id) -> list[str]:
    """The event names turned off for a guild with /toggle_event; empty when none were stored."""
    resp = _guild_settings().get_item(
        Key={"guild_id": str(guild_id)},
        ProjectionExpression="#e",
        ExpressionAttributeNames={"#e": "disabled_events"},
    )
    item = resp.get("Item")
    return list(item.get("disabled_events") or []) if item else []


def set_disabled_events(guild_id, events: list[str]) -> None:
    """Replace the event names turned off for a guild.

    Stored as a list attribute, not a string set: DynamoDB rejects an empty set, and an empty list is
    how every event is turned back on.
    """
    _guild_settings().update_item(
        Key={"guild_id": str(guild_id)},
        UpdateExpression="SET #e = :e",
        ExpressionAttributeNames={"#e": "disabled_events"},
        ExpressionAttributeValues={":e": sorted(events)},
    )


# ---------------------------------------------------------------------------
# Job subscriptions  (hash key: subscription = "<job>:<target_id>", range key: discord_id)
# ---------------------------------------------------------------------------

def _subscription_key(job: str, target_id: str) -> str:
    return f"{job}:{target_id}"


def _subscription_record(item: Dict) -> Dict:
    return {
        "job": item.get("job"),
        "target_id": item.get("target_id"),
        "discord_id": item.get("discord_id"),
        "api_id": item.get("api_id"),
        "created_at": item.get("created_at"),
    }


def add_job_subscription(job: str, target_id: str, discord_id, api_id: Optional[str], created_at: Optional[str] = None) -> bool:
    try:
        _job_subscriptions().put_item(
            Item={
                "subscription": _subscription_key(job, target_id),
                "discord_id": str(discord_id),
                "job": job,
                "target_id": str(target_id),
                "api_id": api_id,
                "created_at": created_at,
            },
            ConditionExpression="attribute_not_exists(discord_id)",
        )
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def remove_job_subscription(job: str, target_id: str, discord_id) -> bool:
    resp = _job_subscriptions().delete_item(
        Key={"subscription": _subscription_key(job, target_id), "discord_id": str(discord_id)},
        ReturnValues="ALL_OLD",
    )
    return bool(resp.get("Attributes"))


def get_job_subscribers(job: str, target_id: str) -> List[Dict]:
    items: List[Dict] = []
    kwargs = {"KeyConditionExpression": Key("subscription").eq(_subscription_key(job, target_id))}
    while True:
        resp = _job_subscriptions().query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return [_subscription_record(item) for item in items]


def get_user_job_subscriptions(discord_id, job: Optional[str] = None) -> List[Dict]:
    resp = _job_subscriptions().query(
        IndexName="discord_id-index",
        KeyConditionExpression=Key("discord_id").eq(str(discord_id)),
    )
    records = [_subscription_record(item) for item in resp.get("Items", [])]
    return [r for r in records if job is None or r["job"] == job]


# ---------------------------------------------------------------------------
# Contests  (hash key: contest_id, range key: record_id; `data` is the record as a JSON string,
# which keeps floats out of DynamoDB's Decimal conversion). Contest records live in one index
# partition (utils.db.CONTEST_INDEX_ID), participants in the partition of their contest.
# ---------------------------------------------------------------------------

def save_contest_rows(rows: List[tuple]) -> None:
    """Put (overwrite) (contest_id, record_id, record) rows."""
    with _contests().batch_writer(overwrite_by_pkeys=["contest_id", "record_id"]) as batch:
        for contest_id, record_id, record in rows:
            batch.put_item(Item={"contest_id": contest_id, "record_id": record_id, "data": json.dumps(record)})


def _query_contest_items(contest_id: str, **kwargs) -> List[Dict]:
    items: List[Dict] = []
    kwargs["KeyConditionExpression"] = Key("contest_id").eq(contest_id)
    while True:
        resp = _contests().query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def get_contest_rows(contest_id: str) -> Dict[str, Dict]:
    """Every row of one partition, {record_id: record}."""
    return {item["record_id"]: json.loads(item["data"]) for item in _query_contest_items(contest_id)}


def get_contest_row(contest_id: str, record_id: str) -> Optional[Dict]:
    """One row's record, or None."""
    item = _contests().get_item(Key={"contest_id": contest_id, "record_id": record_id}).get("Item")
    return json.loads(item["data"]) if item else None


def delete_contest_rows(index_id: str, contest_id: str) -> None:
    """Delete a contest's index row and every participant row."""
    items = _query_contest_items(contest_id, ProjectionExpression="contest_id, record_id")
    with _contests().batch_writer() as batch:
        for item in items:
            batch.delete_item(Key={"contest_id": item["contest_id"], "record_id": item["record_id"]})
        batch.delete_item(Key={"contest_id": index_id, "record_id": contest_id})


# ---------------------------------------------------------------------------
# Bot state  (hash key: namespace, range key: record_id; `data` is the record as a JSON string,
# as for contests). See utils.db.get_state.
# ---------------------------------------------------------------------------

def get_state(namespace: str, record_id: str) -> Optional[Dict]:
    """One state record, or None."""
    item = _bot_state().get_item(Key={"namespace": namespace, "record_id": record_id}).get("Item")
    return json.loads(item["data"]) if item else None


def save_state(namespace: str, record_id: str, data: Dict, updated_at: str) -> None:
    """Put (overwrite) one state record with its ISO 8601 update time."""
    _bot_state().put_item(
        Item={"namespace": namespace, "record_id": record_id, "data": json.dumps(data), "updated_at": updated_at}
    )


def delete_state(namespace: str, record_id: str) -> None:
    """Delete one state record (no error when it is missing)."""
    _bot_state().delete_item(Key={"namespace": namespace, "record_id": record_id})


# ---------------------------------------------------------------------------
# Table provisioning
# ---------------------------------------------------------------------------

def ensure_tables(
    users_table: str = _USERS_TABLE_NAME,
    diplomacies_table: str = _DIPLOMACIES_TABLE_NAME,
    naps_table: str = _NAPS_TABLE_NAME,
    guild_settings_table: str = _GUILD_SETTINGS_TABLE_NAME,
    job_subscriptions_table: str = _JOB_SUBSCRIPTIONS_TABLE_NAME,
    contests_table: str = _CONTESTS_TABLE_NAME,
    bot_state_table: str = _BOT_STATE_TABLE_NAME,
    region: Optional[str] = None,
) -> bool:
    """Ensure the bot's tables (users, diplomacies, NAPs, guild settings, job subscriptions, contests, bot state) exist in DynamoDB.

    Returns True if at least one table was confirmed/created.
    Returns False if AWS credentials are missing.
    """
    access_key = config.get("AWS_ACCESS_KEY_ID")
    secret_key = config.get("AWS_SECRET_ACCESS_KEY")
    session_token = config.get("AWS_SESSION_TOKEN")
    region = region or config.get("AWS_REGION") or "eu-west-1"

    if not access_key or not secret_key:
        return False

    client = boto3.client(
        "dynamodb",
        region_name=region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        aws_session_token=session_token,
    )

    created_any = False

    # ------------------------------------------------------------------
    # Users table  (hash key: api_id)
    # GSIs: discord_username-index, display_name-index
    # discord_id lookups use Scan (field is sparse/optional)
    # ------------------------------------------------------------------
    try:
        client.describe_table(TableName=users_table)
        created_any = True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
        try:
            client.create_table(
                TableName=users_table,
                AttributeDefinitions=[
                    {"AttributeName": "api_id", "AttributeType": "S"},
                    {"AttributeName": "discord_username", "AttributeType": "S"},
                    {"AttributeName": "display_name", "AttributeType": "S"},
                ],
                KeySchema=[{"AttributeName": "api_id", "KeyType": "HASH"}],
                GlobalSecondaryIndexes=[
                    {
                        "IndexName": "discord_username-index",
                        "KeySchema": [{"AttributeName": "discord_username", "KeyType": "HASH"}],
                        "Projection": {"ProjectionType": "ALL"},
                    },
                    {
                        "IndexName": "display_name-index",
                        "KeySchema": [{"AttributeName": "display_name", "KeyType": "HASH"}],
                        "Projection": {"ProjectionType": "ALL"},
                    },
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            client.get_waiter("table_exists").wait(
                TableName=users_table, WaiterConfig={"Delay": 2, "MaxAttempts": 25}
            )
            created_any = True
        except ClientError as ce:
            if ce.response.get("Error", {}).get("Code") == "ResourceInUseException":
                created_any = True
            else:
                raise

    # ------------------------------------------------------------------
    # Diplomacies table  (hash key: country_name)
    # GSI: status-index  (sparse — items with no status won't be indexed)
    # ------------------------------------------------------------------
    try:
        client.describe_table(TableName=diplomacies_table)
        created_any = True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
        try:
            client.create_table(
                TableName=diplomacies_table,
                AttributeDefinitions=[
                    {"AttributeName": "country_name", "AttributeType": "S"},
                    {"AttributeName": "status", "AttributeType": "S"},
                ],
                KeySchema=[{"AttributeName": "country_name", "KeyType": "HASH"}],
                GlobalSecondaryIndexes=[
                    {
                        "IndexName": "status-index",
                        "KeySchema": [{"AttributeName": "status", "KeyType": "HASH"}],
                        "Projection": {"ProjectionType": "ALL"},
                    },
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            client.get_waiter("table_exists").wait(
                TableName=diplomacies_table, WaiterConfig={"Delay": 2, "MaxAttempts": 25}
            )
            created_any = True
        except ClientError as ce:
            if ce.response.get("Error", {}).get("Code") == "ResourceInUseException":
                created_any = True
            else:
                raise

    # ------------------------------------------------------------------
    # NAPs table  (hash key: pair_key)
    # ------------------------------------------------------------------
    try:
        client.describe_table(TableName=naps_table)
        created_any = True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
        try:
            client.create_table(
                TableName=naps_table,
                AttributeDefinitions=[
                    {"AttributeName": "pair_key", "AttributeType": "S"},
                ],
                KeySchema=[{"AttributeName": "pair_key", "KeyType": "HASH"}],
                BillingMode="PAY_PER_REQUEST",
            )
            client.get_waiter("table_exists").wait(
                TableName=naps_table, WaiterConfig={"Delay": 2, "MaxAttempts": 25}
            )
            created_any = True
        except ClientError as ce:
            if ce.response.get("Error", {}).get("Code") == "ResourceInUseException":
                created_any = True
            else:
                raise

    # ------------------------------------------------------------------
    # Guild settings table  (hash key: guild_id; attributes: language, disabled_events)
    # ------------------------------------------------------------------
    try:
        client.describe_table(TableName=guild_settings_table)
        created_any = True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
        try:
            client.create_table(
                TableName=guild_settings_table,
                AttributeDefinitions=[
                    {"AttributeName": "guild_id", "AttributeType": "S"},
                ],
                KeySchema=[{"AttributeName": "guild_id", "KeyType": "HASH"}],
                BillingMode="PAY_PER_REQUEST",
            )
            client.get_waiter("table_exists").wait(
                TableName=guild_settings_table, WaiterConfig={"Delay": 2, "MaxAttempts": 25}
            )
            created_any = True
        except ClientError as ce:
            if ce.response.get("Error", {}).get("Code") == "ResourceInUseException":
                created_any = True
            else:
                raise

    # ------------------------------------------------------------------
    # Job subscriptions table  (hash key: subscription "<job>:<target_id>", range key: discord_id)
    # GSI: discord_id-index (a member's own subscriptions)
    # ------------------------------------------------------------------
    try:
        client.describe_table(TableName=job_subscriptions_table)
        created_any = True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
        try:
            client.create_table(
                TableName=job_subscriptions_table,
                AttributeDefinitions=[
                    {"AttributeName": "subscription", "AttributeType": "S"},
                    {"AttributeName": "discord_id", "AttributeType": "S"},
                ],
                KeySchema=[
                    {"AttributeName": "subscription", "KeyType": "HASH"},
                    {"AttributeName": "discord_id", "KeyType": "RANGE"},
                ],
                GlobalSecondaryIndexes=[
                    {
                        "IndexName": "discord_id-index",
                        "KeySchema": [{"AttributeName": "discord_id", "KeyType": "HASH"}],
                        "Projection": {"ProjectionType": "ALL"},
                    },
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            client.get_waiter("table_exists").wait(
                TableName=job_subscriptions_table, WaiterConfig={"Delay": 2, "MaxAttempts": 25}
            )
            created_any = True
        except ClientError as ce:
            if ce.response.get("Error", {}).get("Code") == "ResourceInUseException":
                created_any = True
            else:
                raise

    # ------------------------------------------------------------------
    # Contests table  (hash key: contest_id, range key: record_id "meta" or a WarEra user id)
    # ------------------------------------------------------------------
    try:
        client.describe_table(TableName=contests_table)
        created_any = True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
        try:
            client.create_table(
                TableName=contests_table,
                AttributeDefinitions=[
                    {"AttributeName": "contest_id", "AttributeType": "S"},
                    {"AttributeName": "record_id", "AttributeType": "S"},
                ],
                KeySchema=[
                    {"AttributeName": "contest_id", "KeyType": "HASH"},
                    {"AttributeName": "record_id", "KeyType": "RANGE"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            client.get_waiter("table_exists").wait(
                TableName=contests_table, WaiterConfig={"Delay": 2, "MaxAttempts": 25}
            )
            created_any = True
        except ClientError as ce:
            if ce.response.get("Error", {}).get("Code") == "ResourceInUseException":
                created_any = True
            else:
                raise

    # ------------------------------------------------------------------
    # Bot state table  (hash key: namespace, range key: record_id)
    # ------------------------------------------------------------------
    try:
        client.describe_table(TableName=bot_state_table)
        created_any = True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
        try:
            client.create_table(
                TableName=bot_state_table,
                AttributeDefinitions=[
                    {"AttributeName": "namespace", "AttributeType": "S"},
                    {"AttributeName": "record_id", "AttributeType": "S"},
                ],
                KeySchema=[
                    {"AttributeName": "namespace", "KeyType": "HASH"},
                    {"AttributeName": "record_id", "KeyType": "RANGE"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            client.get_waiter("table_exists").wait(
                TableName=bot_state_table, WaiterConfig={"Delay": 2, "MaxAttempts": 25}
            )
            created_any = True
        except ClientError as ce:
            if ce.response.get("Error", {}).get("Code") == "ResourceInUseException":
                created_any = True
            else:
                raise

    return created_any

"""Load the bot configuration from config.json and secrets from the environment.

Running with ``--test`` (``python run.py --test``) loads config.test.json instead,
and utils.db then uses the local SQLite database in database/ instead of DynamoDB.

How often each background job runs is set in the config file's ``task_intervals``
section and read with task_interval() / task_interval_seconds(). A job that runs at a fixed
minute of every hour has a ``minutes_before_hour`` entry there instead, read with
task_minutes_before_hour().
"""

import json
import os
import sys
from pathlib import Path
from dotenv import load_dotenv

# config is imported by run.py and every cog, so the flag is read from argv here
TEST_MODE = "--test" in sys.argv
CONFIG_PATH = Path(__file__).parent / ("config.test.json" if TEST_MODE else "config.json")
load_dotenv(CONFIG_PATH.parent / ".env")

with open(CONFIG_PATH, "r") as f:
    config = json.load(f)

config["token"] = os.environ.get("DISCORD_TOKEN", "")
config["api"] = os.environ.get("WARERA_API_KEY", "")
config["AWS_ACCESS_KEY_ID"] = os.environ.get("AWS_ACCESS_KEY_ID", "")
config["AWS_SECRET_ACCESS_KEY"] = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
config["AWS_SESSION_TOKEN"] = os.environ.get("AWS_SESSION_TOKEN", "")
config["AWS_REGION"] = os.environ.get("AWS_REGION", "eu-west-1")
config["DYNAMO_USERS_TABLE"] = os.environ.get("DYNAMO_USERS_TABLE", "warera-ro-discordbot_prod_users")
config["DYNAMO_DIPLOMACIES_TABLE"] = os.environ.get("DYNAMO_DIPLOMACIES_TABLE", "warera-ro-discordbot_prod_diplomacies")
config["DYNAMO_NAPS_TABLE"] = os.environ.get("DYNAMO_NAPS_TABLE", "warera-ro-discordbot_prod_naps")
config["DYNAMO_GUILD_SETTINGS_TABLE"] = os.environ.get("DYNAMO_GUILD_SETTINGS_TABLE", "warera-ro-discordbot_prod_guild_settings")
config["DYNAMO_JOB_SUBSCRIPTIONS_TABLE"] = os.environ.get("DYNAMO_JOB_SUBSCRIPTIONS_TABLE", "warera-ro-discordbot_prod_job_subscriptions")
config["DYNAMO_CONTESTS_TABLE"] = os.environ.get("DYNAMO_CONTESTS_TABLE", "warera-ro-discordbot_prod_contests")

_INTERVAL_UNIT_SECONDS = {"seconds": 1, "minutes": 60, "hours": 3600}


def task_interval(job: str) -> dict[str, float]:
    """Return the ``tasks.loop`` keyword arguments for a background job, from ``task_intervals``.

    Each entry of the config file's ``task_intervals`` names exactly one unit and its value, e.g.
    ``"article_mention": {"minutes": 5}``, and is used as ``@tasks.loop(**task_interval("article_mention"))``.
    The keys are the loop names that /run_job lists. The value is read once, when the cog module is
    imported, so a change needs a bot restart. Entries of fixed-time jobs (``minutes_before_hour``) are
    read with task_minutes_before_hour() instead, and this function rejects them.

    Args:
        job: The job's key in ``task_intervals`` (the name of its ``tasks.loop`` function).

    Returns:
        A one-item dict mapping ``"seconds"``, ``"minutes"`` or ``"hours"`` to a positive number.

    Raises:
        KeyError: The config file has no ``task_intervals`` entry for ``job``.
        ValueError: The entry is not exactly one known unit with a positive number.
    """
    entry = config.get("task_intervals", {}).get(job)
    if entry is None:
        raise KeyError(f'{CONFIG_PATH.name} has no "task_intervals" entry for "{job}"')
    # a missing or extra unit, a typo in the unit, or a bool/string/zero value would make tasks.loop misbehave
    if not isinstance(entry, dict) or len(entry) != 1:
        raise ValueError(f'{CONFIG_PATH.name} "task_intervals.{job}" must hold exactly one of {list(_INTERVAL_UNIT_SECONDS)}')
    (unit, value), = entry.items()
    if unit not in _INTERVAL_UNIT_SECONDS or isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f'{CONFIG_PATH.name} "task_intervals.{job}" must be one of {list(_INTERVAL_UNIT_SECONDS)} '
                         f'with a positive number, got {entry!r}')
    return {unit: value}


def task_minutes_before_hour(job: str) -> int:
    """Return how many minutes before every full hour (UTC) a fixed-time job runs, from ``task_intervals``.

    The entry looks like ``"regen_overflow": {"minutes_before_hour": 10}``, which runs the job at
    hh:50 every hour (``tasks.loop(time=...)``). The value is read once, when the cog module is
    imported, so a change needs a bot restart.

    Args:
        job: The job's key in ``task_intervals`` (the name of its ``tasks.loop`` function).

    Returns:
        A whole number of minutes from 1 to 59.

    Raises:
        KeyError: The config file has no ``task_intervals`` entry for ``job``.
        ValueError: The entry is not exactly ``minutes_before_hour`` with a whole number from 1 to 59.
    """
    entry = config.get("task_intervals", {}).get(job)
    if entry is None:
        raise KeyError(f'{CONFIG_PATH.name} has no "task_intervals" entry for "{job}"')
    value = entry.get("minutes_before_hour") if isinstance(entry, dict) and len(entry) == 1 else None
    # a bool, float or out-of-range value would give an invalid clock time
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 59:
        raise ValueError(f'{CONFIG_PATH.name} "task_intervals.{job}" must be {{"minutes_before_hour": <1-59>}}, '
                         f'got {entry!r}')
    return value


def task_interval_seconds(job: str) -> float:
    """Return a background job's run interval from ``task_intervals`` in seconds.

    For jobs whose logic depends on how often they run (overlap windows, next-check times).

    Args:
        job: The job's key in ``task_intervals``.

    Returns:
        The interval in seconds.

    Raises:
        KeyError: The config file has no ``task_intervals`` entry for ``job``.
        ValueError: The entry is not exactly one known unit with a positive number.
    """
    (unit, value), = task_interval(job).items()
    return value * _INTERVAL_UNIT_SECONDS[unit]

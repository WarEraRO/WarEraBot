"""The bot's event cogs (cogs/events/), which a developer can turn off and on with /toggle_event.

An event is one extension under ``cogs/events/``: a cog that only reacts to Discord events (a role
given, a message posted) and has no slash commands or loops. Its name is the module's file name, such
as ``empty_tag``. The events turned off are stored per guild with `utils.db.set_disabled_events`, so
run.py skips them at startup and they stay off after a restart.
"""

EVENTS_PACKAGE = "cogs.events"
# every event extension, in load order; add a new cogs/events/*.py module here so run.py loads it
EVENT_EXTENSIONS: tuple[str, ...] = (
    "cogs.events.newbie_welcome",
    "cogs.events.empty_tag",
)


def event_name(extension: str) -> str:
    """The event's name for an extension path.

    Args:
        extension: Dotted extension path, such as ``"cogs.events.empty_tag"``.

    Returns:
        The last part of the path, such as ``"empty_tag"``.
    """
    return extension.rsplit(".", 1)[-1]


# event name -> extension path, e.g. "empty_tag" -> "cogs.events.empty_tag"
EVENTS: dict[str, str] = {event_name(extension): extension for extension in EVENT_EXTENSIONS}

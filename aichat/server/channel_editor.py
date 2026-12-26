"""Apply room channel changes before publishing the resulting settings."""

import asyncio
import logging
from dataclasses import dataclass

from aichat.common.channel_names import BUILT_IN_CHANNELS, normalize_channel_name

log = logging.getLogger("aichat.server.app")


@dataclass(frozen=True)
class ChannelChange:
    rename: tuple[str, str] | None = None
    transition: tuple[str, str] | None = None


class ReservedChannel(ValueError):
    pass


class ChannelEditor:
    def __init__(self, settings, folders, *, get_store, agents, cursors, rename_references, save):
        self._settings = settings
        self._folders = folders
        self._get_store = get_store
        self._agents = agents
        self._cursors = cursors
        self._rename_references = rename_references
        self._save = save

    async def apply(self, event: dict) -> ChannelChange | None:
        kind = event["type"]
        channels = self._settings["channels"]
        if kind == "channel_rename":
            return self._rename(channels, event)
        value = event.get("name")
        if kind == "channel_create":
            name = normalize_channel_name(value)
            if name in BUILT_IN_CHANNELS:
                raise ReservedChannel("Built-in channel names are reserved.")
            if name is None or name in channels:
                return None
            repo = await asyncio.to_thread(self._folders.matching_repo, name)
            # Another creation may have completed during the Git probe.
            channels = self._settings["channels"]
            if name in channels:
                return None
            channels.append(name)
            if repo:
                self._folders.link_new_channel(name, repo)
            self._save()
            return ChannelChange()
        if kind not in ("channel_delete", "channel_archive"):
            return None
        name = value.strip().lower() if isinstance(value, str) else None
        if name in BUILT_IN_CHANNELS:
            raise ReservedChannel("Built-in channels cannot be deleted or archived.")
        if name is None or name not in channels:
            return None
        if kind == "channel_delete":
            return self._delete(channels, name)
        return self._archive(name, event.get("archived", True))

    def _rename(self, channels, event):
        value = event.get("old_name")
        old = value.strip().lower() if isinstance(value, str) else None
        new = normalize_channel_name(event.get("new_name"))
        if old in BUILT_IN_CHANNELS or new in BUILT_IN_CHANNELS:
            raise ReservedChannel("Built-in channel names are reserved.")
        if new is None or old is None or old not in channels or new in channels:
            return None
        self._rename_references(old, new)
        channels[channels.index(old)] = new
        self._folders.rename(old, new)
        self._settings["archived_channels"] = [
            new if channel == old else channel for channel in self._settings.get("archived_channels", [])
        ]
        self._get_store().rename_channel(old, new)
        if self._agents:
            try:
                self._agents.mentions.rename_channel(old, new)
            except OSError:
                log.exception("Could not migrate mention recovery state for #%s", old)
        self._cursors.rename_channel(old, new)
        self._save()
        return ChannelChange(rename=(old, new))

    def _delete(self, channels, name):
        channels.remove(name)
        removed_file = self._folders.context(name)[1]
        self._folders.delete(name)
        self._settings["archived_channels"] = [
            c for c in self._settings.get("archived_channels", []) if c != name
        ]
        self._get_store().delete_channel(name)
        if self._agents:
            try:
                self._agents.mentions.delete_channel(name)
            except OSError:
                log.exception("Could not remove mention recovery state for #%s", name)
        self._cursors.delete_channel(name)
        self._save()
        if removed_file:
            self._folders.discard_file(removed_file)
        return ChannelChange()

    def _archive(self, name, archive):
        previous = self._settings.get("archived_channels", [])
        archived = [c for c in previous if c != name]
        if archive:
            archived.append(name)
        self._settings["archived_channels"] = archived
        self._save()
        if (name in previous) == (name in archived):
            return ChannelChange()
        return ChannelChange(transition=(name, "archived" if archive else "restored"))
